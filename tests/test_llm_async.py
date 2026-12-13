"""Async LLM wrapper (HW4 A2): agent.llm.LLM.achat over AsyncOpenAI, real usage, streaming. No network:
the AsyncOpenAI client is built in the test over httpx.MockTransport and handed to LLM(run, cfg, client=...)."""
import asyncio
import json
import time

import httpx
import openai
import pytest

from agent import llm as llm_mod
from agent.llm import LLM, OutOfTime
from conftest import llm_cfg

pytestmark = pytest.mark.anyio

MSGS = [{"role": "user", "content": "q"}]
SPECS = [{"type": "function", "function": {"name": "search_docs", "parameters": {"type": "object"}}}]


class Server:
    """httpx.MockTransport handler: answers the scripted (status, body) items in order, records requests."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0)
        if isinstance(body, str):                    # SSE stream
            return httpx.Response(status, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(status, json=body)

    def body(self, i=0) -> dict:
        return json.loads(self.requests[i].content)


def make_llm(server, provider="openrouter", **cfg_kw):
    client = openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    return LLM("r", llm_cfg(provider, **cfg_kw), client=client)


def completion(text="ok", tool_calls=None, usage=None):
    msg = {"role": "assistant", "content": text}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"id": "gen-1", "object": "chat.completion", "created": 0, "model": "fake/model",
            "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}


ERR_503 = (503, {"error": {"message": "upstream unavailable", "code": 503}})


@pytest.fixture
def sleeps(monkeypatch):
    """asyncio.sleep records its delay and yields without waiting; time.sleep must never be called."""
    real, delays = asyncio.sleep, []

    async def fake_sleep(delay, *a, **kw):
        delays.append(delay)
        return await real(0)

    def no_time_sleep(*a, **kw):
        raise AssertionError("time.sleep called inside the async LLM path")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(time, "sleep", no_time_sleep)
    return delays


async def test_usage_cost_and_cached_tokens_parsed():
    usage = {"prompt_tokens": 6200, "completion_tokens": 150, "total_tokens": 6350,
             "prompt_tokens_details": {"cached_tokens": 5120}, "cost": 0.000321}
    call = {"id": "c1", "type": "function", "function": {"name": "search_docs", "arguments": '{"query": "x"}'}}
    server = Server((200, completion(None, [call], usage)))
    llm = make_llm(server)
    r = await llm.achat(MSGS, SPECS)
    assert (r.tokens_in, r.tokens_out, r.cached_tokens) == (6200, 150, 5120)
    assert r.usd_real == pytest.approx(0.000321)
    assert r.usd == pytest.approx(llm.usd(6200, 150))         # the config price stays next to the real one
    assert r.run == "r" and not r.fallback                   # the primary run answered
    assert [(c.id, c.name, c.arguments) for c in r.tool_calls] == [("c1", "search_docs", '{"query": "x"}')]
    body = server.body()
    assert body["model"] == "fake/model" and body["tools"] == SPECS and body["max_tokens"] == 100


async def test_usage_without_details_or_cost_gives_zero_and_none():
    llm = make_llm(Server((200, completion("hi"))))
    r = await llm.achat(MSGS)
    assert (r.content, r.tokens_in, r.tokens_out, r.cached_tokens, r.usd_real) == ("hi", 10, 2, 0, None)


async def test_retry_503_uses_asyncio_sleep(sleeps):
    server = Server(ERR_503, (200, completion("after retry")))
    llm = make_llm(server, backoff=0.5)
    r = await llm.achat(MSGS)
    assert r.content == "after retry" and len(server.requests) == 2
    assert [d for d in sleeps if d > 0] == [0.5]                 # backoff_base_s * 2**0, awaited


async def test_retry_gives_up_after_max_retries(sleeps):
    server = Server(ERR_503, ERR_503, ERR_503)
    llm = make_llm(server, backoff=0.5, retries=2)
    with pytest.raises(openai.InternalServerError):
        await llm.achat(MSGS)
    assert len(server.requests) == 3 and [d for d in sleeps if d > 0] == [0.5, 1.0]


async def test_deadline_out_of_time(sleeps):
    # deadline already passed: no request at all
    server = Server((200, completion()))
    llm = make_llm(server)
    with pytest.raises(OutOfTime, match="no time left"):
        await llm.achat(MSGS, deadline=time.perf_counter() - 1)
    assert server.requests == []

    # the backoff would sleep past the deadline: OutOfTime after one attempt, no sleep
    server = Server(ERR_503, (200, completion()))
    llm = make_llm(server, backoff=5.0)
    with pytest.raises(OutOfTime, match="no time left"):
        await llm.achat(MSGS, deadline=time.perf_counter() + 1.0)
    assert len(server.requests) == 1 and [d for d in sleeps if d > 0] == []


async def test_deadline_caps_the_request_timeout():
    server = Server((200, completion()))
    llm = make_llm(server, timeout_s=60)
    await llm.achat(MSGS, deadline=time.perf_counter() + 0.5)
    assert 0 < server.requests[0].extensions["timeout"]["read"] <= 0.5
    server = Server((200, completion()))
    llm = make_llm(server, timeout_s=60)
    await llm.achat(MSGS)
    assert server.requests[0].extensions["timeout"]["read"] == 60


def sse(*chunks) -> str:
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def chunk(delta=None, finish=None, usage=None):
    c = {"id": "gen-1", "object": "chat.completion.chunk", "created": 0, "model": "fake/model",
         "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        c["usage"] = usage
    return c


async def test_stream_assembles_tool_calls_and_deltas():
    body = sse(
        chunk({"role": "assistant", "content": ""}),
        chunk({"content": "Net revenues "}),
        chunk({"content": "were $X [S1]."}),
        chunk({"tool_calls": [{"index": 0, "id": "c1", "type": "function",
                               "function": {"name": "search_docs", "arguments": ""}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"query": '}}]}),
        chunk({"tool_calls": [{"index": 1, "id": "c2", "type": "function",
                               "function": {"name": "get_post", "arguments": '{"id": 7}'}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"gs revenue"}'}}]}),
        chunk({}, finish="tool_calls"),
        chunk(None, usage={"prompt_tokens": 900, "completion_tokens": 40, "total_tokens": 940,
                           "prompt_tokens_details": {"cached_tokens": 512}, "cost": 0.0002}),
    )
    server = Server((200, body))
    llm = make_llm(server)
    pieces = []
    r = await llm.achat(MSGS, SPECS, on_delta=pieces.append)
    req = server.body()
    assert req["stream"] is True and req["stream_options"] == {"include_usage": True}
    assert pieces == ["Net revenues ", "were $X [S1]."]
    assert r.content == "Net revenues were $X [S1]."
    assert [(c.id, c.name, c.arguments) for c in r.tool_calls] == [
        ("c1", "search_docs", '{"query": "gs revenue"}'), ("c2", "get_post", '{"id": 7}')]
    assert (r.tokens_in, r.tokens_out, r.cached_tokens) == (900, 40, 512)
    assert r.usd_real == pytest.approx(0.0002) and r.run == "r"


async def test_no_stream_without_on_delta():
    server = Server((200, completion()))
    await make_llm(server).achat(MSGS)
    assert not server.body().get("stream")


async def test_usage_include_sent_for_openrouter():
    server = Server((200, completion()))
    await make_llm(server, "openrouter").achat(MSGS)
    assert server.body()["usage"] == {"include": True}

    server = Server((200, completion()))
    await make_llm(server, "ollama").achat(MSGS)
    assert "usage" not in server.body()


def test_make_async_client_reads_providers(monkeypatch):
    cfg = llm_cfg("openrouter", timeout_s=45)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    c = llm_mod.make_async_client(cfg, cfg["runs"]["r"])
    assert isinstance(c, openai.AsyncOpenAI)
    assert str(c.base_url).rstrip("/") == "https://openrouter.ai/api/v1"
    assert c.max_retries == 0 and c.timeout == 45                 # retries belong to achat, not the SDK

    cfg = llm_cfg("ollama", provider_timeout_s=120)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.test:11434/v1")
    c = llm_mod.make_async_client(cfg, cfg["runs"]["r"])
    assert str(c.base_url).rstrip("/") == "http://ollama.test:11434/v1" and c.timeout == 120

    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
        llm_mod.make_async_client(llm_cfg("openrouter"), llm_cfg("openrouter")["runs"]["r"])


def test_llm_has_no_sync_chat():
    assert not hasattr(LLM, "chat")
