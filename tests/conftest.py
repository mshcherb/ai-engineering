"""Shared fixtures for the agent tests: a scripted fake LLM (no network) and a tiny tool registry."""
import asyncio
import inspect
import ipaddress
import os
import socket
import sys
from pathlib import Path

import pytest
from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class NetworkBlockedError(OSError):
    """Raised by the NO_NETWORK guard on a connect to a non-loopback address."""


def _is_loopback(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).split("%", 1)[0]          # IPv6 scope id
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False                           # any other host name: not resolved, blocked


def block_network(monkeypatch):
    """Patch socket.socket.connect / connect_ex: AF_INET/AF_INET6 connects to anything but loopback
    (127.0.0.0/8, ::1, "localhost") raise NetworkBlockedError naming NO_NETWORK. AF_UNIX is untouched.
    asyncio's selector loop and the HTTP clients go through sock.connect, so they are covered as well."""
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) \
                and not _is_loopback(address[0]):
            raise NetworkBlockedError(f"NO_NETWORK=1: connection to {address[0]!r} blocked in tests")

    def connect(self, address):
        check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        check(self, address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


# With NO_NETWORK=1 the guard is installed already here, before the project modules and the test modules are
# imported, so a download at import time (e.g. a tokenizer file) fails loudly at collection; it stays for the
# whole session. The autouse fixture below installs it per test as well.
if os.environ.get("NO_NETWORK") == "1":
    _SESSION_NETWORK_GUARD = pytest.MonkeyPatch()
    block_network(_SESSION_NETWORK_GUARD)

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


@pytest.fixture(autouse=True, scope="session")
def _trace_path(tmp_path_factory):
    """obs.trace (HW4 B5) writes spans to TRACE_PATH: in tests a file of the session's temp dir, never the repo's
    logs/trace.jsonl (a test that reads the spans sets its own TRACE_PATH under tmp_path)."""
    old = os.environ.get("TRACE_PATH")
    os.environ["TRACE_PATH"] = str(tmp_path_factory.mktemp("trace") / "trace.jsonl")
    yield
    if old is None:
        os.environ.pop("TRACE_PATH", None)
    else:
        os.environ["TRACE_PATH"] = old


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """With NO_NETWORK=1 (CI) every test runs with block_network installed."""
    if os.environ.get("NO_NETWORK") == "1":
        block_network(monkeypatch)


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
