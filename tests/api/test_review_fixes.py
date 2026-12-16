"""HW4 stage 3a review fixes (F1-F15). Each test names its item; F9's static part is in test_static_async.py.

Seams assumed (to implement in api/ and agent/):
- F3  AgentService.run charges the budget exactly once in `finally` with what the turn consumed so far, also when
      the turn is cancelled or raises after a model call (a running usage counter the service can read).
- F8  AgentService.admit(question, key_id, session_id, ...): the one admission path of /v1/ask, /v1/ask/stream
      and /v1/jobs (sync or async; looked up on the class, so a monkeypatched spy sees every call).
- F10 McpServer.acall: on MCPConnectionError one single-flight restart (to_thread(get)) and one retry; a failed
      restart leaves McpServer.client None, and /readyz and /v1/ask then answer 503 "mcp: unavailable" (generic)
      until the background recovery has the server up again (the recovery itself: test_mcp_recovery.py).
- F12 ae:job:{job_id}:turn (SET NX) and the finished response stored under the job; a retry of a job whose turn
      completed returns the stored response (no second turn, no second charge).
- F13 SessionStore.save(session, token=...) writes only while the lock holds `token` (else refused: False or an
      exception other than TypeError); AgentService.run saves with its own lock token.
- F14 ResponseCache.get: a malformed value is a miss (logged, the key deleted), never a 500.
- F15 AgentRuntime.wait_ready() (awaited by api.worker.startup instead of runtime._task).
"""
import asyncio
import inspect
import json
import logging
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import fakeredis
import httpx
import openai
import pytest
import yaml

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import LIMITS, FakeLLM, call, llm_cfg, text_reply, tool_reply
from api.jobs import ARQ_SERIALIZERS, arq_job  # noqa: F401  (JSON job records, 3b)

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[2]
Q = "Що пишуть про NVDA?"
OTHER_KEY = "other-key-0123456789"
SECRET = "SECRET-DETAIL-/opt/internal/path.sqlite"
TURN_TOKENS = 120                       # text_reply / tool_reply default: tin=100, tout=20


def key_id(key: str = API_KEY) -> str:
    from api.settings import key_digest
    return key_digest(key)[:16]


async def budget_tokens(rds, key: str = API_KEY) -> int:
    keys = [k async for k in rds.scan_iter(f"ae:budget:{key_id(key)}:*")]
    assert len(keys) <= 1, keys
    return int(await rds.hget(keys[0], "tokens") or 0) if keys else 0


def parse_sse(text: str) -> list[tuple[str, object]]:
    out = []
    for block in text.split("\n\n"):
        name = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if name:
            out.append((name, data))
    return out


# ================================================================ F1: no exception text in 503s

async def test_f1_readyz_and_precheck_hide_start_error(client, app, auth):
    app.state.runtime.error = f"OSError: [Errno 2] {SECRET}"
    ready = await client.get("/readyz")
    assert ready.status_code == 503, ready.text
    assert SECRET not in ready.text and "OSError" not in ready.text, ready.text
    assert "start failed" in ready.json()["message"]
    for path in ("/v1/ask", "/v1/ask/stream"):
        r = await client.post(path, json={"question": Q}, headers=auth)
        assert r.status_code == 503, (path, r.text)
        assert SECRET not in r.text and "OSError" not in r.text, (path, r.text)


# ================================================================ F2: stop is the code only

def test_f2_to_response_stop_is_code_only():
    from api.schemas import to_response
    trace = {"answer": "часткова", "session_id": "a" * 32, "user_turn_id": 1, "partial": True,
             "stop": "max_tokens: 1234 used + ~900 for the next call > 2000"}
    assert to_response(trace, "t" * 32).stop == "max_tokens"


async def test_f2_stop_code_in_json_sse_and_job(settings, redis_fake):
    import api.worker
    app = make_app(settings, redis=redis_fake, llm=EndlessLLM())
    async with running(app) as client:
        app.state.runtime.limits["max_steps"] = 0              # stop before the first call: "max_steps: 0 ..."
        r = await client.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        assert r.json()["stop"] == "max_steps", r.json()
        s = await client.post("/v1/ask/stream", json={"question": Q, "no_cache": True},
                              headers={"X-API-Key": API_KEY})
        done = [d for n, d in parse_sse(s.text) if n == "done"]
        assert done and done[0]["stop"] == "max_steps", s.text
    ctx = {"settings": settings}
    await api.worker.startup(ctx)
    ctx["llm"], ctx["app_redis"] = EndlessLLM(), redis_fake
    ctx["runtime"].limits["max_steps"] = 0
    try:
        out = await api.worker.ask_job(ctx, key_id(), Q, None, uuid.uuid4().hex, no_cache=True)
    finally:
        await api.worker.shutdown(ctx)
    assert out["stop"] == "max_steps", out


# ================================================================ F3: cancelled / raising turns are charged

async def service_parts(settings, rds):
    from api.limits import Limiter
    from api.runtime import AgentRuntime
    from api.service import AgentService
    runtime = AgentRuntime(settings)
    await runtime.start()
    return runtime, AgentService(runtime), Limiter(rds, settings)


def count_charges(monkeypatch) -> list:
    import api.limits
    calls, real = [], api.limits.Limiter.charge

    async def spy(self, key, trace):
        calls.append(dict(trace))
        return await real(self, key, trace)
    monkeypatch.setattr(api.limits.Limiter, "charge", spy)
    return calls


async def test_f3_cancelled_turn_is_charged_once(settings, redis_fake, monkeypatch):
    charges = count_charges(monkeypatch)
    runtime, service, limiter = await service_parts(settings, redis_fake)

    second_call = asyncio.Event()

    async def hang(messages, specs, max_tokens):
        second_call.set()
        await asyncio.sleep(30)
    llm = FakeLLM([tool_reply(call("no_such_tool")), hang])
    try:
        turn = await service.prepare(Q, key_id(), uuid.uuid4().hex, limiter=limiter)
        task = asyncio.create_task(service.run(turn, llm))
        # until the second model call has started (an event, not a polling window); the 30 s only bound a real
        # hang, and a turn that ends early (an error) ends the wait at once
        await wait_event_or_task(second_call, task)
        assert second_call.is_set(), task.result() if task.done() else "no second model call within 30 s"
        assert len(llm.calls) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await runtime.close()
    assert len(charges) == 1, charges
    assert await budget_tokens(redis_fake) == TURN_TOKENS


async def test_f3_turn_raising_after_model_call_is_charged_once(settings, redis_fake, monkeypatch):
    import agent.loop
    charges = count_charges(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("check failed after the model call")
    monkeypatch.setattr(agent.loop, "check_answer", boom)
    runtime, service, limiter = await service_parts(settings, redis_fake)
    llm = FakeLLM([text_reply("відповідь")])
    try:
        turn = await service.prepare(Q, key_id(), uuid.uuid4().hex, limiter=limiter)
        with pytest.raises(RuntimeError, match="check failed"):
            await service.run(turn, llm)
    finally:
        await runtime.close()
    assert len(llm.calls) == 1
    assert len(charges) == 1, charges
    assert await budget_tokens(redis_fake) == TURN_TOKENS


# ================================================================ F4: static max_length

def test_f4_question_static_max_length():
    from pydantic import ValidationError
    from api.schemas import AskRequest
    assert AskRequest.model_json_schema()["properties"]["question"].get("maxLength") == 20000
    AskRequest(question="x" * 20000)
    with pytest.raises(ValidationError):
        AskRequest(question="x" * 20001)


# ================================================================ F5 / F6: config files

def test_f5_compose_ports_bound_to_localhost():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    found = {}
    for name, svc in compose["services"].items():
        for p in svc.get("ports") or []:
            if isinstance(p, dict):
                ok = p.get("host_ip") == "127.0.0.1"
            else:
                ok = str(p).startswith("127.0.0.1:")
            found[(name, str(p))] = ok
    assert {"api", "ollama"} <= {n for n, _ in found}, found
    assert all(found.values()), found


@pytest.mark.parametrize("wf", ["ci.yml", "agent-evals.yml", "evals.yml"])
def test_f6_workflow_permissions_read_only(wf):
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / wf).read_text(encoding="utf-8"))
    assert doc.get("permissions") == {"contents": "read"}, doc.get("permissions")


# ================================================================ F7: weak API keys logged at startup

WEAK = "short-key-1"                    # 11 chars
STRONG = "s" * 24


async def test_f7_short_api_key_logged_not_refused(tmp_path, openai_fake, redis_fake, monkeypatch, caplog):
    from api.settings import Settings
    monkeypatch.setenv("API_KEYS", f"{KEY_NAME}:{API_KEY},weakling:{WEAK}")
    with caplog.at_level(logging.ERROR):
        s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                          memory_db=str(tmp_path / "m.sqlite"))
        async with running(make_app(s, redis=redis_fake, llm=EndlessLLM())) as client:
            assert (await client.get("/readyz")).status_code == 200        # still starts
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    weak = [m for m in errors if "weakling" in m or "#2" in m]
    assert weak, errors
    assert not [m for m in caplog.messages if WEAK in m or API_KEY in m], caplog.messages
    assert not [m for m in errors if KEY_NAME in m or "#1" in m], errors             # 25 chars: strong enough


async def test_f7_strong_keys_no_error(tmp_path, openai_fake, redis_fake, monkeypatch, caplog):
    from api.settings import Settings
    monkeypatch.setenv("API_KEYS", f"a:{STRONG},b:{API_KEY}")
    with caplog.at_level(logging.ERROR):
        s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                          memory_db=str(tmp_path / "m.sqlite"))
        async with running(make_app(s, redis=redis_fake, llm=EndlessLLM())):
            pass
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR and "API_KEYS" in r.getMessage()]


# ================================================================ F8: one admission path

ENDPOINTS = ["/v1/ask", "/v1/ask/stream", "/v1/jobs"]


def admit_spy(monkeypatch) -> list:
    import api.service
    calls, real = [], api.service.AgentService.admit      # AttributeError until admit exists

    def spy(self, *args, **kwargs):
        calls.append([*args, *kwargs.values()])
        return real(self, *args, **kwargs)
    monkeypatch.setattr(api.service.AgentService, "admit", spy)
    return calls


def jobs_app(settings, server, llm=None):
    """The app with Redis and the arq pool on one FakeServer."""
    from arq.connections import ArqRedis
    from api.deps import get_arq
    rds = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool,
                    **ARQ_SERIALIZERS)
    app = make_app(settings, redis=rds, llm=llm or EndlessLLM())
    app.dependency_overrides[get_arq] = lambda: pool
    return app


@pytest.mark.parametrize("path", ENDPOINTS)
async def test_f8_every_endpoint_goes_through_admit(settings, monkeypatch, path):
    calls = admit_spy(monkeypatch)
    async with running(jobs_app(settings, fakeredis.FakeServer())) as client:
        r = await client.post(path, json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        assert r.status_code in (200, 202), r.text
    assert len(calls) == 1, calls
    assert Q in calls[0] and key_id() in calls[0], calls


@pytest.mark.parametrize("path", ENDPOINTS)
async def test_f8_same_refusals_on_all_endpoints(tmp_path, openai_fake, monkeypatch, path):
    import api.limits
    from api.settings import Settings
    monkeypatch.setattr(api.limits, "now", lambda: 1796682615.0)       # one minute
    s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                      memory_db=str(tmp_path / "m.sqlite"), rate_limit={"per_minute": 2})
    h = {"X-API-Key": API_KEY}
    async with running(jobs_app(s, fakeredis.FakeServer())) as client:
        long = await client.post(path, json={"question": "x" * (s.max_question_chars + 1)}, headers=h)
        assert (long.status_code, long.json()["error"]) == (422, "invalid_request"), long.text
        unknown = await client.post(path, json={"question": Q, "session_id": uuid.uuid4().hex}, headers=h)
        assert (unknown.status_code, unknown.json()["error"]) == (404, "not_found"), unknown.text
        await client.post(path, json={"question": Q, "no_cache": True}, headers=h)
        limited = await client.post(path, json={"question": Q, "no_cache": True}, headers=h)
        assert (limited.status_code, limited.json()["error"]) == (429, "rate_limited"), limited.text


# ================================================================ F9: memory_prompt off the event loop

class BlockingMemory:
    """A long-term memory store whose reads block (time.sleep), as a slow SQLite file would."""
    prompt_max_tokens = 100

    def purge_expired(self):
        time.sleep(0.3)
        return {"expired": []}

    def active(self, user_id):
        time.sleep(0.3)
        return []

    def today(self):
        return "2026-12-08"


async def test_f9_memory_prompt_runs_off_the_loop():
    from agent.loop import arun_turn
    from agent.session import Session
    session = Session(user_id="u", memory=BlockingMemory(), today="2026-12-08")
    ticks, stop = [], asyncio.Event()

    async def ticker():
        while not stop.is_set():
            ticks.append(time.perf_counter())
            await asyncio.sleep(0.01)
    t = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    trace = await arun_turn(session, FakeLLM([text_reply("ok")]), "q", {}, [], "sys", dict(LIMITS))
    ticks.append(time.perf_counter())                       # the turn's end: a blocked loop shows as one gap
    stop.set()
    await t
    assert trace["answer"] == "ok" and trace["memory"] is not None
    gap = max(b - a for a, b in zip(ticks, ticks[1:]))
    assert gap < 0.2, f"event loop blocked for {gap:.2f} s by memory_prompt"


# ================================================================ F10: MCP restart in acall, /readyz

class DeadClient:
    group = "basic"

    def __init__(self):
        self.closed = 0

    async def acall(self, name, args, timeout):
        from agent.mcp_client import MCPConnectionError
        raise MCPConnectionError("server process gone")

    def ping(self, timeout=5):
        return False

    def close(self):
        self.closed += 1


class LiveClient(DeadClient):
    async def acall(self, name, args, timeout):
        await asyncio.sleep(0)
        return {"ok": name}

    def ping(self, timeout=5):
        return True


class FlakyNewClient(DeadClient):
    def ping(self, timeout=5):
        return True


def patch_start(monkeypatch, factory) -> list:
    import agent.mcp_tools
    starts = []

    def fake_start(*args, **kwargs):
        time.sleep(0.05)                                    # the spawn takes a while (callers overlap)
        starts.append(1)
        return factory()
    monkeypatch.setattr(agent.mcp_tools, "start_mcp", fake_start)
    return starts


async def test_f10_acall_restarts_once_after_connection_error(monkeypatch):
    from agent.mcp_tools import McpServer
    starts = patch_start(monkeypatch, LiveClient)
    server = McpServer({}, notice=lambda m: None)
    server.client = old = DeadClient()
    out = await asyncio.wait_for(server.acall("list_sources", {}, 5), 10)
    assert out == {"ok": "list_sources"}
    assert len(starts) == 1 and old.closed >= 1


async def test_f10_concurrent_callers_share_one_restart(monkeypatch):
    from agent.mcp_tools import McpServer
    starts = patch_start(monkeypatch, LiveClient)
    server = McpServer({}, notice=lambda m: None)
    server.client = DeadClient()
    outs = await asyncio.wait_for(asyncio.gather(*(server.acall("get_post", {}, 5) for _ in range(5))), 10)
    assert outs == [{"ok": "get_post"}] * 5
    assert len(starts) == 1, starts


async def test_f10_restart_only_once_then_error(monkeypatch):
    from agent.mcp_client import MCPConnectionError
    from agent.mcp_tools import McpServer
    starts = patch_start(monkeypatch, FlakyNewClient)
    server = McpServer({}, notice=lambda m: None)
    server.client = DeadClient()
    with pytest.raises(MCPConnectionError):
        await asyncio.wait_for(server.acall("list_sources", {}, 5), 10)
    assert len(starts) == 1, starts


async def test_f10_readyz_mcp_unavailable_generic(client, app, auth, monkeypatch):
    """While the server is down (the supervised server of a process, its recovery waiting out the 1 s backoff and
    failing again): 503 with the generic reason, never the cause."""
    import agent.mcp_tools
    from agent.mcp_client import MCPConnectionError
    from agent.mcp_tools import McpServer

    def failing_start(*a, **k):
        raise MCPConnectionError(f"spawn failed: {SECRET}")
    monkeypatch.setattr(agent.mcp_tools, "start_mcp", failing_start)
    rt = app.state.runtime
    rt.mcp = McpServer(rt.acfg, notice=lambda m: None, supervised=True)     # as api.runtime builds it
    rt.mcp.client = DeadClient()
    with pytest.raises(MCPConnectionError):
        await asyncio.wait_for(rt.mcp.acall("list_sources", {}, 5), 10)
    assert rt.mcp.client is None                              # the restart failed
    for r in (await client.get("/readyz"),
              await client.post("/v1/ask", json={"question": Q}, headers=auth)):
        assert r.status_code == 503, r.text
        assert r.json()["error"] == "not_ready" and "mcp: unavailable" in r.json()["message"], r.text
        assert SECRET not in r.text and "MCPConnectionError" not in r.text, r.text


# ================================================================ F11: the model stream is closed and bounded

def chunk_obj(text):
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content=text,
                                                                                      tool_calls=None))])


class FakeStream:
    """openai.AsyncStream stand-in: yields text chunks (then waits `hang` s); records whether it was closed."""

    def __init__(self, pieces, hang=0.0):
        self.pieces, self.hang, self.closed = pieces, hang, False

    async def __aiter__(self):
        for p in self.pieces:
            yield chunk_obj(p)
        if self.hang:
            await asyncio.sleep(self.hang)

    async def close(self):
        self.closed = True

    aclose = close

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()


class StreamClient:
    def __init__(self, stream):
        self.stream = stream
        self.chat = SimpleNamespace(completions=self)

    def with_options(self, **kw):
        return self

    async def create(self, **kw):
        return self.stream


async def test_f11_stream_closed_on_error():
    from agent.llm import LLM
    stream = FakeStream(["a", "b", "c"])
    llm = LLM("r", llm_cfg(), client=StreamClient(stream))

    def bad_delta(piece):
        raise ValueError("consumer failed")
    with pytest.raises(ValueError):
        await llm.achat([{"role": "user", "content": "q"}], on_delta=bad_delta)
    assert stream.closed


async def test_f11_stream_closed_on_cancel():
    from agent.llm import LLM
    stream = FakeStream(["a"], hang=30)
    llm = LLM("r", llm_cfg(), client=StreamClient(stream))
    got = asyncio.Event()
    task = asyncio.create_task(llm.achat([{"role": "user", "content": "q"}], on_delta=lambda p: got.set()))
    await asyncio.wait_for(got.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed


def sse_bytes(c: dict) -> bytes:
    return f"data: {json.dumps(c)}\n\n".encode()


async def test_f11_deadline_bounds_a_trickling_stream():
    """Each chunk comes well within the per-read timeout, but the whole stream would take ~6 s: the request
    deadline (0.6 s) must cut it."""
    from agent.llm import LLM

    async def body():
        for i in range(30):
            await asyncio.sleep(0.2)
            yield sse_bytes({"id": "g", "object": "chat.completion.chunk", "created": 0, "model": "fake/model",
                             "choices": [{"index": 0, "delta": {"content": f"p{i} "}, "finish_reason": None}]})
        yield b"data: [DONE]\n\n"

    async def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())
    client = openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    llm = LLM("r", llm_cfg(timeout_s=60), client=client)
    t0 = time.perf_counter()
    with pytest.raises(TimeoutError):                       # OutOfTime is a TimeoutError
        await llm.achat([{"role": "user", "content": "q"}], on_delta=lambda p: None,
                        deadline=time.perf_counter() + 0.6)
    assert time.perf_counter() - t0 < 2.0


# ================================================================ F12: jobs idempotent per job_id

@pytest.fixture
def no_redis_info(monkeypatch):
    import arq.worker

    async def quiet(*args, **kwargs):
        return None
    monkeypatch.setattr(arq.worker, "log_redis_info", quiet)


class WorkerDied(BaseException):
    pass


async def test_f12_crash_after_save_retry_returns_stored_response(settings, no_redis_info):
    """Try 1 runs the whole turn (session saved, budget charged, response stored under the job), then the worker
    dies before arq records the result. Try 2 must return the stored response: one turn, one charge."""
    import api.worker
    from arq.connections import ArqRedis
    from arq.worker import Worker
    from api.schemas import JobStatus
    server = fakeredis.FakeServer()
    rds = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool,
                    **ARQ_SERIALIZERS)
    from api.deps import get_arq
    app = make_app(settings, redis=rds, llm=EndlessLLM())
    app.dependency_overrides[get_arq] = lambda: pool
    W = api.worker.WorkerSettings
    async with running(app) as client:
        job_id = (await client.post("/v1/jobs", json={"question": Q, "no_cache": True},
                                    headers={"X-API-Key": API_KEY})).json()["job_id"]
        info = await arq_job(job_id, pool).info()

        await rds.set(f"arq:in-progress:{job_id}", "1", px=100)
        await rds.incr(f"arq:retry:{job_id}")
        llm1 = EndlessLLM()
        ctx1 = {"settings": settings}
        await api.worker.startup(ctx1)
        ctx1["llm"], ctx1["app_redis"] = llm1, rds
        try:
            out1 = await api.worker.ask_job({**ctx1, "job_id": job_id, "job_try": 1}, *info.args)
        finally:
            await api.worker.shutdown(ctx1)
        # ... and here the worker process dies: arq never stores the result of try 1
        assert len(llm1.calls) == 1

        await asyncio.sleep(0.2)
        llm2 = EndlessLLM()
        ctx2 = {"settings": settings}
        await api.worker.startup(ctx2)
        ctx2["llm"], ctx2["app_redis"] = llm2, rds
        worker = Worker(functions=W.functions, redis_pool=pool, **ARQ_SERIALIZERS,
                    burst=True, handle_signals=False, poll_delay=0.01,
                        max_jobs=W.max_jobs, job_timeout=W.job_timeout, max_tries=W.max_tries,
                        keep_result=W.keep_result, ctx=ctx2)
        try:
            await asyncio.wait_for(worker.main(), 20)
        finally:
            await worker.close()
            await api.worker.shutdown(ctx2)
        st = JobStatus.model_validate((await client.get(f"/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY})).json())
    assert st.status == "done", st
    assert llm2.calls == [], "the retry ran a second turn"
    assert st.result.model_dump() == out1
    sessions = [k async for k in rds.scan_iter("ae:sess:*") if not k.endswith(":lock")]
    assert sessions == [f"ae:sess:{out1['session_id']}"], sessions
    assert await budget_tokens(rds) == TURN_TOKENS                  # charged once
    assert await rds.exists(f"ae:job:{job_id}:turn")


# ================================================================ F13: session save fenced by the lock token

async def test_f13_store_save_with_foreign_token_refused(redis_fake):
    from agent.session import Session
    from api.sessions import SessionStore
    store = SessionStore(redis_fake, ttl_s=600, lock_ttl_ms=60_000)
    assert "token" in inspect.signature(store.save).parameters
    s = Session(user_id="k1")
    s.start_turn("q1")
    await store.save(s)                                         # a new session: no lock yet
    before = await redis_fake.get(store.session_key(s.session_id))
    mine = await store.lock(s.session_id)
    assert mine
    await redis_fake.set(store.lock_key(s.session_id), "someone-else", px=60_000)   # mine expired, re-taken
    s.start_turn("q2")
    try:
        result = await store.save(s, token=mine)
    except TypeError:
        raise
    except Exception:                                           # noqa: BLE001 - refusing by raising is fine
        result = False
    assert result is False, f"save with a stale token must be refused, got {result!r}"
    assert await redis_fake.get(store.session_key(s.session_id)) == before
    await redis_fake.set(store.lock_key(s.session_id), mine, px=60_000)
    await store.save(s, token=mine)                             # the holder's own token: written
    assert await redis_fake.get(store.session_key(s.session_id)) != before


async def test_f13_turn_after_lost_lock_does_not_overwrite(client, app, redis_fake, auth):
    from api.sessions import SessionStore
    r1 = await client.post("/v1/ask", json={"question": Q, "no_cache": True}, headers=auth)
    sid = r1.json()["session_id"]
    store = SessionStore(redis_fake, ttl_s=600, lock_ttl_ms=60_000)
    before = await redis_fake.get(store.session_key(sid))
    service = app.state.service
    turn = await service.prepare("А далі?", key_id(), uuid.uuid4().hex, store=store, session_id=sid)
    await redis_fake.set(store.lock_key(sid), "intruder", px=60_000)   # our lock expired and was re-taken
    try:
        await service.run(turn, EndlessLLM())
    except Exception:                                           # noqa: BLE001 - refusing by raising is fine
        pass
    assert await redis_fake.get(store.session_key(sid)) == before, "a stale lock holder overwrote the session"
    assert await redis_fake.get(store.lock_key(sid)) == "intruder"


# ================================================================ F14: malformed cache value = miss

@pytest.mark.parametrize("raw", ["not json {", json.dumps({"unexpected": 1}), json.dumps([1, 2])])
async def test_f14_cache_get_malformed_is_miss_and_deleted(redis_fake, raw):
    from api.cache import ResponseCache, cache_key
    parts = {"q": "x"}
    cache = ResponseCache(redis_fake, 60, 120)
    await redis_fake.set(cache_key(parts), raw)
    assert await cache.get(parts) is None
    assert not await redis_fake.exists(cache_key(parts))


async def test_f14_ask_with_garbage_cache_value_200(client, app, llm, redis_fake, auth):
    from api.cache import cache_key, cache_parts
    key = cache_key(cache_parts(app.state.runtime, Q))
    await redis_fake.set(key, "{garbage")
    r = await client.post("/v1/ask", json={"question": Q}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.headers.get("X-Cache") == "miss"
    assert len(llm.calls) == 1
    value = json.loads(await redis_fake.get(key))               # rewritten by the turn
    assert set(value) == {"response", "session_snapshot"}


# ================================================================ F15: worker waits through wait_ready

async def test_f15_worker_startup_uses_wait_ready(settings, monkeypatch):
    import api.runtime
    import api.worker
    assert "_task" not in inspect.getsource(api.worker)
    real, calls = api.runtime.AgentRuntime.wait_ready, []

    async def spy(self, *a, **k):
        calls.append(1)
        return await real(self, *a, **k)
    monkeypatch.setattr(api.runtime.AgentRuntime, "wait_ready", spy)
    ctx = {"settings": settings}
    await api.worker.startup(ctx)
    await api.worker.shutdown(ctx)
    assert calls == [1]
