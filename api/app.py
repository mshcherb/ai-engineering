"""The FastAPI app: create_app(settings=None) and the module-level `app` for uvicorn (api.app:app).

Importing this module does no I/O: Settings (config.yaml + .env + env) are loaded in the lifespan when
create_app() got none. The lifespan builds, once per process:
- app.state.llm_clients: {provider: AsyncOpenAI | None} (agent.llm.model_clients), ONE client per provider of
  agent.run / agent.fallback_run, shared by every request's FallbackLLM (api.deps.get_llm); app.state.llm_client =
  the primary run's client. Without a provider key it is None and /v1/ask answers 503 model_unavailable (the
  process still starts);
- app.state.redis: a redis.asyncio client from REDIS_URL (connects lazily; /readyz pings it);
- app.state.arq: the arq pool (ArqRedis, bytes; JSON job records: api.jobs.arq_from_url) on the same REDIS_URL
  for /v1/jobs (connects lazily);
- app.state.runtime: AgentRuntime (prompt, tool descriptions, one McpServer, memory, index warm-up);
- app.state.service: AgentService over that runtime.
app.state.turn_tasks: the running SSE turns (a turn whose client left finishes detached); the lifespan waits for
them at shutdown (api.routes.ask.drain_turns), then cancels the rest.
Middleware: a trace_id (uuid4 hex) per request -> request.state.trace_id and the X-Trace-Id response header;
request.state.t0 = time.perf_counter() when the request came in (the TTFT clocks of the SSE route start there);
a /v1 request is traced as spans (obs.trace: the root `api` span and the `request` summary) and measured (obs.metrics,
B6: a Recorder bound for the request, its entry in the in-flight set, at the end the request metrics + one flush to
Redis, then the alert rule, obs.alerts, B7; never an error for the client). GET /metrics renders them (api.routes.ops).
At startup the lifespan empties the in-flight set (entries of a killed process); Redis down: a warning, no failure.
At shutdown the lifespan also shuts the tool thread pool down (agent.loop.shutdown_tool_executor).
Errors are ErrorBody JSON: 422 invalid_request, 401 unauthorized, Redis errors 503 + Retry-After.
Logging: create_app installs the PII log filter (obs.logging.install: every record masked, any logger).
"""
import logging
import time
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.deps import ApiError
from api.jobs import arq_from_url
from api.schemas import ErrorBody
from obs import metrics as obs_metrics
from obs import trace as obs_trace
from obs.logging import install as install_pii_logging

log = logging.getLogger("api")

HTTP_ERRORS = {404: "not_found", 405: "method_not_allowed"}


class TraceIdMiddleware:
    """Pure ASGI (works for streaming responses too): trace_id into scope state, X-Trace-Id onto the response.
    A /v1 request is traced (obs.trace, B5): the trace_id and a summary dict are bound for the request, the root
    span `api` (method, route path, status_code) covers it to the last body byte, and its child `request` is the
    summary the stages noted (stop, tokens, $, cache, ...). /healthz, /readyz, /metrics are not traced (the
    health checks would flood the trace)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        trace_id = obs_trace.new_trace_id()
        state = scope.setdefault("state", {})
        state["trace_id"], state["t0"] = trace_id, time.perf_counter()     # t0: start of the TTFT clocks
        sent = {"status": None}

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                sent["status"] = message.get("status")
                message.setdefault("headers", [])
                message["headers"] = [*message["headers"], (b"x-trace-id", trace_id.encode())]
            await send(message)
        if not str(scope.get("path", "")).startswith("/v1/"):
            return await self.app(scope, receive, send_with_id)
        summary: dict = {}
        app = scope.get("app")
        rds = metrics_redis(app)
        recorder = obs_metrics.Recorder()
        settings = getattr(getattr(app, "state", None), "settings", None)
        counted = rds is not None and await _safe_redis(obs_metrics.inflight_add(rds, trace_id, settings))
        code, seconds = 500, 0.0
        try:
            with obs_trace.bind(trace_id, summary=summary), obs_metrics.bind(recorder):
                with obs_trace.span("api", root=True, method=scope.get("method"), path=scope.get("path")) as sp:
                    try:
                        await self.app(scope, receive, send_with_id)
                    finally:
                        code = sent["status"] or 500
                        seconds = sp.ms() / 1000
                        sp.attrs["status_code"] = code
                        sp.status = "ok" if code < 400 else "error"
                        obs_trace.add_span("request", duration_ms=sp.ms(), start=sp.start,
                                           status=summary.get("status") or sp.status,
                                           attrs=obs_trace.request_attrs(summary, status_code=code))
        finally:
            if counted:                             # an add that failed half-way ages out of the gauge
                await _safe_redis(obs_metrics.inflight_remove(rds, trace_id))
            route = scope.get("route")
            endpoint = getattr(route, "path", None) or "unmatched"      # the template, never the raw path
            await obs_metrics.finish(rds, recorder, summary, endpoint, code, seconds,
                                     settings, proc="api", trace_id=trace_id)


async def _safe_redis(coro) -> bool:
    """A metrics Redis call that may fail (logged, False) without touching the request or the startup."""
    try:
        await coro
        return True
    except Exception as e:                          # noqa: BLE001 - metrics never break a request
        log.warning("metrics: redis call failed: %s", type(e).__name__)
        return False


def metrics_redis(app):
    """The redis.asyncio client the metrics use: the one get_redis gives the routes (app.dependency_overrides
    first, the test seam; else app.state.redis from the lifespan); None when there is none yet."""
    if app is None:
        return None
    from api.deps import get_redis
    override = app.dependency_overrides.get(get_redis)
    if override is not None:
        try:
            return override()
        except TypeError:                           # an override that wants the request: use the app's client
            pass
    return getattr(app.state, "redis", None)


def trace_id_of(request: Request) -> str | None:
    return getattr(request.state, "trace_id", None)


def error_response(request: Request, status: int, error: str, message: str, headers: dict | None = None):
    body = ErrorBody(error=error, message=message, trace_id=trace_id_of(request))
    return JSONResponse(body.model_dump(), status_code=status, headers=headers)


def validation_message(exc: RequestValidationError) -> str:
    """Where and what, without the input values (a body may hold anything; nothing of it is echoed)."""
    parts = []
    for e in exc.errors()[:5]:
        loc = ".".join(str(x) for x in e.get("loc", ()) if x != "body") or "body"
        parts.append(f"{loc}: {e.get('msg', 'invalid')}")
    return "; ".join(parts) or "invalid request"


def create_app(settings=None) -> FastAPI:
    install_pii_logging()                   # every log record of the process is PII-masked (obs.logging)
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from agent.llm import model_clients
        from api.runtime import AgentRuntime
        from api.service import AgentService
        from api.settings import Settings
        s = settings if settings is not None else Settings.load()
        if not s.api_keys:
            log.warning("API_KEYS is empty: every /v1 request will be 401")
        from agent.faults import warn_active
        warn_active(log, s.llm_faults)                  # 3b L5: FAULTS / LLM_FAULTS on -> a WARNING
        app.state.settings = s
        cfg = s.cfg
        app.state.llm_clients = model_clients(cfg)      # no provider key: None, the process runs, /v1/ask 503
        app.state.llm_client = app.state.llm_clients.get(cfg["runs"][cfg["agent"]["run"]]["provider"])
        app.state.redis = aioredis.from_url(s.redis_url, decode_responses=True,
                                            socket_timeout=s.redis_timeout_s,
                                            socket_connect_timeout=s.redis_timeout_s)
        app.state.arq = arq_from_url(s.redis_url, socket_timeout=s.redis_timeout_s,
                                     socket_connect_timeout=s.redis_timeout_s)    # jobs, JSON; no connect here
        await _safe_redis(obs_metrics.inflight_clear(metrics_redis(app), s.redis_timeout_s))
        runtime = AgentRuntime(s)
        app.state.runtime, app.state.service = runtime, AgentService(runtime)
        await runtime.start()
        try:
            yield
        finally:
            from api.routes.ask import SHUTDOWN_TURNS_S, drain_turns
            await drain_turns(app.state.turn_tasks, SHUTDOWN_TURNS_S)     # before the runtime and Redis go
            await runtime.close()
            await app.state.redis.aclose()
            await app.state.arq.aclose()
            from agent.llm import close_clients
            await close_clients(app.state.llm_clients)
            from agent.loop import shutdown_tool_executor
            shutdown_tool_executor()            # threads of tools still running are not waited for

    app = FastAPI(title="ai-engineering agent API", version="0.1.0", lifespan=lifespan)
    app.state.turn_tasks = set()            # SSE turns still running (detached after a disconnect)
    if settings is not None:
        app.state.settings = settings
    app.add_middleware(TraceIdMiddleware)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return error_response(request, exc.status, exc.error, exc.message, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return error_response(request, 422, "invalid_request", validation_message(exc))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return error_response(request, exc.status_code, HTTP_ERRORS.get(exc.status_code, "http_error"),
                              str(exc.detail), getattr(exc, "headers", None))

    @app.exception_handler(RedisError)
    async def redis_down(request: Request, exc: RedisError):
        log.error("redis error: %s", type(exc).__name__)
        retry = app.state.settings.retry_after_s if hasattr(app.state, "settings") else 30
        return error_response(request, 503, "unavailable", "storage temporarily unavailable, retry later",
                              {"Retry-After": str(retry)})

    @app.exception_handler(Exception)
    async def internal(request: Request, exc: Exception):
        log.exception("unhandled error (trace_id %s)", trace_id_of(request))
        return error_response(request, 500, "internal_error", "internal error")

    from api.routes import actions, ask, jobs, ops
    app.include_router(ops.router)
    app.include_router(ask.router)
    app.include_router(jobs.router)
    app.include_router(actions.router)
    return app


app = create_app()
