"""A thin wrapper over the chat API with tools: one call -> Reply (ported from the lesson 11 starter).

Model, provider, sampling, timeouts and retries come from config.yaml (`agent.run` -> `runs:` -> `providers:`);
the OpenAI client is built by the HW2 helper `rag.rewrite.make_client`, so base_url / api key resolution is shared.
"""
import time
from dataclasses import dataclass, field
from datetime import date

from extractor.client import RETRYABLE
from rag.rewrite import load_config, make_client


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


class OutOfTime(TimeoutError):
    """The request deadline passed before or during a model call (or a retry would have to sleep past it)."""


class LLM:
    """One chat call with tools -> Reply. Retries transient errors with exponential backoff.

    Without a deadline every attempt gets the configured timeout (timeout_s of the provider, else of config).
    With one (the agent's max_seconds), every attempt gets min(timeout, time left) and no backoff sleep goes
    past it: then OutOfTime is raised instead of another attempt."""

    def __init__(self, run: str | None = None, cfg: dict | None = None):
        cfg = cfg or load_config()
        acfg = agent_config(cfg)
        self.run = run or acfg["run"]
        self.run_cfg = cfg["runs"][self.run]
        base = make_client(cfg, self.run_cfg)          # raises if the API key is missing
        self.client, self.model = base.client, base.model
        self.max_retries, self.backoff_base_s = base.max_retries, base.backoff_base_s
        self.timeout_s = cfg["providers"][self.run_cfg["provider"]].get("timeout_s", cfg["timeout_s"])
        self.max_output_tokens = acfg.get("max_output_tokens", 600)
        self.price_in, self.price_out = acfg["prices"]["input"], acfg["prices"]["output"]

    def usd(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000

    def chat(self, messages: list[dict], specs: list[dict] | None = None, max_tokens: int | None = None,
             deadline: float | None = None) -> Reply:
        """deadline: time.perf_counter() value no attempt and no backoff sleep may pass; None = no deadline."""
        for attempt in range(self.max_retries + 1):
            timeout = self.timeout_s
            if deadline is not None:
                left = deadline - time.perf_counter()
                if left <= 0:
                    raise OutOfTime("no time left for a model call")
                timeout = min(timeout, left)
            try:
                r = self.client.with_options(timeout=timeout).chat.completions.create(
                    model=self.model, messages=messages,
                    temperature=self.run_cfg["temperature"], top_p=self.run_cfg.get("top_p", 1.0),
                    max_tokens=max_tokens or self.max_output_tokens,
                    **({"tools": specs} if specs else {}))
                break
            except RETRYABLE as e:
                if deadline is not None and time.perf_counter() >= deadline:     # cut by the deadline
                    raise OutOfTime(f"model call stopped at the request deadline: {type(e).__name__}: {e}") from e
                if attempt == self.max_retries:
                    raise
                sleep = self.backoff_base_s * 2 ** attempt
                if deadline is not None and time.perf_counter() + sleep >= deadline:
                    raise OutOfTime(f"no time left for another attempt after {type(e).__name__}: {e}") from e
                time.sleep(sleep)
        m = r.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments) for c in (m.tool_calls or [])]
        tin = r.usage.prompt_tokens if r.usage else 0
        tout = r.usage.completion_tokens if r.usage else 0
        return Reply(m.content, calls, tin, tout, self.usd(tin, tout))


def assistant_message(reply: Reply) -> dict:
    """The model's reply in the format the API expects back in `messages`."""
    msg = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                             for c in reply.tool_calls]
    return msg
