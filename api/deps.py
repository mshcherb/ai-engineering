"""FastAPI dependencies: the seams tests replace with app.dependency_overrides (get_redis, get_llm, ...).

require_key: X-API-Key -> key_id = sha256(key)[:16]. The presented key is hashed and compared with every
configured digest in constant time (hmac.compare_digest, no early exit); the key itself is never logged, stored
or echoed in a response.
"""
import hmac

from fastapi import Depends, Header, Request

from api.settings import Settings, key_digest
from obs import trace as obs_trace


class ApiError(Exception):
    """An error answered as ErrorBody(error, message) with this status (and headers, e.g. Retry-After)."""

    def __init__(self, status: int, error: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status, self.error, self.message, self.headers = status, error, message, headers or {}


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_redis(request: Request):
    """The process's redis.asyncio client (built in the lifespan; connects lazily)."""
    return request.app.state.redis


def get_arq(request: Request):
    """The process's arq pool (arq.connections.ArqRedis, built in the lifespan; connects lazily)."""
    return request.app.state.arq


def get_runtime(request: Request):
    return request.app.state.runtime


def get_service(request: Request):
    return request.app.state.service


def get_llm(request: Request, settings: Settings = Depends(get_settings)):
    """agent.llm.FallbackLLM (agent.run, backup agent.fallback_run) over the process's clients
    (app.state.llm_clients), with this request's own LLM_FAULTS counters (Settings.llm_faults). Building it is
    cheap (no client, no I/O); the clients and their connection pools are shared.
    No model client at all (no provider key) -> 503 model_unavailable + Retry-After. A dependency of the route,
    so it answers BEFORE the route's readiness check and before the cache: a process without a model serves
    nothing, not even a cached answer."""
    from agent.llm import build_llm
    clients = getattr(request.app.state, "llm_clients", None)
    if clients is None:
        client = request.app.state.llm_client
        clients = {settings.cfg["runs"][settings.cfg["agent"]["run"]]["provider"]: client}
    llm = build_llm(settings.cfg, clients, settings.llm_faults)
    if llm is None:
        raise ApiError(503, "model_unavailable", "Сервіс моделі тимчасово недоступний, спробуйте пізніше",
                       {"Retry-After": str(settings.retry_after_s)})
    return llm


async def require_key(x_api_key: str | None = Header(default=None, alias="X-API-Key"),
                      settings: Settings = Depends(get_settings)) -> str:
    """-> key_id of a valid key; 401 unauthorized otherwise (missing, empty or unknown key). The `auth` span of the
    trace (B5; async, so it runs in the request's own context, no thread)."""
    with obs_trace.span("auth") as sp:
        unauthorized = ApiError(401, "unauthorized", "missing or invalid X-API-Key", {"WWW-Authenticate": "ApiKey"})
        if not x_api_key:
            raise unauthorized
        digest = key_digest(x_api_key)
        match = False
        for known in settings.api_keys:             # every digest is compared: no timing hint which one matched
            match |= hmac.compare_digest(digest, known)
        if not match:
            raise unauthorized
        sp.attrs["key_id"] = digest[:16]
        return digest[:16]
