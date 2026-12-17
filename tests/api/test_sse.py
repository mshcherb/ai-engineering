"""HW4 A10 (plan §1.2, §2.1, §2.7, §2.11; item 1, D17): POST /v1/ask/stream, the SSE variant of POST /v1/ask.

Same body as /v1/ask (AskRequest). Everything that can refuse the request runs BEFORE the stream starts and is
answered as plain ErrorBody JSON (content-type application/json): 401 key, 422 body (incl. max_question_chars),
[400 guardrails, 3b], 429 rate / budget, 503 not ready / Redis, and the cache lookup (X-Cache is a response header,
so it must be known before the first byte). Then 200 text/event-stream with events (`event: <name>` + one
`data: <json>` line, blank-line separated):

    meta            first; {trace_id (= X-Trace-Id header), session_id, ...}. ttft_event ends here (§2.11).
    step            0..n; one per model step / tool call, small JSON (tool name, status, ...), NEVER the raw tool
                    output (tool results may hold PII / injected text; the answer is checked, the raw result not).
    token           1..n; {"text": piece} of the FINAL answer text; their concatenation == done.answer.
                    ttft_token ends at the first one.
    pending_action  (3b) a side effect waiting for confirmation.
    done            last on success; the AskResponse fields (answer, session_id, trace_id, user_turn_id, stop,
                    partial, check_note, usage) + "warnings": list (empty when nothing to say).
    error           last on failure after the stream started; {error, message, retry_after}. The model down
                    (stop llm_error) -> error "model_unavailable", retry_after = settings.retry_after_s. In 3a
                    there is no fallback, so a failure before the first token is ALSO an error event (meta is
                    already sent before the agent, the status is already 200); in 3b a failure before the first
                    token switches to the backup run instead (§2.7 p.4), after it stays an error event.

Seams (to implement):
- api/routes/ask.py: @router.post("/v1/ask/stream") -> StreamingResponse(media_type="text/event-stream"); does the
  same pre-checks as /v1/ask (length, readiness) and the service's pre-stream part (limits, cache lookup) before
  returning the response, so 401/422/429/503 stay JSON and X-Cache is a header.
- api.service.AgentService streams through hooks: the turn is still called through the module global
  api.service.arun_turn, now with hooks={"on_event": cb, "on_delta": cb} (cb sync or async):
    on_event(name: str, data: dict)  -> `step` events (agent.loop.arun_agent emits one per model step / tool call)
    on_delta(piece: str)             -> `token` events; arun_agent passes it to llm.achat(..., on_delta=...)
  (how the route turns the callbacks into the byte stream, e.g. an asyncio.Queue or an async generator
  AgentService.stream(...), is free.)
- A cache hit streams the cached answer as token event(s) (one token is fine) and never calls the model.
"""
import json
import re

import httpx
import pytest
from openai import APIConnectionError

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM, call, text_reply, tool_reply

pytestmark = pytest.mark.anyio

Q = "Що пишуть про NVDA?"
SECRET = "ZQXRAWTOOLOUTPUT"         # the echo tool's output: must never appear in a step event
FINAL = "Фінальна відповідь агента, достатньо довга для кількох токенів."


def parse_sse(text: str) -> list[tuple[str, object]]:
    """Blank-line separated blocks of `event:` / `data:` lines -> [(event, json data)]; comments (`:`) skipped,
    several data lines joined with \\n (SSE spec); a block without `event:` is "message"."""
    events = []
    for block in re.split(r"\r?\n\r?\n", text):
        name, data = None, []
        for line in block.splitlines():
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
        if name is None and not data:
            continue
        raw = "\n".join(data)
        events.append((name or "message", json.loads(raw) if raw else None))
    return events


def names(events) -> str:
    return " ".join(n for n, _ in events)


def of(events, name: str) -> list:
    return [d for n, d in events if n == name]


async def stream(client, question=Q, key=API_KEY, **extra):
    headers = {"X-API-Key": key} if key is not None else {}
    return await client.post("/v1/ask/stream", json={"question": question, **extra}, headers=headers)


def is_sse(r) -> bool:
    return r.headers.get("content-type", "").startswith("text/event-stream")


def use_echo_tool(app, registry):
    """The runtime's tools -> only the cheap local `echo` (tests/conftest.py); FakeLLM ignores the specs."""
    rt = app.state.runtime
    rt.registry = lambda session: registry
    rt.specs = lambda reg: []


async def test_stream_event_order_and_trace_id(settings, redis_fake, registry, monkeypatch):
    import api.service
    hooks_seen = []
    real_turn = api.service.arun_turn

    async def spy(*args, **kw):
        hooks_seen.append(kw.get("hooks"))
        return await real_turn(*args, **kw)
    monkeypatch.setattr(api.service, "arun_turn", spy)

    llm = FakeLLM([tool_reply(call("echo", json.dumps({"word": SECRET}))), text_reply(FINAL)])
    app = make_app(settings, redis=redis_fake, llm=llm)
    async with running(app) as client:
        use_echo_tool(app, registry)
        r = await stream(client)
    assert r.status_code == 200, r.text
    assert is_sse(r), r.headers
    events = parse_sse(r.text)
    assert re.fullmatch(r"meta( step)* token( token)* done", names(events)), names(events)

    meta, done = of(events, "meta")[0], of(events, "done")[0]
    assert meta["trace_id"] == r.headers["X-Trace-Id"] == done["trace_id"]
    assert meta["session_id"] and meta["session_id"] == done["session_id"]

    steps = of(events, "step")
    assert steps, "a tool call and a model step must show up as step events"
    for s in steps:
        assert isinstance(s, dict)
        raw = json.dumps(s, ensure_ascii=False)
        assert SECRET not in raw                         # no raw tool output in a step event
        assert len(raw) < 2000                           # small JSON
    assert any("echo" in json.dumps(s) for s in steps)   # the tool call is named

    tokens = of(events, "token")
    assert len(tokens) >= 2                              # streamed in pieces (FakeLLM.delta_size = 8)
    assert "".join(t["text"] for t in tokens) == FINAL == done["answer"]

    from api.schemas import AskResponse
    resp = AskResponse.model_validate({k: done[k] for k in AskResponse.model_fields})
    assert set(done) <= set(AskResponse.model_fields) | {"warnings"}
    assert isinstance(done["warnings"], list)
    assert resp.stop is None and resp.usage.steps == 2
    assert len(llm.calls) == 2

    assert len(hooks_seen) == 1                          # the turn got the SSE hooks
    hooks = hooks_seen[0]
    assert isinstance(hooks, dict) and callable(hooks.get("on_event")) and callable(hooks.get("on_delta"))


async def test_stream_422(client, auth, llm, settings):
    from api.schemas import ErrorBody
    bad = [{"question": ""}, {"question": Q, "debug": True}, {"question": 123}, {},
           {"question": "x" * (settings.max_question_chars + 1)}]
    for body in bad:
        r = await client.post("/v1/ask/stream", json=body, headers=auth)
        assert r.status_code == 422, (body, r.text)
        assert r.headers["content-type"].startswith("application/json"), r.headers
        assert ErrorBody.model_validate(r.json()).error == "invalid_request"

    r = await client.post("/v1/ask/stream", json={"question": Q})          # no key
    assert r.status_code == 401, r.text
    assert r.headers["content-type"].startswith("application/json")
    assert ErrorBody.model_validate(r.json()).error == "unauthorized"
    assert llm.calls == []


async def test_stream_cache_hit(client, auth, llm):
    r1 = await client.post("/v1/ask", json={"question": Q}, headers=auth)
    assert r1.status_code == 200, r1.text
    assert r1.headers["X-Cache"] == "miss"
    assert len(llm.calls) == 1

    r2 = await stream(client)
    assert r2.status_code == 200, r2.text
    assert is_sse(r2)
    assert r2.headers["X-Cache"] == "hit"
    events = parse_sse(r2.text)
    assert re.fullmatch(r"meta token( token)* done", names(events)), names(events)
    meta, done = of(events, "meta")[0], of(events, "done")[0]
    assert "".join(t["text"] for t in of(events, "token")) == ANSWER == done["answer"]
    assert meta["trace_id"] == r2.headers["X-Trace-Id"] == done["trace_id"]
    assert meta["session_id"] == done["session_id"] != r1.json()["session_id"]    # a new session of the hit
    assert len(llm.calls) == 1                           # the model is not called again


class DownLLM(FakeLLM):
    """Every call fails as after the client's retries (a RETRYABLE error) -> stop llm_error."""

    def __init__(self):
        super().__init__([])

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": messages})
        raise APIConnectionError(request=httpx.Request("POST", "http://model.test/v1/chat/completions"))


async def test_stream_error_event_on_model_down(settings, redis_fake):
    """3a: no fallback yet, so the model down is an error event even before the first token: meta went out
    before the agent and the status (200) with it. In 3b a failure before the first token goes to the backup
    run first; only when that fails too (or after the first token) is it this error event."""
    llm = DownLLM()
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        r = await stream(client)
    assert r.status_code == 200, r.text                  # headers were sent with meta
    assert is_sse(r)
    events = parse_sse(r.text)
    assert re.fullmatch(r"meta( step)* error", names(events)), names(events)   # error is last, no done / token
    err = events[-1][1]
    assert err["error"] == "model_unavailable"
    assert err["retry_after"] == settings.retry_after_s
    assert of(events, "meta")[0]["trace_id"] == r.headers["X-Trace-Id"]
    assert llm.calls


async def test_stream_rate_limit_429_before_stream(tmp_path, openai_fake, redis_fake, llm, monkeypatch):
    import api.limits
    from api.schemas import ErrorBody
    monkeypatch.setattr(api.limits, "now", lambda: 1796682615.0)        # both requests in the same minute
    from api.settings import Settings
    s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                      memory_db=str(tmp_path / "m.sqlite"), rate_limit={"per_minute": 1})
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        r1 = await stream(client, no_cache=True)
        assert r1.status_code == 200, r1.text
        r2 = await stream(client, no_cache=True)
    assert r2.status_code == 429, r2.text
    assert r2.headers["content-type"].startswith("application/json"), r2.headers
    assert ErrorBody.model_validate(r2.json()).error == "rate_limited"
    assert int(r2.headers["Retry-After"]) > 0
    assert len(llm.calls) == 1                           # the second request never reached the model


async def test_stream_disconnect_still_charges_budget(settings, redis_fake):
    """The client reads meta and goes away mid-turn: the turn is not cancelled but finishes detached, so the
    tokens it spent are charged to the key's budget, the session is saved and its lock is released."""
    import asyncio
    llm = EndlessLLM(delay=0.3)
    app = make_app(settings, redis=redis_fake, llm=llm)
    async with running(app) as client:
        r1 = await client.post("/v1/ask", json={"question": Q, "no_cache": True}, headers={"X-API-Key": API_KEY})
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session_id"]

        async def budget_tokens() -> int:
            keys = [k async for k in redis_fake.scan_iter("ae:budget:*")]
            assert len(keys) == 1, keys
            return int(await redis_fake.hget(keys[0], "tokens"))
        before = await budget_tokens()

        body = json.dumps({"question": "А що далі?", "session_id": sid}).encode()
        chunks, got_meta, requested = [], asyncio.Event(), [False]

        async def receive():
            if not requested[0]:
                requested[0] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await got_meta.wait()                        # the client closes right after the meta event
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b"").decode())
                if "event: meta" in "".join(chunks):
                    got_meta.set()

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                 "method": "POST", "scheme": "http", "path": "/v1/ask/stream", "raw_path": b"/v1/ask/stream",
                 "query_string": b"", "root_path": "", "server": ("api.test", 80), "client": ("127.0.0.1", 1),
                 "headers": [(b"host", b"api.test"), (b"content-type", b"application/json"),
                             (b"x-api-key", API_KEY.encode())]}
        await asyncio.wait_for(app(scope, receive, send), 5)
        text = "".join(chunks)
        assert "event: meta" in text and "event: done" not in text, text      # gone before the answer

        tasks = app.state.turn_tasks
        assert tasks, "the turn must still be running, detached"
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert await budget_tokens() > before            # charged although nobody read the answer
        assert not await redis_fake.exists(f"ae:sess:{sid}:lock")
        r2 = await client.post("/v1/ask", json={"question": "Ще раз?", "session_id": sid},
                               headers={"X-API-Key": API_KEY})
        assert r2.status_code == 200, r2.text            # not locked, the detached turn was saved
        assert r2.json()["user_turn_id"] == 3
    assert len(llm.calls) == 3
