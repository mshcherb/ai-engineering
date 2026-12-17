"""The arq worker of /v1/jobs (HW4 A11, plan §2.10): `arq api.worker.WorkerSettings` (health check:
`arq api.worker.WorkerSettings --check`).

ask_job runs ONE turn through the same pipeline as /v1/ask (AgentService.handle = prepare + run): response cache,
session load / lock / save, the budget charged after the turn. The per-minute rate limit is NOT counted again
(POST /v1/jobs counted it at the enqueue): api.jobs.JobLimiter only re-reads the budget before the turn.
Model fallback (3b B8, plan §2.7): the same agent.llm.FallbackLLM as the API (backup run, then the stale copy of the
cache key); a job answered by the backup or from the stale copy is "done" (result.fallback / result.degraded).
The model down (stop llm_error, no stale copy) is a finished job: JobFailed("model_unavailable") -> status "failed", no retry
(arq retries only Retry / cancellation; a crashed worker's job comes back once its arq:in-progress key expires,
at most max_tries=2 runs in all).
Idempotent per job_id (review F12): before the turn the worker takes ae:job:{id}:turn (SET NX) and stores the
outcome there when the turn is over; a retry whose turn already ran returns that outcome (api.jobs.turn_key).

startup(ctx) builds what an API process builds in its lifespan, once per worker process: the AgentRuntime (MCP
server, index warm-up: waited for here, the worker takes no job before it is ready; an MCP server that dies later is
restarted as in the API, in the background too after a failed restart), the AgentService, ONE
AsyncOpenAI client per provider behind an agent.llm.FallbackLLM (ctx["llm"]; None without a provider key -> every
job fails model_unavailable; each job gets its own LLM_FAULTS counters: FallbackLLM.for_request) and a redis.asyncio text client (ctx["app_redis"], decode_responses=True, lazy) for sessions,
limits and the cache; arq's own ctx["redis"] is the bytes ArqRedis pool.
Metrics (3b B6 / B7): a job is measured like a request (obs.metrics Recorder bound for the job, endpoint "job",
status ok | error), flushed into the same Redis hashes the API renders at /metrics (ae_tool_threads_busy with
proc="worker"), then the alert rule is evaluated (obs.alerts).
"""
import json
import logging
import os
import time

import redis.asyncio as aioredis
from arq.connections import RedisSettings

from api import jobs
from api.deps import ApiError
from api.jobs import JobFailed, JobLimiter
from api.schemas import AskResponse, to_response
from api.settings import DEFAULT_REDIS_URL
from obs import metrics as obs_metrics
from obs import trace as obs_trace
from obs.logging import install as install_pii_logging

log = logging.getLogger("api.worker")


def _logging() -> None:
    """The `arq` CLI configures only the arq loggers: give ours (job start / finish) a plain stderr handler."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def startup(ctx: dict) -> None:
    from agent.llm import build_llm, model_clients
    from api.runtime import AgentRuntime
    from api.service import AgentService
    from api.settings import Settings
    _logging()
    install_pii_logging()
    s = ctx.get("settings") or Settings.load()
    ctx["settings"] = s
    from agent.faults import warn_active
    warn_active(log, s.llm_faults)                  # 3b L5: FAULTS / LLM_FAULTS on -> a WARNING
    cfg = s.cfg
    ctx["llm_clients"] = model_clients(cfg)     # no provider key: None, the worker runs, every job model_unavailable
    ctx["llm_client"] = ctx["llm_clients"].get(cfg["runs"][cfg["agent"]["run"]]["provider"])
    ctx["llm"] = build_llm(cfg, ctx["llm_clients"], s.llm_faults)
    ctx["app_redis"] = ctx["_own_redis"] = aioredis.from_url(
        s.redis_url, decode_responses=True, socket_timeout=s.redis_timeout_s,
        socket_connect_timeout=s.redis_timeout_s)
    runtime = AgentRuntime(s)
    ctx["runtime"], ctx["service"] = runtime, AgentService(runtime)
    await runtime.start()
    ready, why = await runtime.wait_ready()     # MCP start / index warm-up: no job before it is done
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
    from agent.llm import close_clients
    await close_clients(ctx.get("llm_clients") or {"primary": ctx.get("llm_client")})
    from agent.loop import shutdown_tool_executor
    shutdown_tool_executor()                    # threads of tools still running are not waited for


async def ask_job(ctx: dict, key_id: str, question: str, session_id: str | None, trace_id: str,
                  no_cache: bool = False) -> dict:
    """One turn -> the AskResponse fields (JSON-able). A refusal or the model down -> JobFailed(error, message).
    `question` is what POST /v1/jobs enqueued: already PII-masked (AgentService.admit, api.jobs.prepare_question).
    With an arq job id the turn runs at most once per job (ae:job:{id}:turn); without one (direct calls) as is.
    Trace (B5): the request's trace_id (a job arg) is bound for the job; the root span `job`, its `job.queue_wait`
    (arq's enqueue_time -> now), the stages of the turn, and the `request` summary at the end."""
    job_id, job_try = ctx.get("job_id"), ctx.get("job_try")
    summary: dict = {"job_id": job_id}
    recorder = obs_metrics.Recorder()
    status, seconds = "error", 0.0
    try:
        with obs_trace.bind(trace_id, summary=summary), obs_metrics.bind(recorder):
            with obs_trace.span("job", root=True, job_id=job_id, job_try=job_try) as sp:
                queue_wait(ctx)
                try:
                    out = await _run_job(ctx, key_id, question, session_id, trace_id, no_cache)
                    status = "ok"
                    return out
                except JobFailed as e:
                    obs_trace.note(status="error", error=e.error)
                    raise
                finally:
                    seconds = sp.ms() / 1000
                    obs_trace.add_span("request", duration_ms=sp.ms(), start=sp.start,
                                       status=summary.get("status") or "ok", attrs=obs_trace.request_attrs(summary))
    finally:                                    # B6 / B7: the job's metrics into the shared Redis, then the alert
        await obs_metrics.finish(ctx.get("app_redis"), recorder, summary, "job", status, seconds,
                                 ctx.get("settings"), proc="worker", trace_id=trace_id)


def queue_wait(ctx: dict) -> None:
    """The `job.queue_wait` span: from arq's enqueue_time (a UTC datetime in ctx) to the start of this try."""
    enq = ctx.get("enqueue_time")
    if enq is None:
        return
    start = enq.timestamp()
    obs_trace.add_span("job.queue_wait", duration_ms=(time.time() - start) * 1000, start=start,
                       attrs={"job_id": ctx.get("job_id"), "job_try": ctx.get("job_try")})


async def _run_job(ctx: dict, key_id: str, question: str, session_id: str | None, trace_id: str,
                   no_cache: bool) -> dict:
    job_id, job_try = ctx.get("job_id"), ctx.get("job_try")
    log.info("job %s try %s: start (trace_id %s)", job_id, job_try, trace_id)
    rds = ctx["app_redis"]
    if not (job_id and jobs.valid_job_id(job_id)):
        return await _ask(ctx, key_id, question, session_id, trace_id, no_cache)
    key = jobs.turn_key(job_id)
    running = json.dumps({"state": "running", "try": job_try})
    if not await rds.set(key, running, nx=True, ex=jobs.KEEP_RESULT_S):
        stored = _replay(job_id, await rds.get(key))      # done -> its response; failed -> JobFailed
        if stored is not None:
            return stored
        await rds.set(key, running, ex=jobs.KEEP_RESULT_S)  # the try before died mid-turn: this try runs it
    try:
        out = await _ask(ctx, key_id, question, session_id, trace_id, no_cache)
    except JobFailed as e:
        await rds.set(key, json.dumps({"state": "failed", "error": e.error, "message": e.message}),
                      ex=jobs.KEEP_RESULT_S)
        raise
    except Exception:                           # noqa: BLE001 - a crash: the outcome is unknown, never re-run
        await rds.set(key, json.dumps({"state": "failed", "error": "job_failed", "message": jobs.JOB_FAILED}),
                      ex=jobs.KEEP_RESULT_S)
        raise
    await rds.set(key, json.dumps({"state": "done", "response": out}, ensure_ascii=False), ex=jobs.KEEP_RESULT_S)
    return out


def _replay(job_id: str, raw: str | None) -> dict | None:
    """A retry of a job whose turn already started: its stored outcome (no second turn), or None when the try
    before died DURING its turn (state "running": the process was killed or cancelled; nothing was saved for
    the job, what it spent was charged by AgentService.run's `finally`) -> the turn is run by this try."""
    try:
        stored = json.loads(raw) if raw is not None else None
    except ValueError:
        stored = None
    state = stored.get("state") if isinstance(stored, dict) else None
    if state == "done":
        log.info("job %s: retry, the turn already ran: the stored response", job_id)
        return AskResponse.model_validate(stored["response"]).model_dump()
    if state == "failed":
        log.info("job %s: retry, the turn already failed: %s", job_id, stored.get("error"))
        raise JobFailed(str(stored.get("error") or "job_failed"), str(stored.get("message") or jobs.JOB_FAILED))
    log.warning("job %s: retry after a try that died during its turn (state %s): running it", job_id, state)
    return None


async def _ask(ctx: dict, key_id: str, question: str, session_id: str | None, trace_id: str,
               no_cache: bool) -> dict:
    from api.routes.ask import stores
    job_id = ctx.get("job_id")
    settings, service, rds, llm = ctx["settings"], ctx["service"], ctx["app_redis"], ctx.get("llm")
    if llm is None:
        log.info("job %s: failed, model_unavailable (no model client)", job_id)
        raise JobFailed("model_unavailable", jobs.MODEL_UNAVAILABLE)
    if hasattr(llm, "for_request"):
        llm = llm.for_request()                 # this job's own LLM_FAULTS counters
    parts = {**stores(rds, settings), "limiter": JobLimiter(rds, settings)}
    try:
        trace = await service.handle(question, key_id, trace_id, llm, session_id=session_id, no_cache=no_cache,
                                     **parts)
    except ApiError as e:                       # 404 / 409 session, 429 budget: the job's answer, not a crash
        log.info("job %s: failed, %s", job_id, e.error)
        raise JobFailed(e.error, e.message) from None
    if trace.get("cache") in ("hit", "stale"):  # stale: both runs down, the stale copy answers (degraded)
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
    # JSON, not pickle (3b): the same as the API's pool (api.jobs.arq_from_url)
    job_serializer = staticmethod(jobs.job_serializer)
    job_deserializer = staticmethod(jobs.job_deserializer)
