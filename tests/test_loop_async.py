"""HW4 A3: the async agent loop (agent.loop.arun_*), its sync shims and the tool executor.

Tools that are plain functions run in agent.loop.TOOL_EXECUTOR via loop.run_in_executor(..., ctx.run, fn, args)
under asyncio.wait_for; retries sleep with asyncio.sleep; the sync names (execute, run_agent, run_turn,
final_answer) are shims that refuse to run inside a running event loop."""
import asyncio
import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import agent.loop as loop
from agent.llm import agent_config
from agent.session import Session
from agent.tools import make_tool
from conftest import EchoArgs, EchoOut, FakeLLM, call, echo, text_reply, tool_reply

pytestmark = pytest.mark.anyio

SPECS = [{"type": "function", "function": {"name": "echo"}}]
TRACE_ID = contextvars.ContextVar("test_trace_id", default=None)   # stands in for the trace id of obs (3b)


class AsyncOnlyLLM(FakeLLM):
    """The async loop must call achat, never the sync chat."""

    def chat(self, *a, **kw):
        raise AssertionError("the async loop called the sync chat")


def slow_reply(text, seconds=0.3):
    async def step(messages, specs, max_tokens):
        await asyncio.sleep(seconds)
        return text_reply(text)
    return step


def sleeper(seconds):
    def fn(a):
        time.sleep(seconds)
        return echo(a)
    return fn


async def test_arun_agent_answer(registry, limits):
    llm = AsyncOnlyLLM([tool_reply(call("echo", '{"word": "hi", "times": 2}')), text_reply("done [E1]")])
    t = await loop.arun_agent(llm, "q", registry, SPECS, "system", limits)
    assert (t["stop"], t["answer"], t["answer_source"]) == ("answer", "done [E1]", "model")
    c = t["tool_calls"][0]
    assert (c["status"], c["error_kind"]) == ("ok", "none") and "hi hi" in c["result"]
    assert len(llm.calls) == 2 and t["tokens_in"] == 200


async def test_two_turns_run_concurrently(registry, limits):
    a, b = AsyncOnlyLLM([slow_reply("A")]), AsyncOnlyLLM([slow_reply("B")])
    t0 = time.perf_counter()
    ta, tb = await asyncio.gather(
        loop.arun_agent(a, "qa", registry, SPECS, "system", limits),
        loop.arun_turn(Session(), b, "qb", registry, SPECS, "system", limits))
    elapsed = time.perf_counter() - t0
    assert (ta["answer"], tb["answer"]) == ("A", "B")
    assert elapsed < 0.5, f"two 0.3 s turns took {elapsed:.2f} s: they did not overlap"


async def test_sync_shim_inside_running_loop_raises(registry, limits):
    llm = FakeLLM([text_reply("x"), text_reply("y")])
    with pytest.raises(RuntimeError, match="arun_"):
        loop.run_agent(llm, "q", registry, SPECS, "system", limits)
    with pytest.raises(RuntimeError, match="arun_"):
        loop.run_turn(Session(), llm, "q", registry, SPECS, "system", limits)
    assert llm.calls == []                                  # refused before any model call


async def test_tool_timeout_wait_for(monkeypatch):
    def no_thread(*a, **kw):
        raise AssertionError("the old thread-based call_with_timeout was used")
    monkeypatch.setattr(loop, "call_with_timeout", no_thread, raising=False)
    waited = []
    real_wait_for = asyncio.wait_for

    async def spy(aw, timeout, *a, **kw):
        waited.append(timeout)
        return await real_wait_for(aw, timeout, *a, **kw)
    monkeypatch.setattr(asyncio, "wait_for", spy)

    reg = {"slow": make_tool(EchoArgs, EchoOut, sleeper(0.6), safe=False)}
    t0 = time.perf_counter()
    r = await loop.aexecute("slow", '{"word": "hi"}', reg, timeout=0.1)
    elapsed = time.perf_counter() - t0
    assert (r["status"], r["error_kind"]) == ("error", "timeout") and len(r["attempts"]) == 1
    assert elapsed < 0.4, f"the 0.1 s timeout fired after {elapsed:.2f} s"
    assert any(w == pytest.approx(0.1, abs=0.01) for w in waited), waited


async def test_tool_retry_sleep_is_async(monkeypatch):
    def no_blocking_sleep(s):
        raise AssertionError(f"time.sleep({s}) blocks the event loop")
    monkeypatch.setattr(loop.time, "sleep", no_blocking_sleep)
    slept = []
    real_sleep = asyncio.sleep

    async def spy(delay, *a, **kw):
        slept.append(delay)
        return await real_sleep(delay, *a, **kw)
    monkeypatch.setattr(asyncio, "sleep", spy)

    n = []

    def flaky(a):
        n.append(1)
        if len(n) == 1:
            raise ConnectionError("reset by peer")
        return echo(a)
    reg = {"echo": make_tool(EchoArgs, EchoOut, flaky)}          # safe=True by default: retried
    retry = {"max_attempts": 3, "backoff_base_s": 0.05, "backoff_max_s": 0.1}
    r = await loop.aexecute("echo", '{"word": "hi"}', reg, timeout=2, retry=retry,
                            deadline=time.perf_counter() + 5)
    assert r["error_kind"] == "none" and len(r["attempts"]) == 2 and r["attempts"][0]["sleep_s"] == 0.05
    assert 0.05 in slept, slept


async def test_trace_id_reaches_tool_thread():
    assert isinstance(loop.TOOL_EXECUTOR, ThreadPoolExecutor)
    assert loop.TOOL_EXECUTOR._max_workers == agent_config()["tool_workers"] == 8
    seen = {}

    def fn(a):
        seen["trace_id"], seen["thread"] = TRACE_ID.get(), threading.current_thread()
        return echo(a)
    reg = {"echo": make_tool(EchoArgs, EchoOut, fn)}
    token = TRACE_ID.set("trace-123")
    try:
        r = await loop.aexecute("echo", '{"word": "hi"}', reg, timeout=2)
    finally:
        TRACE_ID.reset(token)
    assert r["error_kind"] == "none"
    assert seen["trace_id"] == "trace-123"                  # copy_context carried it into the worker thread
    assert seen["thread"] is not threading.main_thread() and seen["thread"] in loop.TOOL_EXECUTOR._threads


async def test_hung_tool_does_not_block_loop():
    ticks = []
    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            ticks.append(time.perf_counter())
            await asyncio.sleep(0.02)

    reg = {"hung": make_tool(EchoArgs, EchoOut, sleeper(1.0), safe=False)}
    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    t0 = time.perf_counter()
    r = await loop.aexecute("hung", '{"word": "hi"}', reg, timeout=0.2)
    t1 = time.perf_counter()
    stop.set()
    await task
    assert r["error_kind"] == "timeout" and t1 - t0 < 0.6
    during = [t for t in ticks if t0 <= t <= t1]
    assert len(during) >= 5, f"the loop ticked {len(during)} times during the 0.2 s tool timeout"


# ---------------------------------------------------------------- A5: cached_tokens and usd_real in the trace

async def test_trace_records_cached_tokens_and_usd_real(registry, limits):
    """Every model call of the trace (steps and final_call) carries Reply.cached_tokens and Reply.usd_real;
    the totals: cached_tokens = sum, usd_real = sum of the KNOWN values (a call without a provider cost adds
    nothing), None only when no call reported a cost; usd_real is rounded like usd (8 decimals)."""
    # 1. two steps: one with a provider cost and a cached prefix, one without a cost
    llm = AsyncOnlyLLM([tool_reply(call("echo", '{"word": "hi"}'), tin=1000, cached=768, usd_real=1.234567891e-4),
                        text_reply("done [E1]", tin=1200, cached=1024, usd_real=None)])
    t = await loop.arun_agent(llm, "q", registry, SPECS, "system", limits)
    assert t["stop"] == "answer"
    assert [(s["cached_tokens"], s["usd_real"]) for s in t["steps"]] == [(768, 1.234567891e-4), (1024, None)]
    assert t["cached_tokens"] == 1792 and t["tokens_in"] == 2200
    assert t["usd_real"] == round(1.234567891e-4, 8) == 0.00012346

    # 2. no call reported a cost: the total is None (unknown), not 0.0; nothing cached = 0
    llm = AsyncOnlyLLM([text_reply("done")])
    t = await loop.arun_agent(llm, "q", registry, SPECS, "system", limits)
    assert (t["steps"][0]["cached_tokens"], t["steps"][0]["usd_real"]) == (0, None)
    assert t["cached_tokens"] == 0 and t["usd_real"] is None

    # 3. a stop by a limit: the final call carries both fields and is in the totals
    limits["max_steps"] = 1
    llm = AsyncOnlyLLM([tool_reply(call("echo", '{"word": "a"}'), tin=500, cached=256, usd_real=0.00001),
                        text_reply("partial [E1]", tin=300, cached=128, usd_real=0.000003333333333)])
    t = await loop.arun_agent(llm, "q", registry, SPECS, "system", limits)
    assert t["stop"].startswith("max_steps") and t["answer_source"] == "final_call"
    fc = t["final_call"]
    assert fc["status"] == "ok" and (fc["cached_tokens"], fc["usd_real"]) == (128, 0.000003333333333)
    assert t["cached_tokens"] == 256 + 128
    assert t["usd_real"] == round(0.00001 + 0.000003333333333, 8) == 0.00001333
