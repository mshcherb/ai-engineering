"""POST /v1/jobs: a question answered in the background by the arq worker (api.worker). GET /v1/jobs/{job_id}: its
status (plan §2.7, §2.10).

POST refuses what /v1/ask refuses before anything is queued (AgentService.admit, the same admission path): 401 key,
422 body / length, 429 rate limit / budget (the per-minute count happens here, once), 404 a session_id that is not
this key's. Then the owner key and the
arq job -> 202 JobAccepted + Location. The API never runs the turn itself.
GET: queued | running | done (result = AskResponse) | failed (error, e.g. model_unavailable); a malformed,
unknown, expired or another key's job id is the same 404 not_found.
"""
from fastapi import APIRouter, Depends, Request, Response

from api import jobs
from api.deps import ApiError, get_arq, get_redis, get_service, get_settings, require_key
from api.limits import Limiter
from api.schemas import AskRequest, JobAccepted, JobStatus
from api.sessions import SessionStore
from obs import trace as obs_trace

router = APIRouter()
JOB_NOT_FOUND = "job not found"


@router.post("/v1/jobs", status_code=202, response_model=JobAccepted)
async def create_job(body: AskRequest, request: Request, response: Response, key_id: str = Depends(require_key),
                     settings=Depends(get_settings), rds=Depends(get_redis), pool=Depends(get_arq),
                     service=Depends(get_service)) -> JobAccepted:
    # the one admission path (length 422, PII mask, injection 400, limits 429, session ownership 404), as /v1/ask
    question, _ = await service.admit(body.question, key_id, body.session_id, limiter=Limiter(rds, settings),
                                      store=SessionStore(rds, settings.session.ttl_s, settings.session.lock_ttl_ms))
    job_id = await jobs.enqueue(pool, rds, key_id, question, body.session_id, request.state.trace_id,
                                no_cache=body.no_cache)          # only the masked question reaches arq
    obs_trace.note(stop="queued", job_id=job_id)         # the worker's spans carry the same trace_id (job args)
    response.headers["Location"] = f"/v1/jobs/{job_id}"
    return JobAccepted(job_id=job_id)


@router.get("/v1/jobs/{job_id}", response_model=JobStatus)
async def job_status(job_id: str, key_id: str = Depends(require_key), rds=Depends(get_redis),
                     pool=Depends(get_arq)) -> JobStatus:
    st = await jobs.status(pool, rds, job_id, key_id)
    if st is None:
        raise ApiError(404, "not_found", JOB_NOT_FOUND)
    return st
