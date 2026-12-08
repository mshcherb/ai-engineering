"""The arq worker of /v1/jobs (HW4 A11, plan §2.10): `arq api.worker.WorkerSettings` (health check:
`arq api.worker.WorkerSettings --check`).

ask_job runs ONE turn through the same pipeline as /v1/ask (AgentService.handle = prepare + run): response cache,
session load / lock / save, the budget charged after the turn. The per-minute rate limit is NOT counted again
(POST /v1/jobs counted it at the enqueue): api.jobs.JobLimiter only re-reads the budget before the turn.
The model down (stop llm_error) is a finished job: JobFailed("model_unavailable") -> status "failed", no retry
(arq retries only Retry / cancellation; a crashed worker's job comes back once its arq:in-progress key expires,
at most max_tries=2 runs in all).

startup(ctx) builds what an API process builds in its lifespan, once per worker process: the AgentRuntime (MCP
server, index warm-up: waited for here, the worker takes no job before it is ready), the AgentService, ONE
AsyncOpenAI client behind an agent.llm.LLM (ctx["llm"]; None without a provider key -> every job fails
model_unavailable) and a redis.asyncio text client (ctx["app_redis"], decode_responses=True, lazy) for sessions,
limits and the cache; arq's own ctx["redis"] is the bytes ArqRedis pool.
"""
import inspect
import logging
import os

import redis.asyncio as aioredis
from arq.connections import RedisSettings

from api import jobs
from api.deps import ApiError
from api.jobs import JobFailed, JobLimiter
from api.schemas import AskResponse, to_response
from api.settings import DEFAULT_REDIS_URL

log = logging.getLogger("api.worker")


def _logging() -> None:
    """The `arq` CLI configures only the arq loggers: give ours (job start / finish) a plain stderr handler."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def startup(ctx: dict) -> None:
    from agent.llm import LLM, make_async_client
    from api.runtime import AgentRuntime
    from api.service import AgentService
    from api.settings import Settings
    _logging()
    s = ctx.get("settings") or Settings.load()
    ctx["settings"] = s
    cfg = s.cfg
    run_cfg = cfg["runs"][cfg["agent"]["run"]]
    try:
        ctx["llm_client"] = make_async_client(cfg, run_cfg)
        ctx["llm"] = LLM(None, cfg, client=ctx["llm_client"])
    except RuntimeError as e:                   # no provider key: the worker runs, every job is model_unavailable
        log.error("model client not built: %s", e)
        ctx["llm_client"] = ctx["llm"] = None
    ctx["app_redis"] = ctx["_own_redis"] = aioredis.from_url(
        s.redis_url, decode_responses=True, socket_timeout=s.redis_timeout_s,
        socket_connect_timeout=s.redis_timeout_s)
    runtime = AgentRuntime(s)
    ctx["runtime"], ctx["service"] = runtime, AgentService(runtime)
    await runtime.start()
    if runtime._task is not None:               # MCP start / index warm-up: no job before it is done
        await runtime._task
    ready, why = runtime.status()
    if not ready:
        raise RuntimeError(f"worker runtime not ready: {why}")
    log.info("worker ready (run %s)", cfg["agent"]["run"])


async def shutdown(ctx: dict) -> None:
    """Close what startup built (the test doubles put into ctx afterwards are not the worker's to close)."""
    runtime = ctx.get("runtime")
    if runtime is not None:
        await runtime.close()
    own = ctx.get("_own_redis")
    if own is not None:
        await own.aclose()
    close = getattr(ctx.get("llm_client"), "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result


async def ask_job(ctx: dict, key_id: str, question: str, session_id: str | None, trace_id: str,
                  no_cache: bool = False) -> dict:
    """One turn -> the AskResponse fields (JSON-able). A refusal or the model down -> JobFailed(error, message).
    `question` is what POST /v1/jobs enqueued (api.jobs.prepare_question: the 3b mask goes there)."""
    from api.routes.ask import stores
    job_id, job_try = ctx.get("job_id"), ctx.get("job_try")
    log.info("job %s try %s: start (trace_id %s)", job_id, job_try, trace_id)
    settings, service, rds, llm = ctx["settings"], ctx["service"], ctx["app_redis"], ctx.get("llm")
    if llm is None:
        log.info("job %s: failed, model_unavailable (no model client)", job_id)
        raise JobFailed("model_unavailable", jobs.MODEL_UNAVAILABLE)
    parts = {**stores(rds, settings), "limiter": JobLimiter(rds, settings)}
    try:
        trace = await service.handle(question, key_id, trace_id, llm, session_id=session_id, no_cache=no_cache,
                                     **parts)
    except ApiError as e:                       # 404 / 409 session, 429 budget: the job's answer, not a crash
        log.info("job %s: failed, %s", job_id, e.error)
        raise JobFailed(e.error, e.message) from None
    if trace.get("cache") == "hit":
        out = AskResponse.model_validate(trace["response"]).model_dump()
    elif str(trace.get("stop") or "").startswith("llm_error"):     # 3b: fallback run / stale copy first
        log.info("job %s: failed, model_unavailable (stop %s)", job_id, trace.get("stop"))
        raise JobFailed("model_unavailable", jobs.MODEL_UNAVAILABLE)
    else:
        out = to_response(trace, trace_id).model_dump()
    log.info("job %s: done (session %s, turn %s, cache %s)", job_id, out["session_id"], out["user_turn_id"],
             trace.get("cache"))
    return out


class WorkerSettings:
    functions = [ask_job]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(os.environ.get("REDIS_URL") or DEFAULT_REDIS_URL)
    max_jobs = jobs.MAX_JOBS
    job_timeout = jobs.JOB_TIMEOUT_S
    max_tries = jobs.MAX_TRIES
    keep_result = jobs.KEEP_RESULT_S
    health_check_interval = jobs.HEALTH_CHECK_INTERVAL_S
