"""POST /v1/ask: one question -> one answer (JSON). The streaming variant (SSE) comes in A10.

X-Cache on every 200: hit (answered from the response cache, the model not called), miss (looked up, not found)
or bypass (not looked up: a session turn, PII, faults, no_cache, ...)."""
from fastapi import APIRouter, Depends, Request, Response

from api.cache import ResponseCache
from api.deps import ApiError, get_llm, get_redis, get_service, get_settings, require_key
from api.limits import Limiter
from api.schemas import AskRequest, AskResponse, to_response
from api.sessions import SessionStore

router = APIRouter()

MODEL_UNAVAILABLE = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"


@router.post("/v1/ask", response_model=AskResponse)
async def ask(body: AskRequest, request: Request, response: Response, key_id: str = Depends(require_key),
              settings=Depends(get_settings), llm=Depends(get_llm), service=Depends(get_service),
              rds=Depends(get_redis)) -> AskResponse:
    retry = {"Retry-After": str(settings.retry_after_s)}
    if len(body.question) > settings.max_question_chars:
        raise ApiError(422, "invalid_request", f"question: at most {settings.max_question_chars} characters")
    ready, why = request.app.state.runtime.status()
    if not ready:
        raise ApiError(503, "not_ready", f"the service is not ready ({why})", retry)
    trace_id = request.state.trace_id
    store = SessionStore(rds, settings.session.ttl_s, settings.session.lock_ttl_ms)
    limiter = Limiter(rds, settings)
    cache = ResponseCache(rds, settings.cache.ttl_s, settings.cache.stale_ttl_s)
    trace = await service.handle(body.question, key_id, trace_id, llm, store=store, session_id=body.session_id,
                                 limiter=limiter, cache=cache, no_cache=body.no_cache)
    if trace.get("cache") == "hit":
        response.headers["X-Cache"] = "hit"
        return AskResponse.model_validate(trace["response"])
    if str(trace.get("stop") or "").startswith("llm_error"):   # both runs failed (fallback / stale cache: 3b)
        raise ApiError(503, "model_unavailable", MODEL_UNAVAILABLE, retry)
    response.headers["X-Cache"] = trace.get("cache") or "bypass"
    return to_response(trace, trace_id)
