"""Background jobs over arq (HW4 A11, plan §2.3, §2.7, §2.10): what the routes and the worker share.

    ae:job:{job_id}:owner   key_id of the API key that enqueued the job, SET EX = KEEP_RESULT_S (as long as arq
                            keeps the result); GET /v1/jobs/{id} of any other key is 404, as for an unknown id
    ae:job:{job_id}:turn    the job's one turn (review F12), JSON, SET NX EX = KEEP_RESULT_S by the worker BEFORE
                            the turn: {"state": "running", "try": n}; after it {"state": "done", "response":
                            AskResponse fields} or {"state": "failed", "error", "message"}. A retry of the job (a
                            worker that died before arq stored the result) returns the stored outcome: no second
                            turn, no second charge. "running" left by a try that died mid-turn (killed or
                            cancelled: no outcome, no session saved, what it spent already charged) -> the retry
                            runs the turn (arq's in-progress key keeps two tries from running at once).
    arq:queue, arq:job:{id}, arq:result:{id}, arq:in-progress:{id}, arq:retry:{id}   arq's own keys

job_id is a uuid4 hex (JOB_ID_RE); a path id that does not match is 404 before any Redis read, so no path value
ever reaches a Redis key name.

Limits: the rate limit and the budget are checked by POST /v1/jobs before the enqueue. The worker does NOT count
the job toward the per-minute rate again (JobLimiter.check = the budget check only: a read); the budget is
charged after the turn, exactly as for /v1/ask (AgentService._after_turn).

A job that ends with an error the client should see (the model down, a 404 / 409 session, the budget spent
meanwhile) raises JobFailed(error, message) in the worker: arq finishes it (success=False, no retry: only
Retry / cancellation are retried) and status() maps it to "failed" with that code. Anything else that failed
(timeout, a crash past max_tries) is "failed" with job_failed, its details only in the worker's log.

Serialization (3b): arq's job and result records are JSON (job_serializer / job_deserializer), not pickle: nothing
read from Redis can run code when it is loaded. Both sides must agree: the API's pool (arq_from_url), the worker
(WorkerSettings.job_serializer / job_deserializer) and every Job read (arq_job). enqueue() refuses a pool without
them. An exception result is stored as {"__exception__": type name, ...}: JobFailed comes back as JobFailed, any
other as a JobError; the exception text is PII-masked first (3b review L7). Jobs queued in pickle format before
the switch can no longer be read (status: failed).
"""
import json
import logging
import re
import uuid

from arq.connections import ArqRedis
from arq.jobs import Job, JobStatus as ArqStatus
from redis.asyncio import ConnectionPool

from api.limits import Limiter
from guardrails.pii import mask_text
from api.schemas import AskResponse, JobStatus

log = logging.getLogger("api.jobs")

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
JOB_FUNCTION = "ask_job"
# arq WorkerSettings (plan §2.10); the owner key lives as long as the result
MAX_JOBS = 4
JOB_TIMEOUT_S = 120
MAX_TRIES = 2
KEEP_RESULT_S = 86400
HEALTH_CHECK_INTERVAL_S = 30

MODEL_UNAVAILABLE = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"
JOB_FAILED = "the job failed; retry with a new job"


class JobFailed(Exception):
    """A job that finished with an error code for the client (arq stores it as the job's result: job_serializer)."""

    def __init__(self, error: str, message: str):
        super().__init__(error, message)
        self.error, self.message = error, message


class JobError(Exception):
    """Any other exception a job ended with, as read back from its JSON result: the type name and the text."""

    def __init__(self, kind: str, text: str):
        super().__init__(f"{kind}: {text}")
        self.kind, self.text = kind, text


EXC_TAG = "__exception__"


def _encode(obj):
    """json default: exceptions (a job's failed result) as a tagged dict; anything else is a TypeError (arq then
    stores 'unable to serialize result' with success=False: surfaced as job_failed, never silently dropped)."""
    if isinstance(obj, JobFailed):
        return {EXC_TAG: "JobFailed", "error": obj.error, "message": mask_text(str(obj.message))}
    if isinstance(obj, BaseException):           # its text may quote the question: PII-masked before Redis (3b L7)
        return {EXC_TAG: type(obj).__name__, "text": mask_text(str(obj))}
    raise TypeError(f"not JSON serializable: {type(obj).__name__}")


def _decode(d: dict):
    tag = d.get(EXC_TAG)
    if tag is None:
        return d
    if tag == "JobFailed":
        return JobFailed(str(d.get("error")), str(d.get("message")))
    return JobError(str(tag), str(d.get("text", "")))


def job_serializer(data: dict) -> bytes:
    """arq job / result record -> UTF-8 JSON (instead of pickle)."""
    return json.dumps(data, ensure_ascii=False, default=_encode).encode("utf-8")


def job_deserializer(raw: bytes) -> dict:
    """UTF-8 JSON -> arq's record; the args back as a tuple (what arq and the pickle format gave)."""
    d = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw, object_hook=_decode)
    if isinstance(d.get("a"), list):
        d["a"] = tuple(d["a"])
    return d


ARQ_SERIALIZERS = {"job_serializer": job_serializer, "job_deserializer": job_deserializer}


def arq_from_url(url: str, **kwargs) -> ArqRedis:
    """The API's arq pool with the JSON serializers (ArqRedis.from_url would pass them to the connection pool);
    no connection is made here."""
    client = ArqRedis(ConnectionPool.from_url(url, **kwargs), **ARQ_SERIALIZERS)
    client.auto_close_connection_pool = True        # aclose() closes the pool, as with from_url
    return client


def arq_job(job_id: str, pool) -> Job:
    """arq's Job handle that reads the JSON records."""
    return Job(job_id, pool, _deserializer=job_deserializer)


class JobLimiter(Limiter):
    """The worker's limiter: no second rate-limit count (POST /v1/jobs did it), the budget re-read (it may have
    been spent while the job waited) and charged after the turn."""

    async def check(self, key_id: str) -> None:
        await self.check_budget(key_id)


def owner_key(job_id: str) -> str:
    return f"ae:job:{job_id}:owner"


def turn_key(job_id: str) -> str:
    return f"ae:job:{job_id}:turn"


def valid_job_id(job_id: str) -> bool:
    return bool(JOB_ID_RE.fullmatch(job_id or ""))


def prepare_question(question: str) -> str:
    """What of the user's question goes into the job (arq keeps the args in Redis with the result): PII masked.
    The route passes the question AgentService.admit already masked; masking again is a no-op safety net."""
    return mask_text(question)


async def enqueue(pool, rds, key_id: str, question: str, session_id: str | None, trace_id: str,
                  no_cache: bool = False) -> str:
    """Owner key first (so the status is readable at once), then the arq job; -> job_id."""
    if getattr(pool, "job_serializer", None) is not job_serializer:
        raise RuntimeError("the arq pool has no JSON job serializer (api.jobs.arq_from_url / ARQ_SERIALIZERS)")
    job_id = uuid.uuid4().hex
    await rds.set(owner_key(job_id), key_id, ex=KEEP_RESULT_S)
    job = await pool.enqueue_job(JOB_FUNCTION, key_id, prepare_question(question), session_id, trace_id,
                                 no_cache=no_cache, _job_id=job_id)
    if job is None:                                     # an id clash: impossible for uuid4, never silent
        raise RuntimeError("arq refused the job id")
    log.info("job %s queued (trace_id %s)", job_id, trace_id)
    return job_id


async def status(pool, rds, job_id: str, key_id: str) -> JobStatus | None:
    """The job's status for its owner; None = not found (malformed id, unknown, another key's, expired)."""
    if not valid_job_id(job_id):
        return None
    if await rds.get(owner_key(job_id)) != key_id:
        return None
    job = arq_job(job_id, pool)
    state = await job.status()
    if state in (ArqStatus.queued, ArqStatus.deferred):
        return JobStatus(job_id=job_id, status="queued")
    if state == ArqStatus.in_progress:
        return JobStatus(job_id=job_id, status="running")
    if state != ArqStatus.complete:
        return None
    try:
        info = await job.result_info()
    except Exception as e:                              # noqa: BLE001 - an unreadable result is a failed job
        log.error("job %s: result not readable: %s", job_id, type(e).__name__)
        return JobStatus(job_id=job_id, status="failed", error="job_failed", message=JOB_FAILED)
    if info is None:                                    # expired between the two reads
        return None
    if info.success:
        try:
            return JobStatus(job_id=job_id, status="done", result=AskResponse.model_validate(info.result))
        except Exception as e:                          # noqa: BLE001
            log.error("job %s: result is not an AskResponse: %s", job_id, type(e).__name__)
            return JobStatus(job_id=job_id, status="failed", error="job_failed", message=JOB_FAILED)
    if isinstance(info.result, JobFailed):
        return JobStatus(job_id=job_id, status="failed", error=info.result.error, message=info.result.message)
    return JobStatus(job_id=job_id, status="failed", error="job_failed", message=JOB_FAILED)
