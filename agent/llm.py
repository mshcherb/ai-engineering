"""A thin async wrapper over the chat API with tools: one call -> Reply (ported from the lesson 11 starter).

Model, provider, sampling, timeouts and retries come from config.yaml (`agent.run` -> `runs:` -> `providers:`).
One AsyncOpenAI client per LLM object, built by `make_async_client` (or handed in, e.g. a test client or the
process-wide client of the API). Retries are ours (the SDK's max_retries=0) and wait with `asyncio.sleep`.

HW4 B8 (plan §2.7, D6): FallbackLLM(primary, backup) = agent.run with its own retries, then on a transient error
agent.fallback_run (the same model through another OpenRouter upstream: runs.<run>.provider_routing ->
extra_body.provider). build_llm() makes it from the config and the process's clients. LLM_FAULTS
(agent.faults.LlmFaults) fire at the start of every attempt. Prices: run_prices() is the one source (the run's own
`prices`, else agent.prices) for LLM.usd and the eval runner's estimate.
"""
import asyncio
import inspect
import os
import copy
import logging
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

import httpx
from openai import AsyncOpenAI

from extractor.client import RETRYABLE
from obs import metrics as obs_metrics
from rag.rewrite import load_config

log = logging.getLogger("agent.llm")
# errors that switch to the backup run: the client's transient errors and a transport error of a stream that broke
# (httpx.ReadError & co. are not wrapped by the SDK while iterating). After the first streamed piece only for a
# caller that buffers the pieces (on_reset, FallbackLLM docstring)
FALLBACK_ON = RETRYABLE + (httpx.TransportError,)


def call_status(e: BaseException) -> str:
    """The status of a failed model call attempt for ae_llm_responses_total (B6) and the alert (B7):
    429 | 5xx | timeout | conn | 401 | 402 | 403 (provider failures; the last three: it refuses our key or account
    until a person acts) | error (anything else, e.g. a 400: our own request). Only a label: what is retried or sent
    to the backup run is decided by RETRYABLE / FALLBACK_ON."""
    import openai
    if isinstance(e, openai.RateLimitError):
        return "429"
    if isinstance(e, openai.APIStatusError):
        if e.status_code in (401, 402, 403):
            return str(e.status_code)
        return "5xx" if e.status_code >= 500 else "error"
    if isinstance(e, (openai.APITimeoutError, httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(e, (openai.APIConnectionError, httpx.TransportError)):
        return "conn"
    return "error"


def agent_config(cfg: dict | None = None) -> dict:
    """The `agent:` section of config.yaml (loads .env as well)."""
    return (cfg or load_config())["agent"]


def today(agent_cfg: dict) -> str:
    """Frozen date from config (evals), or the real date when it is null."""
    return agent_cfg.get("today") or date.today().isoformat()


def run_prices(cfg: dict, run: str) -> dict:
    """USD per 1M tokens of a run: its own `prices` in config `runs:`, else agent.prices. The ONE source of the
    config price: LLM.usd and evals.agent.run.resolve_config (the $ estimate) both use it."""
    own = (cfg["runs"][run] or {}).get("prices")
    prices = own or cfg["agent"]["prices"]
    return {"input": prices["input"], "output": prices["output"]}


RUN_LIMIT_KEYS = ("max_usd",)     # the per-turn limits a run may set for itself (config runs.<run>.limits)


def run_limits(cfg: dict, run: str) -> dict:
    """The run's own per-turn limits (config runs.<run>.limits; {} when it has none), on top of agent.limits for
    the turns (or, in the API, the rest of a turn) this run answers. Only RUN_LIMIT_KEYS, each a positive number:
    anything else -> ValueError (the process does not start with a broken config). Applied by
    evals.agent.run.resolve_config (--run), agent.cli (--run) and agent.loop (FallbackLLM.reply_limits)."""
    own = (cfg["runs"][run] or {}).get("limits")
    if own is None:
        return {}
    if not isinstance(own, dict):
        raise ValueError(f"run {run}: limits must be a mapping, got {own!r}")
    unknown = sorted(set(own) - set(RUN_LIMIT_KEYS))
    if unknown:
        raise ValueError(f"run {run}: limits may set only {', '.join(RUN_LIMIT_KEYS)}, not {', '.join(unknown)}")
    for k, v in own.items():
        if type(v) not in (int, float) or not v > 0:
            raise ValueError(f"run {run}: limits.{k} must be a positive number, got {v!r}")
    return dict(own)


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
    fallback_error: str | None = None   # the primary's error class that made FallbackLLM switch (fallback only)
    model: str | None = None   # the provider model id of the run (config runs.<run>.model), for the trace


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

    def __init__(self, run: str | None = None, cfg: dict | None = None, client: Any = None,
                 faults: Any = None, role: str = "primary"):
        """faults: agent.faults.LlmFaults (LLM_FAULTS) or None = off; role: "primary" | "backup", the target of
        the faults. runs.<run>.provider_routing (OpenRouter only) -> extra_body.provider of every request."""
        cfg = cfg or load_config()
        acfg = agent_config(cfg)
        self.run = run or acfg["run"]
        self.run_cfg = cfg["runs"][self.run]
        self.provider, self.model = self.run_cfg["provider"], self.run_cfg["model"]
        self.routing = self.run_cfg.get("provider_routing")
        if self.routing is not None and self.provider != "openrouter":
            raise ValueError(f"run {self.run}: provider_routing is an OpenRouter option, provider is {self.provider}")
        self.reasoning = self.run_cfg.get("reasoning_max_tokens")   # thinking budget (OpenRouter), None = off
        if self.reasoning is not None:
            if self.provider != "openrouter":
                raise ValueError(f"run {self.run}: reasoning_max_tokens is an OpenRouter option, "
                                 f"provider is {self.provider}")
            if type(self.reasoning) is not int or self.reasoning <= 0:
                raise ValueError(f"run {self.run}: reasoning_max_tokens must be a positive int, "
                                 f"got {self.reasoning!r}")
        self.limits = run_limits(cfg, self.run)     # the run's own per-turn limits ({} = agent.limits only)
        self.faults, self.role = faults, role
        self.wall_bound = False    # True (the primary of a FallbackLLM): EVERY attempt, streamed or not, with or
                                   # without a deadline, ends after its timeout by our own clock, not only the SDK's
        self.client = client if client is not None else make_async_client(cfg, self.run_cfg)  # raises w/o key
        self.max_retries, self.backoff_base_s = cfg["max_retries"], cfg["backoff_base_s"]
        self.timeout_s = provider_timeout(cfg, self.run_cfg)
        self.max_output_tokens = acfg.get("max_output_tokens", 600)
        prices = run_prices(cfg, self.run)
        self.price_in, self.price_out = prices["input"], prices["output"]

    def with_faults(self, faults: Any) -> "LLM":
        """The same run and client with other fault counters (a new request / job)."""
        other = copy.copy(self)
        other.faults = faults
        return other

    def usd(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000

    def _params(self, messages, specs, max_tokens, stream: bool) -> dict:
        """The request. runs.<run>.reasoning_max_tokens (OpenRouter): extra_body.reasoning.max_tokens, and the
        budget is ADDED to max_tokens (Gemini counts thinking tokens against its output limit: the answer keeps
        its own cap). Without it the request is exactly the one without the option."""
        cap = max_tokens or self.max_output_tokens
        kw = dict(model=self.model, messages=messages,
                  temperature=self.run_cfg["temperature"], top_p=self.run_cfg.get("top_p", 1.0),
                  max_tokens=cap + (self.reasoning or 0))
        if specs:
            kw["tools"] = specs
        if self.provider == "openrouter":
            kw["extra_body"] = {"usage": {"include": True}}       # real cost and cached tokens in usage
            if self.routing:
                kw["extra_body"]["provider"] = dict(self.routing)  # the upstream(s) OpenRouter may use
            if self.reasoning:
                kw["extra_body"]["reasoning"] = {"max_tokens": self.reasoning}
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
                reply = await self._attempt(kw, on_delta, sent, timeout, deadline)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                obs_metrics.llm_call(self.run, call_status(e))  # B6: every attempt; the alert window (B7)
                if not isinstance(e, RETRYABLE):
                    raise
                if deadline is not None and time.perf_counter() >= deadline:     # cut by the deadline
                    raise OutOfTime(f"model call stopped at the request deadline: {type(e).__name__}: {e}") from e
                if attempt == self.max_retries or sent[0]:
                    raise
                sleep = self.backoff_base_s * 2 ** attempt
                if deadline is not None and time.perf_counter() + sleep >= deadline:
                    raise OutOfTime(f"no time left for another attempt after {type(e).__name__}: {e}") from e
                await asyncio.sleep(sleep)
                continue
            obs_metrics.llm_call(self.run, "ok")
            return reply
        raise AssertionError("unreachable")

    async def _attempt(self, kw: dict, on_delta, sent: list[bool], timeout: float, deadline: float | None) -> Reply:
        """One attempt: the LLM_FAULTS due for this role first (before anything is sent), then the call."""
        if self.faults:
            self.faults.fire(self.role)
        api = self.client.with_options(timeout=timeout).chat.completions
        bound = timeout if (deadline is not None or self.wall_bound) else None
        if on_delta is None:
            if not self.wall_bound:
                return self._reply(await api.create(**kw))
            return self._reply(await self._bounded(api.create(**kw), timeout, deadline))
        return await self._stream_attempt(api, kw, on_delta, sent, bound, deadline)

    def _reply(self, r) -> Reply:
        m = r.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (m.tool_calls or [])]
        tin, tout, cached, cost = _usage(r.usage)
        return Reply(m.content, calls, tin, tout, self.usd(tin, tout), cached, cost, self.run, model=self.model)

    @staticmethod
    def _cut(bound: float, deadline: float | None, e: BaseException) -> Exception:
        """What an attempt cut by our own clock raises: OutOfTime when the deadline has come, else a read timeout
        (RETRYABLE: retried, or the switch to the backup run)."""
        if deadline is not None and time.perf_counter() >= deadline - 1e-3:
            return OutOfTime(f"model call stopped at the request deadline ({bound:.1f} s)")
        return httpx.ReadTimeout(f"model attempt exceeded its {bound:.1f} s bound")

    async def _bounded(self, coro, bound: float, deadline: float | None):
        """await coro, ended after `bound` seconds by the event loop's clock (a hang the SDK does not end)."""
        try:
            async with asyncio.timeout(bound) as cm:
                return await coro
        except TimeoutError as e:
            if cm.expired():
                raise self._cut(bound, deadline, e) from e
            raise

    async def _stream_attempt(self, api, kw: dict, on_delta, sent: list[bool], left: float | None,
                              deadline: float | None = None) -> Reply:
        """One streamed attempt: the stream is always closed (normal end, error, cancellation), and with a bound
        (`left`: a request deadline, or wall_bound) the WHOLE attempt (connect + every chunk) is bounded by `left`
        seconds, not only each read: a stream that trickles within the per-read timeout still ends then
        (OutOfTime at the deadline, a retryable read timeout before it)."""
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
                raise self._cut(left, deadline, e) from e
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
                     cached, cost, self.run, model=self.model)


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


class FallbackLLM:
    """The model chain of the API and the worker (plan §2.7, D6): the primary run with its own retries; when it
    fails with a transient error (FALLBACK_ON: timeout, connection, 429, 5xx) the backup run answers the SAME
    call (Reply.run = the backup's run, Reply.fallback = True, Reply.fallback_error = the primary's error class).
    If the backup fails too, its error propagates (agent.loop: stop llm_error -> stale copy or 503).

    No switch (the primary's error propagates): a non-transient error (400, 401, ...: the backup would refuse the
    same request), OutOfTime (the request deadline: no time for another run), no backup run, and a streamed call
    whose primary already handed out a piece of text to a caller that cannot take it back (no on_reset: §2.7
    item 4, after the first token the caller gets the error, never a second text). That is decided HERE, by
    counting the pieces this object relayed to the caller's on_delta, not by any flag inside LLM.

    Streaming with on_reset (3c, review N8): a caller that buffers the pieces until the call ends (agent.loop holds a
    step's pieces; the API's SSE sends only the checked final text, guardrails.output) passes on_reset. Then a
    switchable failure after the primary's first piece switches too: on_reset() is called first (the caller drops
    the primary's partial pieces), and the backup's pieces follow, so the caller ends with one text, the backup's.
    The primary's partial generation is paid and lost (its usage never arrives on a broken stream).

    The primary's budget (config agent.fallback, applied by build_llm only when there is a backup, so the switch
    comes in time): every primary attempt is wall-bounded (primary_timeout_s, LLM.wall_bound: also a hang the SDK
    does not end), at most primary_max_retries retries with primary_backoff_s backoff; with a request deadline the
    primary's calls end at deadline - reserve_s (backup_reserve_s), but get at least half of the time left. A
    primary cut by that earlier end (OutOfTime before the request deadline) switches too.

    Same interface as LLM for agent.loop: achat, max_output_tokens, usd (the higher price of the two runs: the
    forecast must hold whichever answers), run (the primary's), and reply_limits (below)."""

    def __init__(self, primary: LLM, backup: LLM | None = None, reserve_s: float = 0.0):
        self.primary, self.backup, self.reserve_s = primary, backup, reserve_s
        self.run = primary.run
        self.max_output_tokens = primary.max_output_tokens

    @property
    def faults(self):
        return self.primary.faults

    def usd(self, tokens_in: int, tokens_out: int) -> float:
        return max(m.usd(tokens_in, tokens_out) for m in (self.primary, self.backup) if m is not None)

    def reply_limits(self, reply: Reply) -> dict:
        """The per-turn limits that hold once this reply came (agent.loop): the backup run's own (config
        runs.<backup>.limits, e.g. a higher max_usd for a pricier model) when the backup answered, else {} (the
        caller's limits: agent.limits, as without a backup)."""
        if reply.fallback and self.backup is not None:
            return dict(self.backup.limits)
        return {}

    def for_request(self) -> "FallbackLLM":
        """The same runs and clients with fresh LLM_FAULTS counters (xN counts per request / job)."""
        faults = self.faults.fresh() if self.faults else self.faults
        return FallbackLLM(self.primary.with_faults(faults),
                           self.backup.with_faults(faults) if self.backup is not None else None, self.reserve_s)

    async def achat(self, messages: list[dict], specs: list[dict] | None = None, max_tokens: int | None = None,
                    deadline: float | None = None, on_delta: Callable[[str], Any] | None = None,
                    on_reset: Callable[[], Any] | None = None) -> Reply:
        """As LLM.achat; on_reset (sync or async, only with on_delta): the caller buffers the pieces and can drop
        them, so a switch after the primary's first piece is allowed (class docstring)."""
        relayed = 0

        async def relay(piece: str):
            nonlocal relayed
            relayed += 1
            res = on_delta(piece)
            if inspect.isawaitable(res):
                await res

        primary_deadline = deadline
        if deadline is not None and self.backup is not None:
            left = deadline - time.perf_counter()
            primary_deadline = deadline - max(0.0, min(self.reserve_s, left / 2))   # the backup's share
        try:
            return await self.primary.achat(messages, specs, max_tokens, primary_deadline,
                                            relay if on_delta is not None else None)
        except OutOfTime as e:              # the request deadline: propagate; only the primary's share: switch
            if (self.backup is None or (relayed and on_reset is None) or deadline is None
                    or primary_deadline >= deadline or time.perf_counter() >= deadline):
                raise
            first = e
        except FALLBACK_ON as e:
            if self.backup is None or (relayed and on_reset is None):
                raise
            first = e
        log.warning("model run %s failed (%s, after %d streamed piece(s)); the backup run %s answers",
                    self.primary.run, type(first).__name__, relayed, self.backup.run)
        if relayed:                         # the caller drops the primary's partial text (nothing went out)
            res = on_reset()
            if inspect.isawaitable(res):
                await res
        obs_metrics.inc("ae_llm_fallback_total", **{"from": self.primary.run, "to": self.backup.run})
        reply = await self.backup.achat(messages, specs, max_tokens, deadline, on_delta)
        reply.run, reply.fallback, reply.fallback_error = self.backup.run, True, type(first).__name__
        return reply


# config agent.fallback: the primary's budget when a backup run exists (FallbackLLM docstring)
FALLBACK_DEFAULTS = {"primary_timeout_s": 20.0, "primary_max_retries": 1, "primary_backoff_s": 0.5,
                     "backup_reserve_s": 20.0}


def build_llm(cfg: dict, clients: dict, faults_spec: str | None = None) -> FallbackLLM | None:
    """FallbackLLM of config agent.run and agent.fallback_run (absent = no backup) over the process's clients
    ({provider: AsyncOpenAI | None}: one client per provider, shared by every request); faults_spec = LLM_FAULTS.
    None when the primary run has no client (no provider key): the caller answers 503 model_unavailable."""
    from agent.faults import LlmFaults
    acfg = agent_config(cfg)
    primary_run, backup_run = acfg["run"], acfg.get("fallback_run")
    policy = {**FALLBACK_DEFAULTS, **(acfg.get("fallback") or {})}
    faults = LlmFaults(faults_spec) if faults_spec else None
    client = clients.get(cfg["runs"][primary_run]["provider"])
    if client is None:
        return None
    primary = LLM(primary_run, cfg, client=client, faults=faults, role="primary")
    backup = None
    if backup_run:
        bclient = clients.get(cfg["runs"][backup_run]["provider"])
        if bclient is not None:
            backup = LLM(backup_run, cfg, client=bclient, faults=faults, role="backup")
        else:
            log.error("backup run %s has no client (provider key missing): no fallback", backup_run)
    if backup is None:
        return FallbackLLM(primary, None)               # no backup: the primary keeps the global retry policy
    primary.timeout_s = min(primary.timeout_s, float(policy["primary_timeout_s"]))
    primary.max_retries = int(policy["primary_max_retries"])
    primary.backoff_base_s = float(policy["primary_backoff_s"])
    primary.wall_bound = True
    return FallbackLLM(primary, backup, float(policy["backup_reserve_s"]))


def model_clients(cfg: dict) -> dict:
    """{provider: AsyncOpenAI | None} for the providers of agent.run and agent.fallback_run: ONE client per
    provider (both runs on OpenRouter share it); None when the provider's key is missing (logged)."""
    acfg = agent_config(cfg)
    clients: dict = {}
    for run in (acfg["run"], acfg.get("fallback_run")):
        if not run:
            continue
        run_cfg = cfg["runs"][run]
        if run_cfg["provider"] in clients:
            continue
        try:
            clients[run_cfg["provider"]] = make_async_client(cfg, run_cfg)
        except RuntimeError as e:
            log.error("model client not built: %s", e)
            clients[run_cfg["provider"]] = None
    return clients


async def close_clients(clients: dict) -> None:
    """Close every distinct model client (sync or async close)."""
    seen = set()
    for client in clients.values():
        if client is None or id(client) in seen:
            continue
        seen.add(id(client))
        close = getattr(client, "close", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result
