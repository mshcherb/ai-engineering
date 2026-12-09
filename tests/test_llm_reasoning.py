"""HW4 3b: runs.<run>.reasoning_max_tokens (OpenRouter) -> extra_body.reasoning = {"max_tokens": N} of every request,
and the request's max_tokens raised by N.

Why: google/gemini-2.5-flash-lite (the backup run) with thinking off answers some requests that end with a tool
result with an empty candidate; OpenRouter turns it into "502 Provider returned an empty response", the same
request every time (temperature does not matter). With a thinking budget the same requests answer. Gemini counts
the thinking tokens against maxOutputTokens (a request with max_tokens 100 and a budget of 512 ended with
finish_reason length after 93 reasoning tokens), so the request's max_tokens = the answer's cap + the budget.
A run without the option (gpt-4o-mini, the primary) sends exactly the same request as before.
No network: httpx.MockTransport (tests/test_llm_async.py helpers)."""
import json

import openai
import httpx
import pytest

from agent.llm import LLM
from conftest import llm_cfg
from test_llm_async import MSGS, SPECS, Server, completion, sse, chunk

pytestmark = pytest.mark.anyio


def make(server, reasoning=None, provider="openrouter"):
    cfg = llm_cfg(provider)
    if reasoning is not None:
        cfg["runs"]["r"]["reasoning_max_tokens"] = reasoning
    client = openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    return LLM("r", cfg, client=client)


async def test_reasoning_budget_sent_and_added_to_max_tokens():
    server = Server((200, completion()), (200, completion()))
    llm = make(server, reasoning=512)
    await llm.achat(MSGS, SPECS)                       # the agent's cap (agent.max_output_tokens = 100)
    await llm.achat(MSGS, None, max_tokens=500)        # the final call's own cap
    for i, cap in ((0, 100), (1, 500)):
        body = server.body(i)
        assert body["reasoning"] == {"max_tokens": 512}
        assert body["max_tokens"] == cap + 512
        assert body["usage"] == {"include": True}      # the other extra_body fields stay


async def test_reasoning_budget_in_streamed_request():
    server = Server((200, sse(chunk({"content": "hi"}), chunk(finish="stop"))))
    await make(server, reasoning=512).achat(MSGS, SPECS, on_delta=lambda piece: None)
    body = server.body()
    assert body["stream"] is True and body["reasoning"] == {"max_tokens": 512} and body["max_tokens"] == 612


async def test_no_reasoning_option_request_unchanged():
    server = Server((200, completion()))
    await make(server).achat(MSGS, SPECS)
    assert server.body() == {"model": "fake/model", "messages": MSGS, "temperature": 0.0, "top_p": 1.0,
                             "max_tokens": 100, "tools": SPECS, "usage": {"include": True}}


@pytest.mark.parametrize("bad", [0, -1, 1.5, "512", True])
def test_reasoning_budget_must_be_a_positive_int(bad):
    with pytest.raises(ValueError, match="reasoning_max_tokens"):
        make(Server(), reasoning=bad)


def test_reasoning_budget_only_for_openrouter():
    with pytest.raises(ValueError, match="reasoning_max_tokens"):
        make(Server(), reasoning=512, provider="ollama")


async def test_config_primary_request_byte_identical_backup_has_budget():
    """The real config: the primary run (gpt-4o-mini) has no budget and its request body is the pre-change one;
    the Gemini flash-lite run (kept as an alternative backup) has one, at least 512 (its smallest thinking budget)."""
    from rag.rewrite import load_config
    cfg = load_config()
    acfg = cfg["agent"]
    assert "reasoning_max_tokens" not in cfg["runs"][acfg["run"]]
    assert cfg["runs"]["gemini_flash_lite_t0"]["reasoning_max_tokens"] >= 512
    server = Server((200, completion()))
    client = openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                                http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)))
    run = cfg["runs"][acfg["run"]]
    await LLM(acfg["run"], cfg, client=client).achat(MSGS, SPECS)
    # the bytes the pre-change code sent (captured 2026-12-08: the SDK's key order, compact separators)
    want = {"model": run["model"], "messages": MSGS, "max_tokens": acfg["max_output_tokens"],
            "temperature": run["temperature"], "tools": SPECS, "top_p": run.get("top_p", 1.0),
            "usage": {"include": True}}
    assert server.requests[0].content == json.dumps(want, separators=(",", ":")).encode()
