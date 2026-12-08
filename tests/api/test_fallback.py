"""HW4 B8 (plan §1.2, §2.2 row 4, §2.7, D6; п.28): the model fallback chain through the API.

    primary run (agent.run, its own retries) -> on a transient error the backup run (agent.fallback_run: the same
    gpt-4o-mini through another OpenRouter upstream, runs.<backup>.provider_routing) -> both down: the stale copy
    of the same cache key (200, degraded) or 503 model_unavailable + Retry-After (api.retry_after_s). Never a 500.

| situation                     | /v1/ask                                                | SSE                  | job   |
| primary down, backup answers  | 200, "fallback": "backup", X-Fallback: backup, not cached | done.fallback      | done  |
| both down, stale copy         | 200, "degraded": true, X-Degraded: stale-cache, X-Cache: stale | done.degraded | done  |
| both down, no stale copy      | 503 {error: model_unavailable, message} + Retry-After  | event error, retry_after | failed model_unavailable |

These tests run the REAL wiring: api.deps.get_llm (not overridden) builds agent.llm.FallbackLLM over the lifespan's
AsyncOpenAI, which is a real openai.AsyncOpenAI over httpx.MockTransport (`Upstream`): a request with a `provider`
field (the backup's routing) is the backup's, without it the primary's. Failures come from LLM_FAULTS
(Settings.llm_faults, = the env variable) or from the upstream's own HTTP status. Retries without waiting
(backoff_base_s 0). No network.
"""
import copy
import json

import fakeredis
import httpx
import openai
import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from api.jobs import ARQ_SERIALIZERS, arq_job  # noqa: F401  (JSON job records, 3b)

pytestmark = pytest.mark.anyio

Q = "Що пишуть про NVDA?"
MSG = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"


class Upstream:
    """The OpenRouter stand-in. mode per role: "ok" | an HTTP status | "stream_break" (one chunk, then a read
    timeout) | "hang" (the response never comes: asyncio sleep far past every timeout). Counts the requests per
    role. Async handler: httpx.MockTransport awaits it on an AsyncClient."""

    def __init__(self):
        self.mode = {"primary": "ok", "backup": "ok"}
        self.seen = {"primary": 0, "backup": 0}
        self.bodies: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        who = "backup" if "provider" in body else "primary"
        self.seen[who] += 1
        mode, text = self.mode[who], f"Відповідь моделі {who}."
        if mode == "hang":
            import asyncio
            await asyncio.sleep(120)
        if isinstance(mode, int):
            return httpx.Response(mode, json={"error": {"message": f"{who} down", "code": mode}})
        if body.get("stream"):
            chunks = [text[:10], text[10:]] if mode != "stream_break" else [text[:10]]
            data = "".join(f"data: {json.dumps(chunk(c))}\n\n" for c in chunks)
            if mode == "stream_break":
                return httpx.Response(200, stream=BrokenStream(data), headers={"content-type": "text/event-stream"})
            data += f"data: {json.dumps(usage_chunk())}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={
            "id": "gen-1", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}})


def chunk(text):
    return {"id": "gen-1", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


def usage_chunk():
    return {"id": "gen-1", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}}


class BrokenStream(httpx.AsyncByteStream):
    def __init__(self, text):
        self.text = text

    async def __aiter__(self):
        yield self.text.encode()
        raise httpx.ReadTimeout("read timed out mid-stream")


@pytest.fixture
def upstream(openai_fake, monkeypatch):
    """agent.llm.AsyncOpenAI -> a real AsyncOpenAI over the MockTransport of one Upstream."""
    import agent.llm
    up = Upstream()

    def factory(*args, **kwargs):
        return openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                                  http_client=httpx.AsyncClient(transport=httpx.MockTransport(up)))
    monkeypatch.setattr(agent.llm, "AsyncOpenAI", factory)
    return up


@pytest.fixture
def base_cfg():
    from rag.rewrite import load_config
    cfg = copy.deepcopy(load_config())
    cfg["backoff_base_s"], cfg["max_retries"] = 0, 1          # retries without waiting
    cfg["agent"]["fallback"] = {**cfg["agent"]["fallback"], "primary_backoff_s": 0, "primary_max_retries": 1,
                                "primary_timeout_s": 0.5}
    return cfg


def make_settings(cfg, tmp_path, faults=None, **kw):
    from api.settings import Settings
    return Settings.load(cfg, start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                         memory_db=str(tmp_path / "m.sqlite"), llm_faults=faults, **kw)


def fallback_app(settings, rds):
    return make_app(settings, redis=rds)                       # get_llm NOT overridden: the real FallbackLLM


async def ask(client, question=Q, **extra):
    return await client.post("/v1/ask", json={"question": question, **extra}, headers={"X-API-Key": API_KEY})


async def keys(rds, pattern):
    return [k async for k in rds.scan_iter(pattern)]


# ---------------------------------------------------------------- primary down: the backup answers

async def assert_backup_answered(r, up, rds):
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["fallback"] == "backup" and body["degraded"] is False
    assert r.headers["X-Fallback"] == "backup"
    assert "X-Degraded" not in r.headers
    assert body["answer"] == "Відповідь моделі backup."
    assert up.seen["backup"] >= 1
    assert all(b["provider"]["allow_fallbacks"] is False for b in up.bodies if "provider" in b)
    assert r.headers["X-Cache"] != "hit"
    assert await keys(rds, "ae:cache:*") == [] and await keys(rds, "ae:stale:*") == []     # §2.2 row 4


@pytest.mark.parametrize("source", ["faults", "upstream"])
async def test_primary_503_uses_backup(upstream, base_cfg, tmp_path, redis_fake, source):
    if source == "upstream":
        upstream.mode["primary"] = 503
    s = make_settings(base_cfg, tmp_path, faults="503:primary" if source == "faults" else None)
    async with running(fallback_app(s, redis_fake)) as client:
        r = await ask(client)
        await assert_backup_answered(r, upstream, redis_fake)
        r2 = await ask(client)                                  # not cached: the backup answers again
        await assert_backup_answered(r2, upstream, redis_fake)
    assert upstream.seen["primary"] == (0 if source == "faults" else 4)     # 2 attempts (1 retry) per request
    assert upstream.seen["backup"] == 2


async def test_primary_timeout_uses_backup(upstream, base_cfg, tmp_path, redis_fake):
    s = make_settings(base_cfg, tmp_path, faults="timeout:primary")
    async with running(fallback_app(s, redis_fake)) as client:
        await assert_backup_answered(await ask(client), upstream, redis_fake)


async def test_primary_429_uses_backup(upstream, base_cfg, tmp_path, redis_fake):
    s = make_settings(base_cfg, tmp_path, faults="429:primary")
    async with running(fallback_app(s, redis_fake)) as client:
        await assert_backup_answered(await ask(client), upstream, redis_fake)


async def test_hanging_primary_uses_backup_within_deadline(upstream, base_cfg, tmp_path, redis_fake):
    """A primary that never answers (no error, no SDK timeout here) is cut by agent.fallback.primary_timeout_s:
    the backup answers well inside the request deadline (agent.limits.max_seconds)."""
    import time
    upstream.mode["primary"] = "hang"
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        t0 = time.perf_counter()
        r = await ask(client)
        took = time.perf_counter() - t0
    await assert_backup_answered(r, upstream, redis_fake)
    assert upstream.seen["primary"] == 2                        # 1 attempt + 1 retry, each cut at 0.5 s
    assert took < 5 < base_cfg["agent"]["limits"]["max_seconds"], took


async def test_fallback_recorded_per_model_call_in_trace(upstream, base_cfg, tmp_path, redis_fake, monkeypatch):
    """B5 reads the run / fallback of every model call from the trace steps."""
    import api.service
    traces = []
    real = api.service.arun_turn

    async def spy(*a, **kw):
        t = await real(*a, **kw)
        traces.append(t)
        return t
    monkeypatch.setattr(api.service, "arun_turn", spy)
    s = make_settings(base_cfg, tmp_path, faults="503:primary")
    async with running(fallback_app(s, redis_fake)) as client:
        assert (await ask(client)).status_code == 200
    t = traces[0]
    assert t["fallback"] == "backup"
    step = t["steps"][0]
    assert step["run"] == base_cfg["agent"]["fallback_run"] and step["fallback"] is True
    assert step["fallback_error"] == "InternalServerError"


# ---------------------------------------------------------------- both down

async def test_both_down_stale_cache_200_degraded(upstream, base_cfg, tmp_path, redis_fake):
    s_ok = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s_ok, redis_fake)) as client:
        r1 = await ask(client)
    assert r1.status_code == 200 and r1.headers["X-Cache"] == "miss", r1.text
    assert await keys(redis_fake, "ae:stale:*")
    seen = dict(upstream.seen)
    s_down = make_settings(base_cfg, tmp_path, faults="503")    # both runs down; the fresh copy is not read
    async with running(fallback_app(s_down, redis_fake)) as client:
        r2 = await ask(client)
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["degraded"] is True and body["fallback"] is None
    assert r2.headers["X-Degraded"] == "stale-cache"
    assert r2.headers["X-Cache"] == "stale"
    assert body["answer"] == r1.json()["answer"]
    assert body["trace_id"] == r2.headers["X-Trace-Id"] != r1.json()["trace_id"]
    assert body["session_id"] != r1.json()["session_id"]
    assert await redis_fake.exists(f"ae:sess:{body['session_id']}")      # follow-ups work on the stale answer
    assert upstream.seen == seen                                          # no request reached the upstream


async def test_both_down_upstream_stale_after_fresh_expired(upstream, base_cfg, tmp_path, redis_fake):
    """No faults: the upstream itself fails for both runs; the fresh copy has expired, the stale one answers."""
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        assert (await ask(client)).status_code == 200
        for k in await keys(redis_fake, "ae:cache:*"):
            await redis_fake.delete(k)
        upstream.mode.update(primary=503, backup=502)
        r = await ask(client)
    assert r.status_code == 200, r.text
    assert r.json()["degraded"] is True and r.headers["X-Degraded"] == "stale-cache"


async def test_both_down_503_retry_after(upstream, base_cfg, tmp_path, redis_fake):
    s = make_settings(base_cfg, tmp_path, faults="503")
    async with running(fallback_app(s, redis_fake)) as client:
        r = await ask(client)
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["error"] == "model_unavailable" and body["message"] == MSG
    assert set(body) <= {"error", "message", "trace_id"}
    assert r.headers["Retry-After"] == str(s.retry_after_s) == "30"
    assert await keys(redis_fake, "ae:cache:*") == [] and await keys(redis_fake, "ae:stale:*") == []


async def test_no_stale_for_a_session_turn_or_no_cache(upstream, base_cfg, tmp_path, redis_fake):
    """The stale copy answers only the request it could have answered from the cache: not a turn >= 2, not
    no_cache (bench, alert demo): those get 503."""
    s_ok = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s_ok, redis_fake)) as client:
        sid = (await ask(client)).json()["session_id"]
    s_down = make_settings(base_cfg, tmp_path, faults="503")
    async with running(fallback_app(s_down, redis_fake)) as client:
        assert (await ask(client, no_cache=True)).status_code == 503
        assert (await ask(client, session_id=sid)).status_code == 503


async def test_no_model_client_503_before_cache(upstream, base_cfg, tmp_path, redis_fake, monkeypatch):
    """No provider key at all: 503 model_unavailable from get_llm, before the readiness check and the cache (a
    cached answer is not served by a process that has no model)."""
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        assert (await ask(client)).status_code == 200
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    async with running(fallback_app(s, redis_fake)) as client:
        r = await ask(client)
        rs = await client.post("/v1/ask/stream", json={"question": Q}, headers={"X-API-Key": API_KEY})
    for resp in (r, rs):
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"] == "model_unavailable"
        assert resp.headers["Retry-After"] == "30"
        assert "X-Cache" not in resp.headers


# ---------------------------------------------------------------- SSE: before / after the first token

def parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        name, data = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if name:
            events.append((name, data))
    return events


async def stream(client, **extra):
    return await client.post("/v1/ask/stream", json={"question": Q, **extra}, headers={"X-API-Key": API_KEY})


async def test_stream_primary_down_before_first_token_uses_backup(upstream, base_cfg, tmp_path, redis_fake):
    s = make_settings(base_cfg, tmp_path, faults="503:primary")
    async with running(fallback_app(s, redis_fake)) as client:
        r = await stream(client)
    assert r.status_code == 200, r.text
    events = parse_sse(r.text)
    assert events[0][0] == "meta" and events[-1][0] == "done", events
    done = events[-1][1]
    assert done["fallback"] == "backup" and done["answer"] == "Відповідь моделі backup."
    assert "".join(d["text"] for n, d in events if n == "token") == done["answer"]
    assert upstream.seen == {"primary": 0, "backup": 1}


async def test_stream_failure_after_first_token_error_event(upstream, base_cfg, tmp_path, redis_fake):
    """§2.7 item 4: the primary's stream broke after its first piece -> no switch, event error + retry_after."""
    upstream.mode["primary"] = "stream_break"
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        r = await stream(client, no_cache=True)
    assert r.status_code == 200, r.text
    events = parse_sse(r.text)
    assert events[-1][0] == "error", events
    err = events[-1][1]
    assert err == {"error": "model_unavailable", "message": MSG, "retry_after": 30}
    assert upstream.seen == {"primary": 1, "backup": 0}
    assert not any(n == "done" for n, _ in events)


# ---------------------------------------------------------------- never a 500

@pytest.fixture
def arq_server(monkeypatch):
    import arq.worker

    async def quiet(*args, **kwargs):
        return None
    monkeypatch.setattr(arq.worker, "log_redis_info", quiet)      # fakeredis has no INFO
    return fakeredis.FakeServer()


async def run_job(settings, server, rds):
    """POST /v1/jobs, a burst arq worker with api.worker's own startup (its real FallbackLLM), GET the status."""
    from arq.connections import ArqRedis
    from arq.worker import Worker

    import api.worker
    from api.deps import get_arq
    from api.worker import WorkerSettings as W
    pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool,
                    **ARQ_SERIALIZERS)
    app = fallback_app(settings, rds)
    app.dependency_overrides[get_arq] = lambda: pool
    async with running(app) as client:
        r = await client.post("/v1/jobs", json={"question": Q}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]
        ctx = {"settings": settings}
        await api.worker.startup(ctx)
        ctx["app_redis"] = rds
        worker = Worker(functions=W.functions, redis_pool=pool, **ARQ_SERIALIZERS,
                    burst=True, handle_signals=False, poll_delay=0.01,
                        max_jobs=W.max_jobs, job_timeout=W.job_timeout, max_tries=W.max_tries,
                        keep_result=W.keep_result, ctx=ctx)
        try:
            await worker.main()
        finally:
            await worker.close()
            await api.worker.shutdown(ctx)
        return await client.get(f"/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY})


@pytest.mark.parametrize("kind", ["503", "429", "timeout", "conn"])
async def test_never_500_on_provider_failure(upstream, base_cfg, tmp_path, arq_server, kind):
    rds = fakeredis.aioredis.FakeRedis(server=arq_server, decode_responses=True)
    s = make_settings(base_cfg, tmp_path, faults=kind)
    async with running(fallback_app(s, rds)) as client:
        r = await ask(client)
        assert r.status_code == 503, r.text
        assert r.json()["error"] == "model_unavailable" and r.headers["Retry-After"] == "30"
        rs = await stream(client)
        assert rs.status_code == 200, rs.text
        events = parse_sse(rs.text)
        assert events[-1] == ("error", {"error": "model_unavailable", "message": MSG, "retry_after": 30}), events
    rj = await run_job(s, arq_server, rds)
    assert rj.status_code == 200, rj.text
    st = rj.json()
    assert st["status"] == "failed" and st["error"] == "model_unavailable", st
    assert upstream.seen == {"primary": 0, "backup": 0}


async def test_job_backup_answer_done(upstream, base_cfg, tmp_path, arq_server):
    rds = fakeredis.aioredis.FakeRedis(server=arq_server, decode_responses=True)
    s = make_settings(base_cfg, tmp_path, faults="conn:primary")
    st = (await run_job(s, arq_server, rds)).json()
    assert st["status"] == "done", st
    assert st["result"]["fallback"] == "backup"
