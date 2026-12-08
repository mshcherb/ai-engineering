"""Shared fixtures for the agent tests: a scripted fake LLM (no network) and a tiny tool registry."""
import asyncio
import inspect
import sys
from pathlib import Path

import pytest
from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.llm import Reply, ToolCall      # noqa: E402
from agent.tools import Args, Out, make_tool  # noqa: E402


class FakeLLM:
    """Returns the scripted replies in order; a callable item is called with (messages, specs, max_tokens);
    an Exception item is raised. Every call is recorded in .calls (with the deadline it got).

    achat runs the same script: an async callable item is awaited (a step that waits must use
    `await asyncio.sleep`, a blocking time.sleep would stall the event loop); with on_delta the final
    text is handed out in pieces before the Reply is returned."""

    max_output_tokens = 100

    def __init__(self, script, price_in=0.15, price_out=0.60):
        self.script = list(script)
        self.calls = []
        self.price_in, self.price_out = price_in, price_out

    def usd(self, tokens_in, tokens_out):
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000

    delta_size = 8                  # characters per on_delta piece in achat

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": [dict(m) for m in messages], "specs": specs, "max_tokens": max_tokens,
                           "deadline": deadline})
        if not self.script:
            raise AssertionError("FakeLLM: no scripted reply left")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def chat(self, messages, specs=None, max_tokens=None, deadline=None):
        item = self._next(messages, specs, max_tokens, deadline)
        if callable(item):
            item = item(messages, specs, max_tokens)
        return item

    async def achat(self, messages, specs=None, max_tokens=None, deadline=None, on_delta=None):
        item = self._next(messages, specs, max_tokens, deadline)
        if callable(item):
            item = item(messages, specs, max_tokens)
            if inspect.isawaitable(item):
                item = await item
        if on_delta is not None and item.content:
            for i in range(0, len(item.content), self.delta_size):
                r = on_delta(item.content[i:i + self.delta_size])
                if inspect.isawaitable(r):
                    await r
            await asyncio.sleep(0)
        return item


def llm_cfg(provider="openrouter", timeout_s=60, retries=3, backoff=2.0, provider_timeout_s=None):
    """A minimal config for agent.llm.LLM / make_async_client: one run `r` on `provider`, no .env needed."""
    providers = {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY"},
                 "ollama": {"base_url_env": "OLLAMA_BASE_URL", "base_url": "http://localhost:11434/v1",
                            "api_key": "ollama"}}
    if provider_timeout_s is not None:
        providers[provider]["timeout_s"] = provider_timeout_s
    return {"timeout_s": timeout_s, "max_retries": retries, "backoff_base_s": backoff,
            "providers": providers,
            "runs": {"r": {"provider": provider, "model": "fake/model", "temperature": 0.0, "top_p": 1.0}},
            "agent": {"run": "r", "max_output_tokens": 100, "prices": {"input": 0.15, "output": 0.60}}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def call(name, args="{}", id="c1"):
    return ToolCall(id, name, args)


def tool_reply(*calls, tin=100, tout=20, usd=None, cached=0, usd_real=None):
    """cached / usd_real: Reply.cached_tokens and Reply.usd_real (None = the provider gave no cost)."""
    r = Reply(None, list(calls), tin, tout, cached_tokens=cached, usd_real=usd_real)
    r.usd = usd if usd is not None else (tin * 0.15 + tout * 0.60) / 1_000_000
    return r


def text_reply(text, tin=100, tout=20, usd=None, cached=0, usd_real=None):
    r = Reply(text, [], tin, tout, cached_tokens=cached, usd_real=usd_real)
    r.usd = usd if usd is not None else (tin * 0.15 + tout * 0.60) / 1_000_000
    return r


class EchoArgs(Args):
    word: str = Field(min_length=1, max_length=20)
    times: int = Field(1, ge=1, le=3)


class EchoOut(Out):
    label: str
    text: str


def echo(a: EchoArgs) -> dict:
    return {"label": "E1", "text": " ".join([a.word] * a.times)}


@pytest.fixture
def registry():
    return {"echo": make_tool(EchoArgs, EchoOut, echo,
                              brief=lambda r, chars: [f"[{r['label']}] {r['text'][:chars]}" if chars else f"[{r['label']}]"])}


LIMITS = {"max_steps": 6, "max_tokens": 100000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}


@pytest.fixture
def limits():
    return dict(LIMITS)


@pytest.fixture(scope="session")
def opinions_db(tmp_path_factory):
    """The MCP server's DB built from the real HW1 data into a temp dir (the repo's data/mcp is not touched)."""
    from mcp_server.build_db import build
    path = tmp_path_factory.mktemp("mcp") / "opinions.sqlite"
    build(path)
    return path
