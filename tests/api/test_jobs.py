"""HW4 A11 (plan §2.3, §2.7, §2.10): background jobs over arq. POST /v1/jobs enqueues a question, an arq worker
answers it through the same pipeline (AgentService.prepare + run), GET /v1/jobs/{job_id} reports its status.

arq runs over fakeredis here (checked: arq 0.28 + fakeredis 2.41 + lupa): one FakeServer holds both the API's
text client (decode_responses=True) and the arq pool (ArqRedis on a bytes FakeRedis connection pool). The only
gap is INFO (fakeredis has no INFO command), used by arq's Worker.main for a start-up log line only:
`arq.worker.log_redis_info` is replaced by a no-op in these tests. A burst Worker (burst=True,
handle_signals=False) then runs the queued jobs to the end and returns. No JobQueue double is needed.

Seams the tests rely on (to implement in api/):
- api.deps.get_arq(request) -> arq.connections.ArqRedis: the process's arq pool (app.state.arq, built in the
  lifespan WITHOUT connecting, e.g. ArqRedis.from_url(settings.redis_url); closed at shutdown). Overridden here.
- api.jobs:
    JOB_ID_RE                 ^[0-9a-f]{32}$ (uuid4 hex); a path id that does not match is 404 (or 422) before
                              any Redis read
    owner_key(job_id)         -> "ae:job:{job_id}:owner" (value key_id, SET EX = WorkerSettings.keep_result)
    enqueue(...) / status(...) the functions the routes call (signatures are the implementer's choice)
- api.routes.jobs (included by create_app):
    POST /v1/jobs   body = AskRequest; auth (401), body / length (422), rate limit and budget (429) BEFORE the
                    enqueue; then enqueue_job("ask_job", key_id, question, session_id, trace_id, _job_id=uuid4 hex)
                    -> 202 JobAccepted {job_id, status: "queued"} + Location: /v1/jobs/{job_id}
    GET /v1/jobs/{job_id}  owner check (foreign / unknown / malformed -> 404 not_found, the same for all)
                    -> 200 JobStatus; arq queued|deferred -> "queued", in_progress -> "running", complete ->
                    "done" (result = AskResponse) or "failed" (error code, e.g. model_unavailable; never a 500)
- api.schemas:
    JobAccepted(job_id: str, status: "queued")
    JobStatus(job_id: str, status: queued|running|done|failed, result: AskResponse | None = None,
              error: str | None = None, message: str | None = None)              (extra="forbid" as all bodies)
- api.worker:
    async ask_job(ctx, key_id, question, session_id, trace_id) -> dict: one turn through ctx["service"]
        (prepare + run, with SessionStore / Limiter on ctx["app_redis"]: the session is saved, the budget charged
        once per finished turn). Returns the AskResponse fields (JSON-able); the model down (stop llm_error) ->
        the job ends "failed" with error "model_unavailable" (returned or raised: the status route maps it).
    ctx keys (besides arq's own redis / job_id / job_try / ...): "settings", "runtime" (AgentRuntime), "service"
        (AgentService), "llm" (an agent.llm.LLM over ONE AsyncOpenAI client), "app_redis" (redis.asyncio,
        decode_responses=True; arq's ctx["redis"] is the bytes ArqRedis pool).
    async startup(ctx): ctx.get("settings") or Settings.load(); builds and starts the runtime, the service, the one
        LLM client and app_redis (lazy, no connect); async shutdown(ctx) closes them.
    WorkerSettings: functions contain ask_job; on_startup = startup, on_shutdown = shutdown; max_jobs=4,
        job_timeout=120, max_tries=2, keep_result=86400, health_check_interval=30; redis_settings from REDIS_URL.

Crash test choice: under the API's autonomy "confirm" a job cannot write the watchlist (the side effect is
declined, pending/confirm is 3b), so "one watchlist row" is not reachable here. Instead the retry is checked for
exactly one saved session turn, one result and one budget charge (plan §2.10: a dead worker's job comes back after
its arq:in-progress key expires and runs once more, max_tries=2).
"""
import asyncio
import re
import uuid

import fakeredis
import httpx
import pytest
from openai import APIConnectionError

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM
from api.jobs import ARQ_SERIALIZERS, arq_job  # noqa: F401  (JSON job records, 3b)

pytestmark = pytest.mark.anyio

Q = "Що пишуть про NVDA?"
OTHER_KEY = "other-key-0123456789"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
TURN_TOKENS = 120                       # one EndlessLLM call: text_reply(tin=100, tout=20)


class DownLLM(FakeLLM):
    """Every call fails as after the client's retries (a RETRYABLE error) -> stop llm_error."""

    def __init__(self):
        super().__init__([])

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": messages})
        raise APIConnectionError(request=httpx.Request("POST", "http://model.test/v1/chat/completions"))


class WorkerDied(BaseException):
    """The worker process dies mid-turn (not an Exception: nothing in the pipeline may swallow it)."""


class DyingLLM(FakeLLM):
    def __init__(self):
        super().__init__([])

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": messages})
        raise WorkerDied()


# ---------------------------------------------------------------- fixtures and helpers

@pytest.fixture(autouse=True)
def no_redis_info(monkeypatch):
    """fakeredis has no INFO; arq's Worker.main only logs it at start-up."""
    import arq.worker

    async def quiet(*args, **kwargs):
        return None
    monkeypatch.setattr(arq.worker, "log_redis_info", quiet)


@pytest.fixture
def server():
    return fakeredis.FakeServer()


def text_redis(server):
    return fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)


def arq_pool(server):
    from arq.connections import ArqRedis
    return ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool,
                    **ARQ_SERIALIZERS)


@pytest.fixture
def rds(server):
    return text_redis(server)


@pytest.fixture
def pool(server):
    return arq_pool(server)


def jobs_app(settings, rds, pool, llm=None):
    from api.deps import get_arq
    app = make_app(settings, redis=rds, llm=llm or EndlessLLM())
    app.dependency_overrides[get_arq] = lambda: pool
    return app


def key_id(key: str = API_KEY) -> str:
    from api.settings import key_digest
    return key_digest(key)[:16]


async def post_job(client, question=Q, key=API_KEY, **extra):
    headers = {"X-API-Key": key} if key is not None else {}
    return await client.post("/v1/jobs", json={"question": question, **extra}, headers=headers)


async def get_job(client, job_id, key=API_KEY):
    return await client.get(f"/v1/jobs/{job_id}", headers={"X-API-Key": key})


async def queue_len(rds) -> int:
    return await rds.zcard("arq:queue")


async def worker_ctx(settings, rds, llm) -> dict:
    """The worker's own start-up (api.worker.startup), then its model and Redis replaced by the test doubles."""
    import api.worker
    ctx = {"settings": settings}
    await api.worker.startup(ctx)
    ctx["llm"], ctx["app_redis"] = llm, rds
    return ctx


async def run_worker(pool, ctx: dict):
    """A burst arq worker with the WorkerSettings of api.worker: runs every queued job to the end, then returns."""
    from arq.worker import Worker
    from api.worker import WorkerSettings as W
    worker = Worker(functions=W.functions, redis_pool=pool, **ARQ_SERIALIZERS,
                    burst=True, handle_signals=False, poll_delay=0.01,
                    max_jobs=W.max_jobs, job_timeout=W.job_timeout, max_tries=W.max_tries,
                    keep_result=W.keep_result, ctx=ctx)
    try:
        await asyncio.wait_for(worker.main(), 20)
    finally:
        await worker.close()
    return worker


def error_of(r) -> str:
    from api.schemas import ErrorBody
    return ErrorBody.model_validate(r.json()).error


# ---------------------------------------------------------------- tests

async def test_worker_settings_and_startup(settings, openai_fake):
    """WorkerSettings as in plan §2.10; startup builds the runtime, the service and ONE model client."""
    import api.worker
    W = api.worker.WorkerSettings
    assert (W.max_jobs, W.job_timeout, W.max_tries, W.keep_result, W.health_check_interval) == (4, 120, 2, 86400, 30)
    names = [getattr(f, "name", getattr(f, "__name__", None)) for f in W.functions]
    assert "ask_job" in names
    assert W.on_startup is api.worker.startup and W.on_shutdown is api.worker.shutdown
    ctx = {"settings": settings}
    await api.worker.startup(ctx)
    try:
        for k in ("runtime", "service", "llm", "app_redis"):
            assert ctx.get(k) is not None, k
        assert len(openai_fake.instances) == 1
    finally:
        await api.worker.shutdown(ctx)


async def test_post_job_202_job_id_location(tmp_path, openai_fake, rds, pool, monkeypatch):
    import api.limits
    from api.schemas import JobAccepted
    from api.settings import Settings
    from api.worker import WorkerSettings
    monkeypatch.setattr(api.limits, "now", lambda: 1796682615.0)        # all requests in the same minute
    s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                      memory_db=str(tmp_path / "m.sqlite"), rate_limit={"per_minute": 1})
    llm = EndlessLLM()
    async with running(jobs_app(s, rds, pool, llm)) as client:
        # input checks first: nothing is enqueued, nothing counts toward the rate limit
        assert (await post_job(client, key=None)).status_code == 401
        bad = [{"question": "   "}, {"question": Q, "extra": 1}, {"question": Q, "session_id": "nope"},
               {"question": "x" * (s.max_question_chars + 1)}]
        for body in bad:
            r = await client.post("/v1/jobs", json=body, headers={"X-API-Key": API_KEY})
            assert r.status_code == 422, (body, r.text)
            assert r.headers["content-type"].startswith("application/json")
            assert error_of(r) == "invalid_request"
        assert await queue_len(rds) == 0

        r = await post_job(client)
        assert r.status_code == 202, r.text
        acc = JobAccepted.model_validate(r.json())
        assert acc.status == "queued" and HEX32.match(acc.job_id), acc
        assert r.headers["Location"] == f"/v1/jobs/{acc.job_id}"
        assert r.headers.get("X-Trace-Id")
        assert await queue_len(rds) == 1
        owner = f"ae:job:{acc.job_id}:owner"
        assert await rds.get(owner) == key_id()
        assert WorkerSettings.keep_result - 5 <= await rds.ttl(owner) <= WorkerSettings.keep_result

        # the arq job carries (key_id, question, session_id, trace_id) for ask_job
        info = await arq_job(acc.job_id, pool).info()
        assert info.function == "ask_job"
        assert info.args[:3] == (key_id(), Q, None) and info.args[3] == r.headers["X-Trace-Id"], info.args

        r2 = await post_job(client)                      # over per_minute = 1
        assert r2.status_code == 429, r2.text
        assert r2.headers["content-type"].startswith("application/json")
        assert error_of(r2) == "rate_limited" and int(r2.headers["Retry-After"]) > 0
        assert await queue_len(rds) == 1                 # the refused job was never enqueued
    assert not llm.calls                                 # the API never runs the turn itself


async def test_status_queued_then_done(settings, rds, pool):
    from api.schemas import AskResponse, JobStatus
    llm = EndlessLLM()
    async with running(jobs_app(settings, rds, pool)) as client:
        job_id = (await post_job(client)).json()["job_id"]
        r = await get_job(client, job_id)
        assert r.status_code == 200, r.text
        st = JobStatus.model_validate(r.json())
        assert (st.job_id, st.status, st.result, st.error) == (job_id, "queued", None, None)

        await rds.set(f"arq:in-progress:{job_id}", "1", px=60_000)     # a worker holds it
        assert JobStatus.model_validate((await get_job(client, job_id)).json()).status == "running"
        await rds.delete(f"arq:in-progress:{job_id}")

        ctx = await worker_ctx(settings, rds, llm)
        try:
            await run_worker(pool, ctx)
        finally:
            import api.worker
            await api.worker.shutdown(ctx)
        r = await get_job(client, job_id)
    assert r.status_code == 200, r.text
    st = JobStatus.model_validate(r.json())
    assert st.status == "done" and st.error is None, st
    res = AskResponse.model_validate(st.result.model_dump())
    assert res.answer == ANSWER and res.user_turn_id == 1 and HEX32.match(res.session_id)
    assert len(llm.calls) == 1
    assert await rds.exists(f"ae:sess:{res.session_id}")            # the worker saved the session


async def test_ask_job_direct_returns_response(settings, rds):
    """ask_job(ctx, ...) called directly (no arq): the AskResponse fields of the turn, the budget charged once."""
    import api.worker
    from api.schemas import AskResponse
    llm = EndlessLLM()
    ctx = await worker_ctx(settings, rds, llm)
    trace_id = uuid.uuid4().hex
    try:
        out = await api.worker.ask_job(ctx, key_id(), Q, None, trace_id)
    finally:
        await api.worker.shutdown(ctx)
    res = AskResponse.model_validate(out)
    assert res.answer == ANSWER and res.trace_id == trace_id
    budget = [k async for k in rds.scan_iter(f"ae:budget:{key_id()}:*")]
    assert len(budget) == 1 and int(await rds.hget(budget[0], "tokens")) == TURN_TOKENS


async def test_foreign_key_404(settings, rds, pool):
    async with running(jobs_app(settings, rds, pool)) as client:
        job_id = (await post_job(client)).json()["job_id"]
        r = await get_job(client, job_id, key=OTHER_KEY)
        assert r.status_code == 404, r.text
        assert error_of(r) == "not_found"
        assert (await get_job(client, job_id)).status_code == 200            # the owner still sees it
        r401 = await client.get(f"/v1/jobs/{job_id}")
        assert r401.status_code == 401


async def test_unknown_404(settings, rds, pool):
    async with running(jobs_app(settings, rds, pool)) as client:
        unknown = await get_job(client, uuid.uuid4().hex)
        assert unknown.status_code == 404 and error_of(unknown) == "not_found"

        # a non-uuid id that DOES exist in Redis for this key: refused by the id whitelist before any read
        evil = "zz-not-a-uuid"
        await rds.set(f"ae:job:{evil}:owner", key_id(), ex=600)
        await pool.enqueue_job("ask_job", key_id(), Q, None, "t" * 32, _job_id=evil)
        for bad in (evil, "*", "abc", "A" * 32, "%2A", "ae:budget:x"):
            r = await get_job(client, bad)
            assert r.status_code in (404, 422), (bad, r.status_code, r.text)
            assert r.headers["content-type"].startswith("application/json"), bad
            assert "result" not in r.json()


async def test_job_survives_api_restart(settings, server):
    from api.schemas import JobStatus
    rds1, pool1 = text_redis(server), arq_pool(server)
    async with running(jobs_app(settings, rds1, pool1)) as client:
        job_id = (await post_job(client)).json()["job_id"]
    await pool1.aclose()
    await rds1.aclose()                                  # API #1 is gone; Redis (the FakeServer) stays

    rds2, pool2 = text_redis(server), arq_pool(server)
    llm = EndlessLLM()
    async with running(jobs_app(settings, rds2, pool2)) as client:
        st = JobStatus.model_validate((await get_job(client, job_id)).json())
        assert st.status == "queued"
        ctx = await worker_ctx(settings, rds2, llm)
        try:
            await run_worker(pool2, ctx)
        finally:
            import api.worker
            await api.worker.shutdown(ctx)
        r = await get_job(client, job_id)
    st = JobStatus.model_validate(r.json())
    assert st.status == "done" and st.result.answer == ANSWER, st
    assert len(llm.calls) == 1


async def test_job_model_down_failed_not_500(settings, rds, pool):
    from api.schemas import JobStatus
    llm = DownLLM()
    async with running(jobs_app(settings, rds, pool)) as client:
        job_id = (await post_job(client)).json()["job_id"]
        ctx = await worker_ctx(settings, rds, llm)
        try:
            await run_worker(pool, ctx)
        finally:
            import api.worker
            await api.worker.shutdown(ctx)
        r = await get_job(client, job_id)
    assert r.status_code == 200, r.text
    st = JobStatus.model_validate(r.json())
    assert st.status == "failed" and st.error == "model_unavailable" and st.result is None, st
    assert llm.calls
    assert not [k async for k in rds.scan_iter("ae:sess:*")]      # a failed turn saves no session


async def test_worker_crash_job_retried_once_idempotent(settings, rds, pool):
    """A worker picks the job up (arq:in-progress set, arq:retry = 1) and dies mid-turn. After the in-progress key
    expires arq hands the job out again (try 2 of max_tries=2): one finished turn, one saved session, one result,
    one budget charge."""
    import api.worker
    from api.schemas import JobStatus
    async with running(jobs_app(settings, rds, pool)) as client:
        job_id = (await post_job(client)).json()["job_id"]
        info = await arq_job(job_id, pool).info()

        # attempt 1: what a worker does before it runs the function, then the process dies inside the turn
        await rds.set(f"arq:in-progress:{job_id}", "1", px=100)
        await rds.incr(f"arq:retry:{job_id}")
        dying = DyingLLM()
        ctx1 = await worker_ctx(settings, rds, dying)
        try:
            with pytest.raises(WorkerDied):
                await api.worker.ask_job({**ctx1, "job_id": job_id, "job_try": 1}, *info.args)
        finally:
            await api.worker.shutdown(ctx1)
        assert dying.calls
        assert JobStatus.model_validate((await get_job(client, job_id)).json()).status == "running"

        await asyncio.sleep(0.2)                         # the dead worker's in-progress key expires
        llm = EndlessLLM()
        ctx2 = await worker_ctx(settings, rds, llm)
        try:
            await run_worker(pool, ctx2)
        finally:
            await api.worker.shutdown(ctx2)
        r = await get_job(client, job_id)
        st = JobStatus.model_validate(r.json())
        assert st.status == "done", st
        result = await arq_job(job_id, pool).result_info()
        assert result.job_try == 2 and result.success

    assert len(llm.calls) == 1                           # the retry ran the turn exactly once
    sessions = [k async for k in rds.scan_iter("ae:sess:*") if not k.endswith(":lock")]
    assert sessions == [f"ae:sess:{st.result.session_id}"], sessions
    assert st.result.user_turn_id == 1
    budget = [k async for k in rds.scan_iter(f"ae:budget:{key_id()}:*")]
    assert len(budget) == 1 and int(await rds.hget(budget[0], "tokens")) == TURN_TOKENS    # charged once


# ---------------------------------------------------------------- HW4 3b: arq jobs as JSON, not pickle

def test_job_serializer_json_round_trip():
    """api.jobs.job_serializer / job_deserializer: arq's job and result dicts as UTF-8 JSON; args come back as a
    tuple (as with pickle); JobFailed comes back as JobFailed, any other exception as a JobError (type + text);
    a value JSON cannot hold raises (arq then stores 'unable to serialize result' as a failed result)."""
    import json
    from api import jobs
    data = {"t": 1, "f": "ask_job", "a": ("k" * 16, Q, None, "t" * 32), "k": {"no_cache": True}, "et": 1}
    raw = jobs.job_serializer(data)
    assert isinstance(raw, bytes) and json.loads(raw.decode("utf-8"))["a"][1] == Q
    back = jobs.job_deserializer(raw)
    assert back["a"] == data["a"] and isinstance(back["a"], tuple) and back["k"] == {"no_cache": True}

    failed = jobs.job_deserializer(jobs.job_serializer({**data, "s": False, "r": jobs.JobFailed("x_err", "msg")}))
    assert isinstance(failed["r"], jobs.JobFailed) and (failed["r"].error, failed["r"].message) == ("x_err", "msg")
    other = jobs.job_deserializer(jobs.job_serializer({**data, "s": False, "r": TimeoutError("slow")}))
    assert isinstance(other["r"], jobs.JobError) and not isinstance(other["r"], jobs.JobFailed)
    assert other["r"].kind == "TimeoutError" and "slow" in str(other["r"])
    with pytest.raises(TypeError):
        jobs.job_serializer({**data, "r": object()})


def test_worker_and_pools_share_the_json_serializer():
    from api import jobs
    from api.worker import WorkerSettings
    assert WorkerSettings.job_serializer is jobs.job_serializer
    assert WorkerSettings.job_deserializer is jobs.job_deserializer
    pool = jobs.arq_from_url("redis://localhost:6379/0")     # no connection yet
    assert pool.job_serializer is jobs.job_serializer and pool.job_deserializer is jobs.job_deserializer
    assert jobs.arq_job("a" * 32, pool)._deserializer is jobs.job_deserializer


async def test_enqueue_refuses_a_pickle_pool(server, rds):
    """A pool without the JSON serializer would queue pickle the worker cannot read: refused, nothing queued."""
    from arq.connections import ArqRedis
    from api import jobs
    plain = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool)
    with pytest.raises(RuntimeError, match="JSON"):
        await jobs.enqueue(plain, rds, key_id(), Q, None, "t" * 32)
    assert await queue_len(rds) == 0


async def test_job_and_result_stored_as_json(settings, server, rds, pool):
    """A job round-trips through Redis as JSON: arq:job:{id} (args) and arq:result:{id} (the response / the
    JobFailed) are UTF-8 JSON, never pickle; the status reads them back."""
    import json
    from api.schemas import JobStatus
    raw_redis = fakeredis.aioredis.FakeRedis(server=server)          # bytes: what is stored
    async with running(jobs_app(settings, rds, pool)) as client:
        ok_id = (await post_job(client)).json()["job_id"]
        queued = json.loads((await raw_redis.get(f"arq:job:{ok_id}")).decode("utf-8"))
        assert queued["f"] == "ask_job" and queued["a"][0] == key_id() and queued["a"][1] == Q
        ctx = await worker_ctx(settings, rds, EndlessLLM())
        try:
            await run_worker(pool, ctx)
            down_id = (await post_job(client, question="Що пишуть про AMD?")).json()["job_id"]
            ctx["llm"] = DownLLM()
            await run_worker(pool, ctx)
        finally:
            import api.worker
            await api.worker.shutdown(ctx)
        done = json.loads((await raw_redis.get(f"arq:result:{ok_id}")).decode("utf-8"))
        assert done["s"] is True and done["r"]["answer"] == ANSWER
        failed = json.loads((await raw_redis.get(f"arq:result:{down_id}")).decode("utf-8"))
        assert failed["s"] is False and failed["r"]["__exception__"] == "JobFailed"
        assert failed["r"]["error"] == "model_unavailable"
        st_ok = JobStatus.model_validate((await get_job(client, ok_id)).json())
        st_down = JobStatus.model_validate((await get_job(client, down_id)).json())
    assert st_ok.status == "done" and st_ok.result.answer == ANSWER
    assert (st_down.status, st_down.error) == ("failed", "model_unavailable")
