"""A thin async wrapper over the chat API with tools: one call -> Reply (ported from the lesson 11 starter).

Model, provider, sampling, timeouts and retries come from config.yaml (`agent.run` -> `runs:` -> `providers:`).
One AsyncOpenAI client per LLM object, built by `make_async_client` (or handed in, e.g. a test client or the
process-wide client of the API). Retries are ours (the SDK's max_retries=0) and wait with `asyncio.sleep`.
"""
import asyncio
import inspect
import os
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from openai import AsyncOpenAI

from extractor.client import RETRYABLE
from rag.rewrite import load_config


def agent_config(cfg: dict | None = None) -> dict:
    """The `agent:` section of config.yaml (loads .env as well)."""
    return (cfg or load_config())["agent"]


def today(agent_cfg: dict) -> str:
    """Frozen date from config (evals), or the real date when it is null."""
    return agent_cfg.get("today") or date.today().isoformat()


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str             # JSON text, exactly as the model wrote it: it may be broken


@dataclass
class Reply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0           # from the token prices in config.yaml (agent.prices)
    cached_tokens: int = 0     # usage.prompt_tokens_details.cached_tokens, 0 when not reported
    usd_real: float | None = None   # usage.cost reported by the provider (OpenRouter), None when absent
    run: str | None = None     # the config run that produced the reply
    fallback: bool = False     # True when a backup run answered instead of the primary one


class OutOfTime(TimeoutError):
    """The request deadline passed before or during a model call (or a retry would have to sleep past it)."""


def provider_timeout(cfg: dict, run_cfg: dict) -> float:
    """timeout_s of the run's provider, else the global one."""
    return cfg["providers"][run_cfg["provider"]].get("timeout_s", cfg["timeout_s"])


def make_async_client(cfg: dict, run_cfg: dict) -> AsyncOpenAI:
    """AsyncOpenAI for the run's provider: base_url (env override via base_url_env), API key from
    api_key_env or a literal api_key, the provider's timeout. The SDK does not retry: LLM.achat does.
    .env is loaded by load_config (as for rag.rewrite.make_client), not here."""
    provider = run_cfg["provider"]
    pcfg = cfg["providers"][provider]
    base_url = os.getenv(pcfg.get("base_url_env", ""), pcfg["base_url"])
    api_key = os.getenv(pcfg["api_key_env"]) if "api_key_env" in pcfg else pcfg.get("api_key")
    if not api_key:
        raise RuntimeError(f"{provider}: API key missing, set {pcfg.get('api_key_env')} in .env")
    return AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=provider_timeout(cfg, run_cfg), max_retries=0)


def _usage(usage) -> tuple[int, int, int, float | None]:
    """(tokens_in, tokens_out, cached_tokens, cost) from an OpenAI usage object (or None)."""
    if usage is None:
        return 0, 0, 0, None
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", None) or 0) if details is not None else 0
    cost = getattr(usage, "cost", None)
    return usage.prompt_tokens or 0, usage.completion_tokens or 0, cached, (float(cost) if cost is not None else None)


class LLM:
    """One chat call with tools -> Reply. Retries transient errors with exponential backoff.

    Without a deadline every attempt gets the configured timeout (timeout_s of the provider, else of config).
    With one (the agent's max_seconds), every attempt gets min(timeout, time left) and no backoff sleep goes
    past it: then OutOfTime is raised instead of another attempt."""

    def __init__(self, run: str | None = None, cfg: dict | None = None, client: Any = None):
        cfg = cfg or load_config()
        acfg = agent_config(cfg)
        self.run = run or acfg["run"]
        self.run_cfg = cfg["runs"][self.run]
        self.provider, self.model = self.run_cfg["provider"], self.run_cfg["model"]
        self.client = client if client is not None else make_async_client(cfg, self.run_cfg)  # raises w/o key
        self.max_retries, self.backoff_base_s = cfg["max_retries"], cfg["backoff_base_s"]
        self.timeout_s = provider_timeout(cfg, self.run_cfg)
        self.max_output_tokens = acfg.get("max_output_tokens", 600)
        self.price_in, self.price_out = acfg["prices"]["input"], acfg["prices"]["output"]

    def usd(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000

    def _params(self, messages, specs, max_tokens, stream: bool) -> dict:
        kw = dict(model=self.model, messages=messages,
                  temperature=self.run_cfg["temperature"], top_p=self.run_cfg.get("top_p", 1.0),
                  max_tokens=max_tokens or self.max_output_tokens)
        if specs:
            kw["tools"] = specs
        if self.provider == "openrouter":
            kw["extra_body"] = {"usage": {"include": True}}       # real cost and cached tokens in usage
        if stream:
            kw["stream"] = True
            kw["stream_options"] = {"include_usage": True}
        return kw

    async def achat(self, messages: list[dict], specs: list[dict] | None = None, max_tokens: int | None = None,
                    deadline: float | None = None, on_delta: Callable[[str], Any] | None = None) -> Reply:
        """deadline: time.perf_counter() value no attempt and no backoff sleep may pass; None = no deadline.
        on_delta: called (sync or async) with every non-empty piece of the answer text; turns streaming on.
        Once a piece has been handed out the call is not retried (the text would be repeated)."""
        kw = self._params(messages, specs, max_tokens, stream=on_delta is not None)
        for attempt in range(self.max_retries + 1):
            timeout = self.timeout_s
            if deadline is not None:
                left = deadline - time.perf_counter()
                if left <= 0:
                    raise OutOfTime("no time left for a model call")
                timeout = min(timeout, left)
            sent = [False]
            try:
                api = self.client.with_options(timeout=timeout).chat.completions
                if on_delta is None:
                    return self._reply(await api.create(**kw))
                return await self._stream_attempt(api, kw, on_delta, sent, timeout if deadline is not None else None)
            except RETRYABLE as e:
                if deadline is not None and time.perf_counter() >= deadline:     # cut by the deadline
                    raise OutOfTime(f"model call stopped at the request deadline: {type(e).__name__}: {e}") from e
                if attempt == self.max_retries or sent[0]:
                    raise
                sleep = self.backoff_base_s * 2 ** attempt
                if deadline is not None and time.perf_counter() + sleep >= deadline:
                    raise OutOfTime(f"no time left for another attempt after {type(e).__name__}: {e}") from e
                await asyncio.sleep(sleep)
        raise AssertionError("unreachable")

    def _reply(self, r) -> Reply:
        m = r.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (m.tool_calls or [])]
        tin, tout, cached, cost = _usage(r.usage)
        return Reply(m.content, calls, tin, tout, self.usd(tin, tout), cached, cost, self.run)

    async def _stream_attempt(self, api, kw: dict, on_delta, sent: list[bool], left: float | None) -> Reply:
        """One streamed attempt: the stream is always closed (normal end, error, cancellation), and with a request
        deadline the WHOLE attempt (connect + every chunk) is bounded by `left` seconds, not only each read: a
        stream that trickles within the per-read timeout still ends at the deadline (OutOfTime)."""
        async def attempt() -> Reply:
            stream = await api.create(**kw)
            try:
                return await self._stream(stream, on_delta, sent)
            finally:
                await close_stream(stream)

        if left is None:
            return await attempt()
        try:
            async with asyncio.timeout(left) as cm:
                return await attempt()
        except TimeoutError as e:
            if cm.expired():
                raise OutOfTime(f"model stream stopped at the request deadline ({left:.1f} s)") from e
            raise

    async def _stream(self, stream, on_delta: Callable[[str], Any], sent: list[bool]) -> Reply:
        """Consume a chat.completion.chunk stream: forward text deltas, assemble tool calls from their
        fragments (keyed by index), take usage from the chunk that carries it (the last one)."""
        text: list[str] = []
        calls: dict[int, dict] = {}
        usage = None
        async for ch in stream:
            if ch.usage is not None:
                usage = ch.usage
            for choice in ch.choices or []:
                d = choice.delta
                if d is None:
                    continue
                if d.content:
                    text.append(d.content)
                    sent[0] = True
                    res = on_delta(d.content)
                    if inspect.isawaitable(res):
                        await res
                for tc in d.tool_calls or []:
                    c = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                    if tc.id:
                        c["id"] = tc.id
                    if tc.function is not None:
                        if tc.function.name:
                            c["name"] += tc.function.name
                        if tc.function.arguments:
                            c["arguments"] += tc.function.arguments
        tool_calls = [ToolCall(c["id"], c["name"], c["arguments"]) for _, c in sorted(calls.items())]
        tin, tout, cached, cost = _usage(usage)
        return Reply("".join(text) if text else None, tool_calls, tin, tout, self.usd(tin, tout),
                     cached, cost, self.run)


async def close_stream(stream) -> None:
    """Close an openai AsyncStream (close / aclose; sync or async), if it has a close at all."""
    close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
    if close is not None:
        res = close()
        if inspect.isawaitable(res):
            await res


def assistant_message(reply: Reply) -> dict:
    """The model's reply in the format the API expects back in `messages`."""
    msg = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                             for c in reply.tool_calls]
    return msg
