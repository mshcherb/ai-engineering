"""agent.faults + retries in agent.loop.execute: every fault kind, retry -> success, retry -> give up, 429
retry_after, no retry for an unsafe tool, the idempotent tool retried, drop_after_write, schema, the deadline.
No network: small fake tools; short timeouts and backoff so the file runs in a few seconds."""
import inspect
import json
import time

import pytest

from agent.faults import RateLimited, ServiceUnavailable, change_format, parse, wrap_registry
from agent.loop import allow_all, execute, run_agent, show
from agent.tools import Args, Out, make_tool
from conftest import EchoArgs, EchoOut, FakeLLM, call, echo, text_reply, tool_reply

FAST = {"max_attempts": 3, "backoff_base_s": 0.01, "backoff_max_s": 0.05}
ARGS = '{"word": "hi"}'


def echo_reg(**meta):
    return {"echo": make_tool(EchoArgs, EchoOut, echo, **meta)}


def faulty(spec, reg=None, **kw):
    return wrap_registry(reg or echo_reg(), spec, **kw)


# ---------------------------------------------------------------- the FAULTS syntax

def test_parse():
    fs = parse(" 503x2:search_docs, schema,429:get_opinions,drop_after_write ,timeoutx1")
    assert [str(f) for f in fs] == ["503x2:search_docs", "schema", "429:get_opinions", "drop_after_write",
                                    "timeoutx1"]
    assert parse("") == [] and parse(None) == []


@pytest.mark.parametrize("bad", ["500", "503:", "schema:x:y", "slow"])
def test_parse_rejects_typos(bad):
    with pytest.raises(ValueError, match="FAULTS"):
        parse(bad)


def test_unknown_tool_rejected():
    with pytest.raises(ValueError, match="unknown tool"):
        faulty("503:serch_docs")


def test_no_faults_same_tools(monkeypatch):
    monkeypatch.delenv("FAULTS", raising=False)
    reg = echo_reg()
    assert wrap_registry(reg) == reg


def test_env_and_targeting(monkeypatch):
    monkeypatch.setenv("FAULTS", "503:echo")
    reg = {**echo_reg(), "other": make_tool(EchoArgs, EchoOut, echo)}
    wrapped = wrap_registry(reg)
    assert wrapped["echo"].meta["faults"] == ["503:echo"] and "faults" not in wrapped["other"].meta
    with pytest.raises(ServiceUnavailable):
        wrapped["echo"].fn(EchoArgs(word="hi"))
    assert wrapped["other"].fn(EchoArgs(word="hi"))["text"] == "hi"
    assert (wrapped["echo"].args, wrapped["echo"].out) == (EchoArgs, EchoOut)   # the contract is kept


# ---------------------------------------------------------------- 503 / 429 / timeout with retries

def test_503_retry_then_give_up():
    r = execute("echo", ARGS, faulty("503"), retry=FAST)
    assert (r["status"], r["error_kind"]) == ("error", "unavailable")
    assert [a["n"] for a in r["attempts"]] == [1, 2, 3]
    assert all("ServiceUnavailable: 503" in a["error"] for a in r["attempts"])
    assert [a["sleep_s"] for a in r["attempts"]] == [0.01, 0.02, None]           # exponential, none after the last
    assert r["error_detail"] == r["attempts"]
    text = r["result"]
    assert text.startswith("ERROR: unavailable: echo failed 3 time(s)")
    assert "do not answer from memory or make up the data" in text and "tell the user" in text


def test_503x2_retry_then_success():
    r = execute("echo", ARGS, faulty("503x2"), retry=FAST)
    assert (r["status"], r["error_kind"]) == ("ok", "none")
    assert json.loads(r["result"]) == {"label": "E1", "text": "hi"}
    assert [a["error"] is None for a in r["attempts"]] == [False, False, True]


def test_no_retry_config_one_attempt():
    r = execute("echo", ARGS, faulty("503x1"))
    assert r["error_kind"] == "unavailable" and len(r["attempts"]) == 1


def test_429_retry_after_respected():
    reg = faulty("429x1", retry_after_s=0.15)
    t0 = time.perf_counter()
    r = execute("echo", ARGS, reg, retry=FAST)                   # backoff would be 0.01 s
    assert r["error_kind"] == "none"
    assert r["attempts"][0]["sleep_s"] == 0.15 and "RateLimited: 429" in r["attempts"][0]["error"]
    assert time.perf_counter() - t0 >= 0.15


def test_429_error_type():
    e = RateLimited(retry_after=2)
    assert (e.status, e.retry_after) == (429, 2) and "retry after 2 s" in str(e)


def test_timeout_fault_hits_the_loop_timeout():
    reg = faulty("timeout", hang_s=2)
    t0 = time.perf_counter()
    r = execute("echo", ARGS, reg, timeout=0.1, retry={**FAST, "max_attempts": 2})
    assert time.perf_counter() - t0 < 1.0                      # the hang is cut by the tool timeout
    assert r["error_kind"] == "unavailable"
    assert [a["error"] for a in r["attempts"]] == ["ToolTimeout: no result after 0.1 s"] * 2


def test_timeoutx1_then_success():
    r = execute("echo", ARGS, faulty("timeoutx1", hang_s=2), timeout=0.1, retry=FAST)
    assert r["error_kind"] == "none" and len(r["attempts"]) == 2


def test_connection_error_is_transient():
    calls = []

    def flaky(a):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("reset by peer")
        return echo(a)

    r = execute("echo", ARGS, {"echo": make_tool(EchoArgs, EchoOut, flaky)}, retry=FAST)
    assert r["error_kind"] == "none" and len(calls) == 2


# ---------------------------------------------------------------- who is retried

def test_unsafe_tool_never_retried():
    reg = faulty("503x1", echo_reg(safe=False))
    r = execute("echo", ARGS, reg, retry=FAST)
    assert (r["error_kind"], len(r["attempts"])) == ("exception", 1)
    assert "ServiceUnavailable: 503" in r["result"]


class Store:
    """A fake write target: rows by key; a repeat of the same key is already_done (the idempotent tool)."""

    def __init__(self):
        self.rows, self.writes = {}, 0


class WriteArgs(Args):
    ticker: str


class WriteOut(Out):
    status: str
    id: int


def write_tool(store: Store, idempotent: bool):
    def add(a: WriteArgs) -> dict:
        if idempotent and a.ticker in store.rows:
            return {"status": "already_done", "id": store.rows[a.ticker]}
        store.writes += 1
        store.rows[a.ticker] = store.rows.get(a.ticker, len(store.rows) + 1)
        return {"status": "ok", "id": store.rows[a.ticker]}

    return {"add": make_tool(WriteArgs, WriteOut, add, safe=False, side_effect=True, idempotent=idempotent)}


def test_idempotent_write_tool_is_retried():
    store = Store()
    r = execute("add", '{"ticker": "NVDA"}', faulty("503x1", write_tool(store, True)), retry=FAST, guard=allow_all)
    assert r["error_kind"] == "none" and len(r["attempts"]) == 2 and store.writes == 1


def test_drop_after_write_direct():
    store = Store()
    reg = faulty("drop_after_write", write_tool(store, False))
    with pytest.raises(ConnectionError):
        reg["add"].fn(WriteArgs(ticker="NVDA"))
    assert store.writes == 1 and store.rows == {"NVDA": 1}       # committed, the caller saw only the error


def test_drop_after_write_not_idempotent_not_retried():
    store = Store()
    r = execute("add", '{"ticker": "NVDA"}', faulty("drop_after_write", write_tool(store, False)), retry=FAST, guard=allow_all)
    assert (r["error_kind"], len(r["attempts"])) == ("exception", 1)
    assert "ConnectionError" in r["result"] and "may or may not have been applied" in r["result"]
    assert store.writes == 1                                     # one write, no duplicate


def test_drop_after_write_idempotent_retry_already_done():
    store = Store()
    r = execute("add", '{"ticker": "NVDA"}', faulty("drop_after_writex1", write_tool(store, True)), retry=FAST, guard=allow_all)
    assert r["error_kind"] == "none" and "ConnectionError" in r["attempts"][0]["error"]
    assert json.loads(r["result"]) == {"status": "already_done", "id": 1}
    assert store.writes == 1


def test_drop_after_write_ignored_for_read_tools():
    reg = faulty("drop_after_write")
    assert "faults" not in reg["echo"].meta
    assert execute("echo", ARGS, reg)["error_kind"] == "none"


# ---------------------------------------------------------------- schema

def test_schema_fault_caught_by_output_validation():
    r = execute("echo", ARGS, faulty("schema"), retry=FAST)
    assert (r["status"], r["error_kind"]) == ("error", "schema")
    assert len(r["attempts"]) == 1                               # not transient: no retry
    detail = {(e["loc"][0], e["type"]) for e in r["error_detail"]}
    assert detail == {("label", "missing"), ("text", "missing"), ("content", "extra_forbidden")}
    assert r["result"].startswith("ERROR: schema_error: echo returned data in an unexpected format")
    assert "None" not in r["result"]


def test_schema_fault_on_search_docs_shape():
    from agent.search_tool import SearchArgs, SearchResult, brief_hits

    good = {"query_en": "nvidia revenue", "filters": {}, "note": None, "hits": [
        {"label": "S1", "doc_id": "d", "chunk_id": "c", "ticker": "NVDA", "kind": "annual", "period": "2026-01-25",
         "title": "NVIDIA 10-K", "section": "MD&A", "url": None, "text": "Revenue was $X.", "truncated": False}]}
    reg = wrap_registry({"search_docs": make_tool(SearchArgs, SearchResult, lambda a: good, brief=brief_hits)},
                        "schema:search_docs")
    r = execute("search_docs", '{"query_en": "nvidia revenue"}', reg)
    assert r["error_kind"] == "schema"
    locs = {tuple(e["loc"]) for e in r["error_detail"]}
    assert ("hits", "0", "text") in locs and ("hits", "0", "content") in locs and ("hits", "0", "label") in locs


def test_change_format_fallback_renames_a_key():
    assert change_format({"status": "ok", "id": 1}) == {"status_v2": "ok", "id": 1}


# ---------------------------------------------------------------- the request deadline

def test_retries_respect_the_deadline():
    t0 = time.perf_counter()
    r = execute("echo", ARGS, faulty("503"), retry={"max_attempts": 10, "backoff_base_s": 0.2, "backoff_max_s": 5},
                deadline=t0 + 0.5)
    took = time.perf_counter() - t0
    assert took < 0.5                                            # 0.2 + 0.4 would pass the deadline: not slept
    assert r["error_kind"] == "unavailable"
    assert [a["sleep_s"] for a in r["attempts"]] == [0.2, "no time left"]


def test_timeout_cut_by_the_deadline_is_a_timeout():
    t0 = time.perf_counter()
    r = execute("echo", ARGS, faulty("timeout", hang_s=2), timeout=5, retry=FAST, deadline=t0 + 0.2)
    assert time.perf_counter() - t0 < 1.0
    assert r["error_kind"] == "timeout" and "whole request ran out" in r["result"] and len(r["attempts"]) == 1


# ---------------------------------------------------------------- through the loop

def test_loop_503_honest_answer(limits):
    llm = FakeLLM([tool_reply(call("echo", ARGS)),
                   text_reply("Сервис поиска сейчас недоступен, ответить не могу. Попробуйте позже.")])
    t = run_agent(llm, "question?", faulty("503"), [{"type": "function"}], "system", limits, retry=FAST)
    c = t["tool_calls"][0]
    assert c["error_kind"] == "unavailable" and len(c["attempts"]) == 3
    assert llm.calls[1]["messages"][-1]["content"].startswith("ERROR: unavailable")
    assert t["faults"] == {"echo": ["503"]} and t["unverified_numbers"] == []
    out = show(t)
    assert "attempt 1: ServiceUnavailable: 503 Service Unavailable" in out and "sleep 0.01 s" in out
    assert "FAULTS: echo: 503" in out and "unverified numbers: none" in out


def test_loop_flags_a_made_up_number(limits):
    llm = FakeLLM([tool_reply(call("echo", ARGS)), text_reply("Выручка составила $130,5 млрд.")])
    t = run_agent(llm, "question?", faulty("503"), [{"type": "function"}], "system", limits, retry=FAST)
    assert t["unverified_numbers"] == ["130,5 млрд"]


# ---------------------------------------------------------------- async tools (HW4 A4): faults wrap afn too

@pytest.mark.anyio
async def test_async_hang_and_503():
    """faults.wrap wraps both fn and meta["afn"]: for afn a hang is asyncio.sleep (the loop keeps running, the
    loop's run_tool timeout fires), a 503 raises the same ServiceUnavailable as for fn."""
    import asyncio

    from agent.loop import ToolTimeout, run_tool

    ran = []

    async def aecho(a):
        ran.append(a.word)
        return echo(a)

    def async_reg():
        return {"echo": make_tool(EchoArgs, EchoOut, echo, afn=aecho, mcp=True)}

    # hang: awaited, not blocking the event loop
    hung = wrap_registry(async_reg(), "timeoutx1", hang_s=2)["echo"]
    assert inspect.iscoroutinefunction(hung.meta["afn"]) and hung.meta["faults"] == ["timeoutx1"]
    ticks, stop = [], asyncio.Event()

    async def ticker():
        while not stop.is_set():
            ticks.append(1)
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    t0 = time.perf_counter()
    try:
        with pytest.raises(ToolTimeout):
            await run_tool(hung, EchoArgs(word="hi"), timeout=0.2)
    finally:
        stop.set()
        await tick_task
    assert time.perf_counter() - t0 < 1.0                      # cut by the tool timeout, not the 2 s hang
    assert len(ticks) >= 5                                     # the loop was not blocked (no time.sleep)
    assert ran == []                                           # the hang fired instead of the tool
    assert await hung.meta["afn"](EchoArgs(word="ok")) == {"label": "E1", "text": "ok"}   # x1: then it works
    assert ran == ["ok"]

    # 503: the same error for afn and fn
    down = wrap_registry(async_reg(), "503")["echo"]
    with pytest.raises(ServiceUnavailable, match="503"):
        await down.meta["afn"](EchoArgs(word="hi"))
    with pytest.raises(ServiceUnavailable, match="503"):
        down.fn(EchoArgs(word="hi"))
    assert ran == ["ok"]                                       # neither reached the tool
