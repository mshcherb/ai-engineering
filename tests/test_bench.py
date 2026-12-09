"""HW4 3c C3: the pure parts of the benchmark driver (scripts/bench.py). No network, no Docker, no model.

The query set, the nearest-rank percentile (p99 with n and max, plan §2.11), the SSE parsing of ttft_event /
ttft_token, the per-request stage breakdown from trace spans by trace_id, the summary (buckets, cost, errors) and
its PII masking, and the client-side rate pacing."""
import json
import re

import pytest

from scripts import bench

EMAIL = "ivan.petrenko@example.com"


# --- the query set -----------------------------------------------------------------------------------------------

def test_query_file_valid():
    qs = bench.load_queries()
    assert len(qs) == 24
    assert len({q.id for q in qs}) == 24
    assert len({q.question.casefold().strip() for q in qs}) == 24
    counts = {k: sum(q.kind == k for q in qs) for k in bench.KINDS}
    assert counts == {"sec": 10, "mcp": 6, "no_tool": 4, "out_of_corpus": 4}


def test_queries_have_no_side_effects_pii_or_injection():
    from guardrails.injection import detect as inj_detect
    from guardrails.pii import contains_pii
    for q in bench.load_queries():
        assert not bench.SIDE_EFFECT.search(q.question), q.id
        assert not contains_pii(q.question), q.id
        assert not inj_detect(q.question), q.id


@pytest.mark.parametrize("text", ["Добавь MU в мой watchlist", "add NVDA to my watch list", "Запомни: я слежу за банками",
                                  "Додай TSLA до вотчліста", "удали AAPL из списка"])
def test_side_effect_regex_catches_write_verbs(text):
    assert bench.SIDE_EFFECT.search(text)


def test_load_queries_rejects_bad_files(tmp_path):
    good = [json.loads(line) for line in bench.QUERIES_PATH.read_text(encoding="utf-8").splitlines()]
    cases = {
        "dup_id": good[:-1] + [{**good[-1], "id": good[0]["id"]}],
        "kind_counts": good[:-1] + [{**good[-1], "kind": "sec"}],
        "extra_field": good[:-1] + [{**good[-1], "lang": "ru"}],
        "side_effect": good[:-1] + [{**good[-1], "question": "Добавь Intel в watchlist"}],
        "short": good[:-1],
    }
    for name, rows in cases.items():
        p = tmp_path / f"{name}.jsonl"
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            bench.load_queries(p)


# --- percentiles -------------------------------------------------------------------------------------------------

def test_percentiles_nearest_rank_with_n_and_max():
    vals = list(range(1, 101))                       # 1..100
    s = bench.percentiles(vals)
    assert s == {"n": 100, "p50": 50, "p99": 99, "max": 100, "min": 1, "mean": 50.5}


def test_p99_is_max_for_small_n():
    vals = [float(v) for v in range(72, 0, -1)]      # 72 values, unsorted
    s = bench.percentiles(vals)
    assert s["n"] == 72 and s["p99"] == s["max"] == 72.0 and s["p50"] == 36.0


def test_percentiles_skip_none_and_empty():
    assert bench.percentiles([None, 3.0, None, 1.0]) == {"n": 2, "p50": 1.0, "p99": 3.0, "max": 3.0, "min": 1.0,
                                                       "mean": 2.0}
    assert bench.percentiles([]) == {"n": 0, "p50": None, "p99": None, "max": None, "min": None, "mean": None}


# --- SSE ---------------------------------------------------------------------------------------------------------

CANNED = [
    (12.0, "event: meta"),
    (12.1, 'data: {"trace_id": "t1", "session_id": "s1", "cache": "bypass"}'),
    (12.2, ""),
    (900.0, "event: step"),
    (900.0, 'data: {"type": "tool", "name": "search_docs"}'),
    (900.1, ""),
    (2500.0, "event: token"),
    (2500.0, 'data: {"text": "Выручка "}'),
    (2500.0, ""),
    (2501.0, "event: token"),
    (2501.0, 'data: {"text": "$50.2 млрд [S1]."}'),
    (2501.0, ""),
    (2502.0, "event: done"),
    (2502.0, 'data: {"answer": "Выручка $50.2 млрд [S1].", "trace_id": "t1", "stop": null, "fallback": null}'),
    (2502.0, ""),
]


def test_parse_sse_events_with_arrival_times():
    events = bench.parse_sse(CANNED)
    assert [e["event"] for e in events] == ["meta", "step", "token", "token", "done"]
    assert events[0]["t_ms"] == 12.1 and events[0]["data"]["trace_id"] == "t1"
    assert events[2]["t_ms"] == 2500.0


def test_sse_timings_ttft_event_and_token():
    t = bench.sse_timings(bench.parse_sse(CANNED))
    assert t["ttft_event_ms"] == 12.1
    assert t["ttft_token_ms"] == 2500.0
    assert t["n_tokens"] == 2 and t["n_steps"] == 1
    assert t["answer"] == "Выручка $50.2 млрд [S1]."
    assert t["trace_id"] == "t1" and t["done"]["trace_id"] == "t1" and t["error"] is None


def test_sse_timings_error_stream():
    lines = [(5.0, "event: meta"), (5.0, 'data: {"trace_id": "t2", "session_id": "s", "cache": "bypass"}'), (5.0, ""),
             (40.0, "event: error"), (40.0, 'data: {"error": "model_unavailable", "message": "x", "retry_after": 30}'),
             (40.0, "")]
    t = bench.sse_timings(bench.parse_sse(lines))
    assert t["ttft_event_ms"] == 5.0 and t["ttft_token_ms"] is None
    assert t["error"] == "model_unavailable" and t["done"] is None


def test_parse_sse_last_event_without_blank_line():
    events = bench.parse_sse([(1.0, "event: done"), (2.0, 'data: {"answer": "ok"}')])
    assert events == [{"event": "done", "data": {"answer": "ok"}, "t_ms": 2.0}]


# --- stages from trace spans -------------------------------------------------------------------------------------

def span(tid, stage, ms, **attrs):
    return json.dumps({"ts": 1.0, "trace_id": tid, "span_id": "x", "parent_id": "p", "name": stage, "stage": stage,
                       "start": 0.0, "duration_ms": ms, "status": "ok", "attrs": attrs})


TRACE_LINES = [
    span("a", "auth", 0.1),
    span("a", "model", 1500.0, run="gpt4o_mini_t0", tokens_in=6237, tokens_out=37, cached_tokens=0,
         usd_config=0.00095775, usd_real=0.00095775, fallback=False),
    span("a", "search.rerank", 1200.0),
    span("a", "tool", 1700.0, name="search_docs", status="ok"),
    span("a", "model", 1400.0, run="gpt4o_mini_t0", tokens_in=8431, tokens_out=39, cached_tokens=6144,
         usd_config=0.00128805, usd_real=0.00082725, fallback=False),
    span("a", "request", 4700.0, stop="answer", answer_kind="answer", cache="bypass", fallback=None),
    span("a", "api", 4701.0, status_code=200),
    span("b", "model", 900.0, run="gpt41_mini_t0_azure", tokens_in=100, tokens_out=10, cached_tokens=0,
         usd_config=0.0001, usd_real=None, fallback=True),
    span("b", "request", 950.0, stop="answer", answer_kind="dont_know", fallback="backup"),
    "not json at all",
    span("zzz", "model", 1.0),
]


def test_read_spans_filters_by_trace_id_and_skips_bad_lines():
    by = bench.read_spans(TRACE_LINES, {"a", "b"})
    assert set(by) == {"a", "b"}
    assert len(by["a"]) == 7 and len(by["b"]) == 2


def test_request_stages_sums_per_stage_and_model_usage():
    r = bench.request_stages(bench.read_spans(TRACE_LINES, {"a"})["a"])
    assert r["stages"]["model"] == 2900.0 and r["stages"]["tool"] == 1700.0
    assert r["stages"]["search.rerank"] == 1200.0
    assert "api" not in r["stages"] and "request" not in r["stages"]
    assert r["server_ms"] == 4700.0
    m = r["model"]
    assert m["calls"] == 2 and m["tokens_in"] == 14668 and m["tokens_out"] == 76 and m["cached_tokens"] == 6144
    assert m["usd_config"] == pytest.approx(0.0022458) and m["usd_real"] == pytest.approx(0.001785)
    assert m["runs"] == ["gpt4o_mini_t0"] and m["fallback"] is False
    assert r["answer_kind"] == "answer" and r["stop"] == "answer"


def test_request_stages_fallback_and_missing_usd_real():
    r = bench.request_stages(bench.read_spans(TRACE_LINES, {"b"})["b"])
    assert r["model"]["usd_real"] is None and r["model"]["fallback"] is True
    assert r["model"]["runs"] == ["gpt41_mini_t0_azure"] and r["answer_kind"] == "dont_know"


# --- summary -----------------------------------------------------------------------------------------------------

def rec(qid, kind, phase, e2e, ttft_tok, status=200, usd_real=0.001, usd_config=0.002, fallback=False, error=None,
        answer="ok", stages=None):
    return {"id": qid, "kind": kind, "phase": phase, "http_status": status, "e2e_ms": e2e, "ttft_event_ms": 10.0,
            "ttft_token_ms": ttft_tok, "error": error, "answer": answer, "trace_id": f"{qid}-{phase}",
            "answer_kind": "answer", "stop": "answer",
            "stages": stages or {"model": e2e * 0.6, "tool": e2e * 0.3},
            "model": {"calls": 2, "tokens_in": 1000, "tokens_out": 50, "cached_tokens": 400, "usd_config": usd_config,
                      "usd_real": usd_real, "runs": ["gpt4o_mini_t0"], "fallback": fallback}}


def sample_records():
    out = [rec("sec01", "sec", "cold", 9000.0, 8990.0)]
    for p in ("warm1", "warm2", "warm3"):
        out += [rec("sec01", "sec", p, 4000.0, 3990.0), rec("chat01", "no_tool", p, 2000.0, 1990.0)]
    out += [rec("sec01", "sec", "c10", 6000.0, 5990.0, fallback=True),
            rec("chat01", "no_tool", "c10", 0.0, None, status=429, error="rate_limited", usd_real=None,
                usd_config=0.0, answer=None, stages={})]
    out[-1]["model"] = None
    return out


def test_summarize_buckets_cost_and_errors():
    s = bench.summarize(sample_records(), {"tag": "t", "cold_start": {"ready_ms": 8000.0}})
    assert s["buckets"]["cold"]["e2e_ms"]["n"] == 1
    w = s["buckets"]["warm_c1"]
    assert w["e2e_ms"]["n"] == 6 and w["e2e_ms"]["p50"] == 2000.0 and w["e2e_ms"]["max"] == 4000.0
    assert w["ttft_token_ms"]["p99"] == 3990.0
    c10 = s["buckets"]["c10"]
    assert c10["e2e_ms"]["n"] == 1                   # the 429 is counted as an error, not as a latency
    assert c10["errors"] == {"rate_limited": 1} and c10["http_status"] == {"200": 1, "429": 1}
    assert s["by_kind"]["warm_c1"]["sec"]["e2e_ms"]["n"] == 3
    st = {row["stage"]: row for row in s["stages"]["warm_c1"]}
    assert st["model"]["p50_ms"] == pytest.approx(1200.0) and st["model"]["share_of_e2e"] == pytest.approx(0.6)
    cost = s["cost"]["all"]
    assert cost["requests_with_usage"] == 8
    assert cost["usd_real"]["sum"] == pytest.approx(0.008) and cost["usd_config"]["mean"] == pytest.approx(0.002)
    assert cost["usd_real_per_1000"] == pytest.approx(1.0)
    assert cost["tokens"] == {"in": 8000, "out": 400, "cached": 3200}
    assert s["fallback_count"] == 1 and s["requests"] == 9


def test_summary_and_markdown_are_pii_masked():
    recs = sample_records()
    recs[1]["answer"] = f"write to {EMAIL}"
    recs[2]["error"] = f"failed for {EMAIL}"
    meta = {"tag": "t", "note": f"run by {EMAIL}", "cold_start": {"ready_ms": 1.0}}
    s = bench.summarize(recs, meta)
    md = bench.render_md(s)
    blob = json.dumps(s, ensure_ascii=False)
    assert EMAIL not in blob and EMAIL not in md
    assert "<PII:EMAIL>" in blob
    raw = bench.mask_record(recs[1])
    assert EMAIL not in json.dumps(raw, ensure_ascii=False)


def test_render_md_has_n_max_and_cold_start():
    md = bench.render_md(bench.summarize(sample_records(), {"tag": "t", "cold_start": {"ready_ms": 8000.0}}))
    assert re.search(r"\|\s*e2e", md) and "p99" in md and "max" in md and "| n" in md
    assert "8000" in md


# --- pacing ------------------------------------------------------------------------------------------------------

def test_rate_gate_waits_for_next_minute_when_window_is_full():
    gate = bench.RateGate(per_minute=30, margin=2)
    t = 120.0                                         # minute 2, second 0
    for _ in range(28):
        assert gate.delay(t) == 0.0
        gate.take(t)
    d = gate.delay(t + 10.0)
    assert d == pytest.approx(50.0 + bench.RateGate.SLACK_S)
    assert gate.delay(180.0 + bench.RateGate.SLACK_S) == 0.0     # next minute: a fresh window


def test_rate_gate_room():
    gate = bench.RateGate(per_minute=30, margin=2)
    assert gate.room(60.0) == 28
    gate.take(60.0)
    assert gate.room(61.0) == 27 and gate.room(125.0) == 28
