"""POST /v1/jobs: a question answered in the background by the arq worker (api.worker). GET /v1/jobs/{job_id}: its
status (plan §2.7, §2.10).

POST refuses what /v1/ask refuses before anything is queued: 401 key, 422 body / length, 429 rate limit / budget
(the per-minute count happens here, once), 404 a session_id that is not this key's. Then the owner key and the
arq job -> 202 JobAccepted + Location. The API never runs the turn itself.
GET: queued | running | done (result = AskResponse) | failed (error, e.g. model_unavailable); a malformed,
unknown, expired or another key's job id is the same 404 not_found.
"""
from fastapi import APIRouter, Depends, Request, Response

from api import jobs
from api.deps import ApiError, get_arq, get_redis, get_settings, require_key
from api.limits import Limiter
from api.schemas import AskRequest, JobAccepted, JobStatus
from api.service import SESSION_NOT_FOUND
from api.sessions import SessionStore

router = APIRouter()
JOB_NOT_FOUND = "job not found"


@router.post("/v1/jobs", status_code=202, response_model=JobAccepted)
async def create_job(body: AskRequest, request: Request, response: Response, key_id: str = Depends(require_key),
                     settings=Depends(get_settings), rds=Depends(get_redis), pool=Depends(get_arq)) -> JobAccepted:
    if len(body.question) > settings.max_question_chars:
        raise ApiError(422, "invalid_request", f"question: at most {settings.max_question_chars} characters")
    # 3b: the input guardrails (400 guardrail_blocked) go here, before the limits (plan §1.2)
    await Limiter(rds, settings).check(key_id)
    if body.session_id is not None:
        store = SessionStore(rds, settings.session.ttl_s, settings.session.lock_ttl_ms)
        if await store.load(body.session_id, key_id) is None:
            raise ApiError(404, "not_found", SESSION_NOT_FOUND)
    job_id = await jobs.enqueue(pool, rds, key_id, body.question, body.session_id, request.state.trace_id,
                                no_cache=body.no_cache)
    response.headers["Location"] = f"/v1/jobs/{job_id}"
    return JobAccepted(job_id=job_id)


@router.get("/v1/jobs/{job_id}", response_model=JobStatus)
async def job_status(job_id: str, key_id: str = Depends(require_key), rds=Depends(get_redis),
                     pool=Depends(get_arq)) -> JobStatus:
    st = await jobs.status(pool, rds, job_id, key_id)
    if st is None:
        raise ApiError(404, "not_found", JOB_NOT_FOUND)
    return st
