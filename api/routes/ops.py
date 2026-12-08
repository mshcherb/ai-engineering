"""Liveness and readiness. No API key: they reveal nothing but up / ready (orchestrators and compose probe them).

/healthz: the process answers (200 always, Redis or not).
/readyz:  Redis answers a PING within api.redis_timeout_s, the runtime has started (MCP server, index warm-up) and
          its MCP server is up (a failed restart in McpServer.acall -> "mcp: unavailable"); otherwise 503 +
          Retry-After (fail closed) with a generic reason only (the exception text stays in the log)."""
import asyncio

from redis.exceptions import RedisError
from fastapi import APIRouter, Depends, Request

from api.deps import ApiError, get_redis, get_settings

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
