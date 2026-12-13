"""POST /v1/actions/{action_id}/confirm {approve}: the second phase of a side effect (HW4 B4, plan §2.4, D5).

The first phase is a /v1/ask (or /v1/ask/stream, /v1/jobs) turn whose guard left the call pending: its response
holds `pending_action` with the action_id (ae:pending:{id}, 600 s). The same API key confirms (approve=true: the
guard checks the action again and runs it) or declines it (approve=false: a note in the session's history).
404 not_found: unknown, expired, already used or another key's action (indistinguishable). 409 session_busy: the
session is answering a question (the action stays; retry). 409 action_blocked: the guard refused it now (taint,
sources, read-only deployment); the action is used up. 503 action_failed: the tool failed (the action stays).
The work is AgentService.confirm; this route only checks readiness and the body.
"""
from fastapi import APIRouter, Depends, Request

from api.deps import get_redis, get_service, get_settings, require_key
from api.pending import PendingStore
from api.routes.ask import precheck_ready
from api.schemas import ConfirmRequest, ConfirmResponse
from api.sessions import SessionStore

router = APIRouter()


@router.post("/v1/actions/{action_id}/confirm", response_model=ConfirmResponse)
async def confirm(action_id: str, body: ConfirmRequest, request: Request, key_id: str = Depends(require_key),
                  settings=Depends(get_settings), service=Depends(get_service),
                  rds=Depends(get_redis)) -> ConfirmResponse:
    precheck_ready(request, settings)
    store = SessionStore(rds, settings.session.ttl_s, settings.session.lock_ttl_ms)
    out = await service.confirm(action_id, body.approve, key_id, request.state.trace_id, store=store,
                                pending=PendingStore(rds))
    return ConfirmResponse.model_validate(out)
