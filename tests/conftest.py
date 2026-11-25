"""Shared fixtures for the agent tests: a scripted fake LLM (no network) and a tiny tool registry."""
import sys
from pathlib import Path

import pytest
from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.llm import Reply, ToolCall      # noqa: E402
from agent.tools import Args, Out, make_tool  # noqa: E402


class FakeLLM:
    """Returns the scripted replies in order; a callable item is called with (messages, specs, max_tokens);
    an Exception item is raised. Every call is recorded in .calls (with the deadline it got)."""

    max_output_tokens = 100

    def __init__(self, script, price_in=0.15, price_out=0.60):
        self.script = list(script)
        self.calls = []
        self.price_in, self.price_out = price_in, price_out

    def usd(self, tokens_in, tokens_out):
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000

    def chat(self, messages, specs=None, max_tokens=None, deadline=None):
        self.calls.append({"messages": [dict(m) for m in messages], "specs": specs, "max_tokens": max_tokens,
                           "deadline": deadline})
        if not self.script:
            raise AssertionError("FakeLLM: no scripted reply left")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(messages, specs, max_tokens)
        return item


def call(name, args="{}", id="c1"):
    return ToolCall(id, name, args)


def tool_reply(*calls, tin=100, tout=20, usd=None):
    r = Reply(None, list(calls), tin, tout)
    r.usd = usd if usd is not None else (tin * 0.15 + tout * 0.60) / 1_000_000
    return r


def text_reply(text, tin=100, tout=20, usd=None):
    r = Reply(text, [], tin, tout)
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
