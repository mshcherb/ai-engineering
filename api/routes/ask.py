"""POST /v1/ask: one question -> one answer (JSON). The streaming variant (SSE) comes in A10."""
from fastapi import APIRouter, Depends, Request

from api.deps import ApiError, get_llm, get_redis, get_service, get_settings, require_key
from api.limits import Limiter
from api.schemas import AskRequest, AskResponse, Usage
from api.sessions import SessionStore

router = APIRouter()

MODEL_UNAVAILABLE = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"


@router.post("/v1/ask", response_model=AskResponse)
async def ask(body: AskRequest, request: Request, key_id: str = Depends(require_key),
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
    trace = await service.handle(body.question, key_id, trace_id, llm, store=store, session_id=body.session_id,
                                 limiter=limiter)
    if str(trace.get("stop") or "").startswith("llm_error"):   # both runs failed (fallback / stale cache: 3b, A9)
        raise ApiError(503, "model_unavailable", MODEL_UNAVAILABLE, retry)
    return to_response(trace, trace_id)


def to_response(trace: dict, trace_id: str) -> AskResponse:
    stop = trace.get("stop")
    return AskResponse(
        answer=trace["answer"] or "", session_id=trace["session_id"], trace_id=trace_id,
        user_turn_id=trace["user_turn_id"], stop=None if stop == "answer" else stop,
        partial=bool(trace.get("partial")), check_note=trace.get("check_note") or "",
        usage=Usage(steps=len(trace.get("steps") or []), tokens_in=trace.get("tokens_in", 0),
                    tokens_out=trace.get("tokens_out", 0), cached_tokens=trace.get("cached_tokens", 0),
                    usd=trace.get("usd", 0.0), usd_real=trace.get("usd_real")))
