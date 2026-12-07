"""agent.loop.execute: every error_kind, the output-schema contract, texts that say how to fix the call."""
import json
import time

import pytest
from pydantic import BaseModel

from agent.loop import ERROR_KINDS, execute
from agent.tools import make_tool
from conftest import EchoArgs, EchoOut


def test_ok(registry):
    r = execute("echo", '{"word": "hi", "times": 2}', registry)
    assert r["status"] == "ok" and r["error_kind"] == "none" and r["error_detail"] is None
    assert json.loads(r["result"]) == {"label": "E1", "text": "hi hi"}


def test_unknown_tool(registry):
    r = execute("ech0", "{}", registry)
    assert (r["status"], r["error_kind"]) == ("error", "unknown_tool")
    assert "Available tools: echo" in r["result"]


@pytest.mark.parametrize("raw", ['{"word": "hi"', "[1, 2]", '"hi"'])
def test_bad_json(registry, raw):
    r = execute("echo", raw, registry)
    assert (r["status"], r["error_kind"]) == ("error", "bad_json")
    assert "word (required)" in r["result"]                  # says which fields to send


def test_bad_args_missing_and_range(registry):
    r = execute("echo", '{"times": 9}', registry)
    assert (r["status"], r["error_kind"]) == ("error", "bad_args")
    assert "word: required field is missing" in r["result"]
    assert "times: Input should be less than or equal to 3" in r["result"]
    assert "call echo again" in r["result"]
    locs = {tuple(e["loc"]) for e in r["error_detail"]}
    assert locs == {("word",), ("times",)}
    json.dumps(r["error_detail"])                             # JSON-safe for the trace


def test_bad_args_extra_field_lists_allowed(registry):
    r = execute("echo", '{"word": "hi", "colour": "red"}', registry)
    assert r["error_kind"] == "bad_args"
    assert "colour: unknown field, allowed fields: word (required), times" in r["result"]


def test_blocked(registry):
    seen = []

    def guard(name, args):
        seen.append(args)
        return "BLOCKED: needs confirmation"

    r = execute("echo", '{"word": "hi"}', registry, guard=guard)
    assert (r["status"], r["error_kind"], r["result"]) == ("blocked", "blocked", "BLOCKED: needs confirmation")
    assert seen == [{"word": "hi", "times": 1}]                # the guard sees validated args only


def test_guard_not_asked_for_bad_args(registry):
    asked = []
    execute("echo", '{"times": 1}', registry, guard=lambda n, a: asked.append(a))
    assert asked == []


def test_timeout(registry):
    """A tool that is not retried keeps the timeout kind; a retryable one ends as unavailable (test_faults)."""
    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: time.sleep(2) or {"label": "E1", "text": "x"}, safe=False)}
    t0 = time.perf_counter()
    r = execute("echo", '{"word": "hi"}', reg, timeout=0.2)
    assert time.perf_counter() - t0 < 1.5
    assert (r["status"], r["error_kind"]) == ("error", "timeout")


def test_no_time_left_tool_not_started():
    ran = []
    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: ran.append(1) or {"label": "E1", "text": "x"})}
    r = execute("echo", '{"word": "hi"}', reg, timeout=0)
    assert r["error_kind"] == "timeout" and ran == []


def test_exception(registry):
    def boom(a):
        raise ValueError("bad page token")              # not transient: no retry (transient ones: test_faults)

    reg = {"echo": make_tool(EchoArgs, EchoOut, boom)}
    r = execute("echo", '{"word": "hi"}', reg, retry={"max_attempts": 3})
    assert (r["status"], r["error_kind"]) == ("error", "exception")
    assert "ValueError: bad page token" in r["result"]
    assert len(r["attempts"]) == 1


@pytest.mark.parametrize("bad, loc", [
    ({"label": "E1", "txt": "renamed"}, "text"),            # a field renamed: missing + extra
    ({"label": "E1"}, "text"),                               # a field gone
    ({"label": "E1", "text": None}, "text"),                 # a silent None
    (["not", "a", "dict"], None),
])
def test_output_schema_mismatch(bad, loc):
    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: bad)}
    r = execute("echo", '{"word": "hi"}', reg)
    assert (r["status"], r["error_kind"]) == ("error", "schema")
    assert r["result"].startswith("ERROR: schema_error: echo returned data in an unexpected format")
    assert "Do not repeat the call" in r["result"]
    assert "temporarily unavailable" in r["result"] and "do NOT tell the user the documents do not contain" in r["result"]
    assert r["error_detail"]
    if loc:
        assert loc in {e["loc"][0] for e in r["error_detail"]}
    assert "None" not in r["result"].split("(")[0]


def test_output_model_instance_is_revalidated():
    class Other(BaseModel):
        label: str

    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: Other(label="E1"))}
    assert execute("echo", '{"word": "hi"}', reg)["error_kind"] == "schema"


def test_search_docs_output_goes_through_execute():
    """search_docs returns a plain dict; its contract SearchResult is checked in execute, in one place."""
    from agent.search_tool import SearchArgs, SearchResult, brief_hits

    good = {"query_en": "nvidia revenue", "filters": {}, "note": None, "hits": [
        {"label": "S1", "doc_id": "d", "chunk_id": "c", "ticker": "NVDA", "kind": "annual", "period": "2026-01-25",
         "title": "NVIDIA 10-K", "section": "MD&A", "url": None, "text": "Revenue was $X.", "truncated": False}]}
    broken = json.loads(json.dumps(good))
    broken["hits"][0]["heading"] = broken["hits"][0].pop("title")
    for data, kind in ((good, "none"), (broken, "schema")):
        reg = {"search_docs": make_tool(SearchArgs, SearchResult, lambda a, d=data: d, brief=brief_hits)}
        r = execute("search_docs", '{"query_en": "nvidia revenue"}', reg)
        assert r["error_kind"] == kind
    assert brief_hits(good, 0) == ["[S1] NVDA annual 2026-01-25: NVIDIA 10-K / MD&A"]


def test_error_kinds_are_listed():
    assert set(ERROR_KINDS) == {"none", "unknown_tool", "bad_json", "bad_args", "missing_param", "blocked", "repeat",
                                "timeout", "unavailable", "exception", "schema", "forbidden", "not_found"}
