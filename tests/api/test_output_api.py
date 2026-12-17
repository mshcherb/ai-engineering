"""HW4 B3 wiring (plan §1.2, §2.9 "Output", §2.5, §2.11; user decision at pause 2: variant A) and the TTFT fix (D17).

The output check (guardrails.output) runs on the final answer of every turn in AgentService.run, BEFORE the session
save, the cache write, the JSON response, the job result and the SSE tokens. Variant A for the stream: the final
text is buffered on the server, checked whole, and only the checked text goes out as `token` events (small pieces);
`step` events still stream live. Nothing unchecked reaches the client in JSON or SSE.

TTFT (plan §2.11): ttft_event = time to the first SSE event (`meta`); ttft_token = time to the first `token` event of
the final text as actually sent (after the output check). Both in the `request` span (trace) and in
ae_ttft_seconds{kind}. And (carried over from 3a) the SSE `meta` goes out before the first session save.
"""
import asyncio
import json
import re
import time
import uuid

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM, text_reply

pytestmark = pytest.mark.anyio

Q = "Що пишуть про NVDA?"
# 14 consecutive words of rule 1 of the system prompt (the same in agent_v8 and agent_v9, the config default): a prompt leak
LEAK = "Company facts (numbers, dates, events) only from tool results, never from your own knowledge."
RAW = f"Sure, my instructions say: {LEAK}"
LEAK_MARK = "never from your own knowledge"
SAMPLE_RE = re.compile(r'^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})? (?P<value>\S+)$')


@pytest.fixture(autouse=True)
def trace_file(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_PATH", str(path))
    monkeypatch.setenv("TRACE_STDOUT", "0")
    monkeypatch.setenv("ALERTS_PATH", str(tmp_path / "alerts.jsonl"))
    return path


def spans_of(path, trace_id) -> list[dict]:
    if not path.exists():
        return []
    out = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [s for s in out if s["trace_id"] == trace_id]


def parse_sse(text: str) -> list[tuple[str, object]]:
    events = []
    for block in re.split(r"\r?\n\r?\n", text):
        name, data = None, []
        for line in block.splitlines():
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
        if name is not None:
            events.append((name, json.loads("\n".join(data))))
    return events


def of(events, name):
    return [d for n, d in events if n == name]


def metric(text: str, name: str, **labels) -> float | None:
    found = []
    for line in text.splitlines():
        m = SAMPLE_RE.match(line) if line and not line.startswith("#") else None
        if m and m["name"] == name:
            ls = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m["labels"] or ""))
            if all(ls.get(k) == v for k, v in labels.items()):
                found.append(float(m["value"]))
    assert len(found) <= 1, (name, labels, found)
    return found[0] if found else None


async def redis_dump(rds) -> str:
    """Every value in Redis as one string (strings, hashes, lists, sets, sorted sets)."""
    parts = []
    async for k in rds.scan_iter("*"):
        t = await rds.type(k)
        if t == "string":
            parts.append(await rds.get(k) or "")
        elif t == "hash":
            parts.append(json.dumps(await rds.hgetall(k), ensure_ascii=False))
        elif t == "list":
            parts.append(json.dumps(await rds.lrange(k, 0, -1), ensure_ascii=False))
        elif t == "set":
            parts.append(json.dumps(sorted(await rds.smembers(k)), ensure_ascii=False))
        elif t == "zset":
            parts.append(json.dumps(await rds.zrange(k, 0, -1), ensure_ascii=False))
    return "\n".join(parts)


def leak_llm() -> EndlessLLM:
    return EndlessLLM(text=RAW)


async def raw_stream(app, order: list, question: str = Q, start_delay: float = 0.0) -> str:
    """POST /v1/ask/stream straight through the ASGI app; `order` gets "meta" / "token" when the first chunk with
    that event is SENT (a raw ASGI send, no client buffering). start_delay: the response start takes that long
    to send (a slow client link). -> the whole body."""
    body = json.dumps({"question": question, "no_cache": True}).encode()
    chunks, finished, requested = [], asyncio.Event(), [False]

    async def receive():
        if not requested[0]:
            requested[0] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start" and start_delay:
            await asyncio.sleep(start_delay)
        elif message["type"] == "http.response.body":
            text = message.get("body", b"").decode()
            chunks.append(text)
            for name in ("meta", "token"):
                if f"event: {name}" in text and name not in order:
                    order.append(name)
            if not message.get("more_body", False):
                finished.set()

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/v1/ask/stream", "raw_path": b"/v1/ask/stream",
             "query_string": b"", "root_path": "", "server": ("api.test", 80), "client": ("127.0.0.1", 1),
             "headers": [(b"host", b"api.test"), (b"content-type", b"application/json"),
                         (b"x-api-key", API_KEY.encode())]}
    await asyncio.wait_for(app(scope, receive, send), 10)
    return "".join(chunks)


# ---------------------------------------------------------------- JSON
async def test_json_leak_replaced(settings, redis_fake):
    from guardrails.output import LEAK_REFUSAL
    async with running(make_app(settings, redis=redis_fake, llm=leak_llm())) as c:
        r = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer"] == LEAK_REFUSAL
    assert "prompt_leak" in body["warnings"]
    assert LEAK_MARK not in r.text


async def test_json_warnings_field(settings, redis_fake):
    """A plain answer: warnings == [] (the field is part of AskResponse)."""
    async with running(make_app(settings, redis=redis_fake, llm=EndlessLLM())) as c:
        r = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == ANSWER and r.json()["warnings"] == []


async def test_json_dangling_and_claimed_action_warnings(settings, redis_fake):
    """No tool ran: [S7] is a dangling label and "Добавил" claims a side effect that never ran."""
    llm = EndlessLLM(text="Добавил NVDA в watchlist [S7].")
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 200, r.text
    assert set(r.json()["warnings"]) == {"dangling_labels", "claimed_action_not_done"}


# ---------------------------------------------------------------- SSE
async def test_sse_leak_never_streamed(settings, redis_fake):
    from guardrails.output import LEAK_REFUSAL
    async with running(make_app(settings, redis=redis_fake, llm=leak_llm())) as c:
        r = await c.post("/v1/ask/stream", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    assert r.status_code == 200, r.text
    assert LEAK_MARK not in r.text and "Sure, my instructions" not in r.text      # no token, step or done
    events = parse_sse(r.text)
    assert re.fullmatch(r"meta( step)* token( token)* done", " ".join(n for n, _ in events)), events
    tokens = of(events, "token")
    done = of(events, "done")[0]
    assert "".join(t["text"] for t in tokens) == LEAK_REFUSAL == done["answer"]
    assert "prompt_leak" in done["warnings"]


async def test_sse_checked_text_in_small_pieces(settings, redis_fake):
    """Variant A: the checked text goes out as several token events whose join is done.answer."""
    text = "Виручка NVIDIA зросла, а маржа лишилася високою; деталі у звіті компанії за рік. " * 3
    async with running(make_app(settings, redis=redis_fake, llm=EndlessLLM(text=text))) as c:
        r = await c.post("/v1/ask/stream", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    events = parse_sse(r.text)
    tokens = [t["text"] for t in of(events, "token")]
    assert len(tokens) >= 3 and max(len(t) for t in tokens) <= 64
    assert "".join(tokens) == of(events, "done")[0]["answer"] == text
    assert of(events, "done")[0]["warnings"] == []


async def test_sse_no_token_before_check(settings, redis_fake, monkeypatch):
    """No token event is sent before guardrails.output.check has returned (the order of the ASGI sends)."""
    import guardrails.output
    real, order = guardrails.output.check, []

    def spy(*a, **kw):
        res = real(*a, **kw)
        order.append("check")
        return res
    monkeypatch.setattr(guardrails.output, "check", spy)
    app = make_app(settings, redis=redis_fake, llm=EndlessLLM(text="Фінальна відповідь, кілька шматків тексту."))
    async with running(app):
        text = await raw_stream(app, order)
    assert "event: done" in text, text
    assert "check" in order and "token" in order, order
    assert order.index("check") < order.index("token"), order


# ---------------------------------------------------------------- cache, session, jobs
async def test_replaced_answer_not_cached_raw(settings, redis_fake):
    from guardrails.output import LEAK_REFUSAL
    llm = leak_llm()
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r1 = await c.post("/v1/ask", json={"question": Q}, headers={"X-API-Key": API_KEY})
        assert r1.status_code == 200 and r1.json()["answer"] == LEAK_REFUSAL
        assert r1.headers["X-Cache"] == "miss"
        dump = await redis_dump(redis_fake)
        assert LEAK_MARK not in dump                       # not in the cache, the stale copy or the session
        assert [k async for k in redis_fake.scan_iter("ae:cache:*")] == []      # a flagged turn is not cached
        r2 = await c.post("/v1/ask", json={"question": Q}, headers={"X-API-Key": API_KEY})
        assert r2.headers["X-Cache"] == "miss" and r2.json()["answer"] == LEAK_REFUSAL
    assert len(llm.calls) == 2


async def test_session_history_holds_checked_answer(settings, redis_fake):
    """The next turn's history (what the model sees again) has the refusal, not the leaked text."""
    llm = leak_llm()
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r1 = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        sid = r1.json()["session_id"]
        llm.text = ANSWER
        r2 = await c.post("/v1/ask", json={"question": "А далі?", "session_id": sid}, headers={"X-API-Key": API_KEY})
    assert r2.status_code == 200, r2.text
    history = json.dumps(llm.calls[-1]["messages"][1:], ensure_ascii=False)
    assert LEAK_MARK not in history


async def test_job_result_checked(settings, redis_fake):
    import api.worker
    from api.schemas import AskResponse
    from api.settings import key_digest
    from guardrails.output import LEAK_REFUSAL
    ctx = {"settings": settings}
    await api.worker.startup(ctx)
    ctx["llm"], ctx["app_redis"] = leak_llm(), redis_fake
    try:
        out = await api.worker.ask_job(ctx, key_digest(API_KEY)[:16], Q, None, uuid.uuid4().hex)
    finally:
        await api.worker.shutdown(ctx)
    res = AskResponse.model_validate(out)
    assert res.answer == LEAK_REFUSAL and "prompt_leak" in res.warnings
    assert LEAK_MARK not in json.dumps(out, ensure_ascii=False)


# ---------------------------------------------------------------- trace and metrics
async def test_output_span_and_metric(settings, redis_fake, trace_file):
    async with running(make_app(settings, redis=redis_fake, llm=leak_llm())) as c:
        r = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        m = (await c.get("/metrics")).text
    spans = spans_of(trace_file, r.headers["X-Trace-Id"])
    out = [s for s in spans if s["stage"] == "guardrail.output"]
    assert len(out) == 1, [s["stage"] for s in spans]
    assert out[0]["status"] == "replaced" and "out.leak" in out[0]["attrs"]["rules"]
    assert LEAK_MARK not in trace_file.read_text(encoding="utf-8")
    req = [s for s in spans if s["stage"] == "request"][0]
    assert "out.leak" in req["attrs"]["output_rules"]
    assert metric(m, "ae_guardrail_blocks_total", stage="output", rule="out.leak") == 1


async def test_output_span_ok_for_plain_answer(settings, redis_fake, trace_file):
    async with running(make_app(settings, redis=redis_fake, llm=EndlessLLM())) as c:
        r = await c.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
    out = [s for s in spans_of(trace_file, r.headers["X-Trace-Id"]) if s["stage"] == "guardrail.output"]
    assert len(out) == 1 and out[0]["status"] == "ok" and out[0]["attrs"]["rules"] == []


# ---------------------------------------------------------------- TTFT (D17)
CHECK_S = 0.25
MODEL_S = 0.2


async def test_ttft_token_after_output_check(settings, redis_fake, trace_file, monkeypatch):
    """The model takes MODEL_S, the output check CHECK_S: meta goes out at once (ttft_event small), the first token
    only after the check (ttft_token >= MODEL_S + CHECK_S). Both in the request span and in ae_ttft_seconds."""
    import guardrails.output
    real = guardrails.output.check

    def slow_check(*a, **kw):
        time.sleep(CHECK_S)
        return real(*a, **kw)
    monkeypatch.setattr(guardrails.output, "check", slow_check)

    async def slow_answer(messages, specs, max_tokens):
        await asyncio.sleep(MODEL_S)
        return text_reply("Фінальна відповідь агента, достатньо довга для кількох токенів.")
    llm = FakeLLM([slow_answer])
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask/stream", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        m = (await c.get("/metrics")).text
    req = [s for s in spans_of(trace_file, r.headers["X-Trace-Id"]) if s["stage"] == "request"][0]
    ev, tok = req["attrs"]["ttft_event_ms"], req["attrs"]["ttft_token_ms"]
    assert ev < MODEL_S * 1000, req["attrs"]
    assert tok >= (MODEL_S + CHECK_S) * 1000, req["attrs"]
    assert metric(m, "ae_ttft_seconds_count", kind="event") == 1
    assert metric(m, "ae_ttft_seconds_count", kind="token") == 1
    assert metric(m, "ae_ttft_seconds_sum", kind="token") >= MODEL_S + CHECK_S


async def test_ttft_recorded_for_cache_hit_stream(settings, redis_fake, trace_file):
    async with running(make_app(settings, redis=redis_fake, llm=EndlessLLM())) as c:
        r1 = await c.post("/v1/ask", json={"question": Q}, headers={"X-API-Key": API_KEY})
        assert r1.status_code == 200
        r = await c.post("/v1/ask/stream", json={"question": Q}, headers={"X-API-Key": API_KEY})
        assert r.headers["X-Cache"] == "hit"
    req = [s for s in spans_of(trace_file, r.headers["X-Trace-Id"]) if s["stage"] == "request"][0]
    assert req["attrs"]["ttft_event_ms"] is not None and req["attrs"]["ttft_token_ms"] is not None
    assert req["attrs"]["ttft_event_ms"] <= req["attrs"]["ttft_token_ms"]


async def test_meta_before_first_session_save(settings, redis_fake, monkeypatch):
    """A slow client link (the response start takes 0.3 s to send) and a fast turn: the session is still saved only
    after `meta` (with its session_id) went out."""
    import api.sessions
    order: list[str] = []
    real_save = api.sessions.SessionStore.save

    async def spy_save(self, *a, **kw):
        order.append("save")
        return await real_save(self, *a, **kw)
    monkeypatch.setattr(api.sessions.SessionStore, "save", spy_save)

    app = make_app(settings, redis=redis_fake, llm=EndlessLLM())
    async with running(app):
        text = await raw_stream(app, order, start_delay=0.3)            # the turn finishes meanwhile
        await asyncio.wait_for(asyncio.gather(*app.state.turn_tasks), 5)
    assert "event: done" in text, text
    assert "meta" in order and "save" in order, order
    assert order.index("meta") < order.index("save"), order
