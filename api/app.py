"""The FastAPI app: create_app(settings=None) and the module-level `app` for uvicorn (api.app:app).

Importing this module does no I/O: Settings (config.yaml + .env + env) are loaded in the lifespan when
create_app() got none. The lifespan builds, once per process:
- app.state.llm_client: the ONE AsyncOpenAI (agent.llm.make_async_client) every request's LLM shares;
  without a provider key it is None and /v1/ask answers 503 model_unavailable (the process still starts);
- app.state.redis: a redis.asyncio client from REDIS_URL (connects lazily; /readyz pings it);
- app.state.arq: the arq pool (ArqRedis, bytes) on the same REDIS_URL for /v1/jobs (connects lazily);
- app.state.runtime: AgentRuntime (prompt, tool descriptions, one McpServer, memory, index warm-up);
- app.state.service: AgentService over that runtime.
app.state.turn_tasks: the running SSE turns (a turn whose client left finishes detached); the lifespan waits for
them at shutdown (api.routes.ask.drain_turns), then cancels the rest.
Middleware: a trace_id (uuid4 hex) per request -> request.state.trace_id and the X-Trace-Id response header;
request.state.t0 = time.perf_counter() when the request came in (the TTFT clocks of the SSE route start there).
Errors are ErrorBody JSON: 422 invalid_request, 401 unauthorized, Redis errors 503 + Retry-After.
Logging: create_app installs the PII log filter (obs.logging.install: every record masked, any logger).
"""
import inspect
import logging
import time
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from arq.connections import ArqRedis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.deps import ApiError
from api.schemas import ErrorBody
from obs.logging import install as install_pii_logging

log = logging.getLogger("api")

HTTP_ERRORS = {404: "not_found", 405: "method_not_allowed"}


class TraceIdMiddleware:
    """Pure ASGI (works for streaming responses too): trace_id into scope state, X-Trace-Id onto the response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        trace_id = uuid.uuid4().hex
        state = scope.setdefault("state", {})
        state["trace_id"], state["t0"] = trace_id, time.perf_counter()     # t0: start of the TTFT clocks

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"] = [*message["headers"], (b"x-trace-id", trace_id.encode())]
            await send(message)
        await self.app(scope, receive, send_with_id)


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
        from agent.llm import make_async_client
        from api.runtime import AgentRuntime
        from api.service import AgentService
        from api.settings import Settings
        s = settings if settings is not None else Settings.load()
        if not s.api_keys:
            log.warning("API_KEYS is empty: every /v1 request will be 401")
        app.state.settings = s
        cfg = s.cfg
        run_cfg = cfg["runs"][cfg["agent"]["run"]]
        try:
            app.state.llm_client = make_async_client(cfg, run_cfg)
        except RuntimeError as e:               # no provider key: the process runs, /v1/ask answers 503
            log.error("model client not built: %s", e)
            app.state.llm_client = None
        app.state.redis = aioredis.from_url(s.redis_url, decode_responses=True,
                                            socket_timeout=s.redis_timeout_s,
                                            socket_connect_timeout=s.redis_timeout_s)
        app.state.arq = ArqRedis.from_url(s.redis_url, socket_timeout=s.redis_timeout_s,
                                          socket_connect_timeout=s.redis_timeout_s)    # jobs; no connect here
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
            close = getattr(app.state.llm_client, "close", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result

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
