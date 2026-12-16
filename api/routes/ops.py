"""Liveness and readiness. No API key: they reveal nothing but up / ready (orchestrators and compose probe them).

/healthz: the process answers (200 always, Redis or not).
/readyz:  Redis answers a PING within api.redis_timeout_s, the runtime has started (MCP server, index warm-up) and
          its MCP server is up (after a failed restart: "mcp: unavailable" until the background recovery of
          agent.mcp_tools.McpServer has it up again, no request needed); otherwise 503 + Retry-After (fail closed)
          with a generic reason only (the exception text stays in the log).
/metrics: Prometheus text exposition 0.0.4 (obs.metrics.render: every ae_* family, shared by api and worker via
          Redis). No key, like the probes (compose publishes the port on 127.0.0.1 only); it holds no user text,
          key_id is a hash. Redis down -> 503 + Retry-After (the app's RedisError handler)."""
import asyncio

from redis.exceptions import RedisError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from api.deps import ApiError, get_redis, get_settings
from obs import metrics as obs_metrics

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request, settings=Depends(get_settings), rds=Depends(get_redis)) -> dict:
    retry = {"Retry-After": str(settings.retry_after_s)}
    try:
        await asyncio.wait_for(rds.ping(), settings.redis_timeout_s)
    except (RedisError, OSError, asyncio.TimeoutError):
        raise ApiError(503, "not_ready", "redis: unavailable", retry) from None
    ready, why = request.app.state.runtime.status()
    if not ready:
        raise ApiError(503, "not_ready", why, retry)            # generic: details only in the log
    return {"status": "ready", "checks": {"redis": "ok", "runtime": "ok"}}


PROMETHEUS_TEXT = "text/plain; version=0.0.4; charset=utf-8"


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(settings=Depends(get_settings), rds=Depends(get_redis)) -> PlainTextResponse:
    return PlainTextResponse(await obs_metrics.render(rds, settings, proc="api"), media_type=PROMETHEUS_TEXT)
