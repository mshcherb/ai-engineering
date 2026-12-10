"""make bench TAG=<tag> (HW4 3c C3, plan §2.11, §3c C3): latency, TTFT and cost of the running API over SSE.

Runs inside the `worker` container (python scripts/bench.py --tag <tag> ...) against http://api:8000, because the
Makefile restarts the `api` container first (which would kill a driver running inside it):
  0. (Makefile, on the host) `docker compose restart api`, then poll /readyz until 200; the restart and readiness
     times are passed in as --restart-ms / --ready-ms (the api's own cold start: imports, MCP server, index, reranker);
  1. cold: the first query alone, the first request the fresh api process serves;
  2. warm_c1: PASSES passes over all queries of bench/queries.jsonl, concurrency 1;
  3. c10: one pass over all queries with concurrency 10.
Every request: POST /v1/ask/stream {"question", "no_cache": true} (a new session each time, the response cache neither
read nor written). Measured on the client, from just before the request is sent: ttft_event_ms = the first SSE `meta`
event, ttft_token_ms = the first `event: token` of the (checked) final text, e2e_ms = the end of the stream (plan §2.11).
Afterwards the spans of every request are read from logs/trace.jsonl (the bind mount) by trace_id: the time per stage
(model, tool, search.*, guardrails, ...) and the model usage (tokens in / out / cached, usd_config, usd_real, run,
fallback).

Rate limit: api.rate_limit.per_minute is a fixed window per API key and wall-clock minute (api/limits.py). The driver
paces itself on the client (RateGate: at most per_minute - MARGIN requests per minute); a wait happens BEFORE the
request's clock starts, so it adds no latency to any measured request (the total pacing wait is reported). Before the
c10 pass it waits for a fresh minute when the current one has no room for the whole pass, so the pass is not split.

Output (bench/results/<tag>/): summary.json and summary.md (committed) and raw.jsonl (one line per request,
gitignored). Every text goes through guardrails.pii.mask_obj before it is written. The API key (first entry of
API_KEYS, env) is never printed or written.
Percentiles are nearest-rank: with n requests, p99 is the ceil(0.99 n)-th smallest value, i.e. the max for n <= 100;
so every p99 is reported with n and max.
"""
import argparse
import asyncio
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pydantic import BaseModel, ConfigDict, Field  # noqa: E402

from guardrails.pii import mask_obj, mask_text  # noqa: E402

QUERIES_PATH = ROOT / "bench" / "queries.jsonl"
RESULTS = ROOT / "bench" / "results"
TRACE_PATH = ROOT / "logs" / "trace.jsonl"
KINDS = {"sec": 10, "mcp": 6, "no_tool": 4, "out_of_corpus": 4}
PASSES = 3
CONCURRENCY = 10
MARGIN = 2                     # requests per minute left unused below api.rate_limit.per_minute
ABORT_AFTER_FAILURES = 5       # consecutive failed requests -> stop the run (no money spent on a broken stack)
TRACE_SETTLE_S = 2.0           # wait before reading logs/trace.jsonl (the api writes the request span at the end)
REQUEST_TIMEOUT_S = 120.0
ANSWER_CHARS = 300             # raw.jsonl keeps this much of each answer (masked)
NOT_STAGES = {"api", "request"}            # totals, not stages
PHASE_BUCKET = {"cold": "cold", "warm1": "warm_c1", "warm2": "warm_c1", "warm3": "warm_c1", "c10": "c10"}
BUCKETS = ("cold", "warm_c1", "c10")

# side effects (watchlist writes, memory writes, deletes) in en / ru / uk: none may be in the benchmark
SIDE_EFFECT = re.compile(r"watch\s*-?\s*list|вотчл[иі]ст|добав|дода[йтв]|\badd\b|запомни|запам['’]?ята|remember"
                         r"|удали|видали|\bdelete\b|\bremove\b", re.IGNORECASE)


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9_]{1,32}$")
    kind: Literal["sec", "mcp", "no_tool", "out_of_corpus"]
    question: str = Field(min_length=3, max_length=500)


def load_queries(path: Path = QUERIES_PATH) -> list[Query]:
    """bench/queries.jsonl -> the queries; ValueError when the set is not what the plan fixes (24 distinct queries,
    kinds 10 / 6 / 4 / 4, unique ids, no side-effect verbs)."""
    lines = [line for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    qs = [Query.model_validate_json(line) for line in lines]
    ids = [q.id for q in qs]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate query ids: {sorted(i for i, n in Counter(ids).items() if n > 1)}")
    if len({q.question.casefold().strip() for q in qs}) != len(qs):
        raise ValueError("duplicate questions")
    counts = {k: sum(q.kind == k for q in qs) for k in KINDS}
    if counts != KINDS or len(qs) != sum(KINDS.values()):
        raise ValueError(f"kind counts {counts}, expected {KINDS}")
    bad = [q.id for q in qs if SIDE_EFFECT.search(q.question)]
    if bad:
        raise ValueError(f"queries with side-effect verbs: {bad}")
    return qs


# --- statistics --------------------------------------------------------------------------------------------------

def percentile(sorted_vals: list, q: float):
    """Nearest-rank percentile of an ascending list (q in (0, 1]): the ceil(q * n)-th smallest value."""
    n = len(sorted_vals)
    rank = math.ceil(round(q * n, 9))
    return sorted_vals[min(n, max(1, rank)) - 1]


def percentiles(values) -> dict:
    """{n, p50, p99, max, min, mean} of the values that are not None (nearest-rank; all None when n == 0)."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"n": 0, "p50": None, "p99": None, "max": None, "min": None, "mean": None}
    return {"n": len(vals), "p50": percentile(vals, 0.50), "p99": percentile(vals, 0.99), "max": vals[-1],
            "min": vals[0], "mean": round(sum(vals) / len(vals), 3)}


# --- SSE ---------------------------------------------------------------------------------------------------------

def parse_sse(lines) -> list[dict]:
    """(t_ms, line) pairs of an SSE body -> [{event, data, t_ms}]; t_ms = arrival of the event's (last) data line.
    data is JSON-decoded when it can be."""
    events, name, data, t = [], None, [], None

    def flush():
        if name is None and not data:
            return
        raw = "\n".join(data)
        try:
            value = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            value = raw
        events.append({"event": name or "message", "data": value, "t_ms": t})

    for t_ms, line in lines:
        line = line.rstrip("\r\n")
        if line == "":
            flush()
            name, data, t = None, [], None
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            name = line[6:].strip()
            t = t_ms if t is None else t
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
            t = t_ms
    flush()
    return events


def sse_timings(events: list[dict]) -> dict:
    """ttft_event_ms (first meta), ttft_token_ms (first token), the answer, done / error, counts."""
    first = {}
    for e in events:
        first.setdefault(e["event"], e)
    tokens = [e for e in events if e["event"] == "token"]
    done = first.get("done", {}).get("data")
    err = first.get("error", {}).get("data")
    meta = first.get("meta", {}).get("data") or {}
    answer = done.get("answer") if isinstance(done, dict) else None
    if answer is None and tokens:
        answer = "".join((e["data"] or {}).get("text", "") for e in tokens if isinstance(e["data"], dict))
    return {"ttft_event_ms": first.get("meta", {}).get("t_ms"), "ttft_token_ms": first.get("token", {}).get("t_ms"),
            "n_tokens": len(tokens), "n_steps": sum(e["event"] == "step" for e in events), "answer": answer,
            "done": done if isinstance(done, dict) else None,
            "error": (err.get("error") if isinstance(err, dict) else ("sse_error" if err is not None else None)),
            "trace_id": meta.get("trace_id") if isinstance(meta, dict) else None}


# --- trace spans -------------------------------------------------------------------------------------------------

def read_spans(lines, trace_ids: set) -> dict[str, list[dict]]:
    """The spans of the given traces from trace.jsonl lines (bad lines skipped)."""
    out: dict[str, list[dict]] = {}
    for line in lines:
        try:
            s = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(s, dict) and s.get("trace_id") in trace_ids:
            out.setdefault(s["trace_id"], []).append(s)
    return out


def request_stages(spans: list[dict]) -> dict:
    """One request's spans -> {stages: {stage: total ms}, stage_counts, model usage, server_ms, request fields}.
    Stages nest (search.* and guardrail.document run inside `tool`), so they do not add up to the request."""
    stages: dict[str, float] = {}
    counts: Counter = Counter()
    model = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cached_tokens": 0, "usd_config": 0.0, "usd_real": None,
             "usd_real_missing": 0, "runs": [], "fallback": False, "errors": 0}
    req: dict = {}
    for s in spans:
        stage = s.get("stage") or s.get("name")
        attrs = s.get("attrs") or {}
        if stage == "request":
            req = {"server_ms": s.get("duration_ms"), **attrs}
            continue
        if stage in NOT_STAGES:
            continue
        stages[stage] = round(stages.get(stage, 0.0) + float(s.get("duration_ms") or 0.0), 3)
        counts[stage] += 1
        if stage == "model":
            model["calls"] += 1
            if s.get("status") != "ok":
                model["errors"] += 1
            for k in ("tokens_in", "tokens_out", "cached_tokens"):
                model[k] += int(attrs.get(k) or 0)
            model["usd_config"] += float(attrs.get("usd_config") or 0.0)
            if attrs.get("usd_real") is not None:
                model["usd_real"] = (model["usd_real"] or 0.0) + float(attrs["usd_real"])
            elif attrs.get("tokens_in"):
                model["usd_real_missing"] += 1
            run = attrs.get("run")
            if run and run not in model["runs"]:
                model["runs"].append(run)
            model["fallback"] = model["fallback"] or bool(attrs.get("fallback"))
    return {"stages": stages, "stage_counts": dict(counts), "model": model, "server_ms": req.get("server_ms"),
            "stop": req.get("stop"), "answer_kind": req.get("answer_kind"), "cache": req.get("cache"),
            "request_fallback": req.get("fallback"), "server_ttft_event_ms": req.get("ttft_event_ms"),
            "server_ttft_token_ms": req.get("ttft_token_ms")}


# --- summary -----------------------------------------------------------------------------------------------------

def ok(r: dict) -> bool:
    return r.get("http_status") == 200 and not r.get("error")


def latency(recs: list[dict]) -> dict:
    good = [r for r in recs if ok(r)]
    return {k: percentiles(r.get(k) for r in good)
            for k in ("ttft_event_ms", "ttft_token_ms", "e2e_ms", "server_ms")}


def bucket_summary(recs: list[dict]) -> dict:
    return {"requests": len(recs), "ok": sum(ok(r) for r in recs),
            "http_status": dict(Counter(str(r.get("http_status")) for r in recs)),
            "errors": dict(Counter(r["error"] for r in recs if r.get("error"))),
            "answer_kind": dict(Counter(str(r.get("answer_kind")) for r in recs if ok(r))),
            "stop": dict(Counter(str(r.get("stop")) for r in recs if ok(r))),
            "fallback": sum(bool((r.get("model") or {}).get("fallback")) for r in recs),
            **latency(recs)}


def stage_rows(recs: list[dict]) -> list[dict]:
    """Per stage over the ok requests: n (requests with the stage), p50 / max / mean of the per-request total, and
    share_of_e2e = sum of the stage / sum of client e2e (nested stages overlap their parent)."""
    good = [r for r in recs if ok(r)]
    e2e_sum = sum(r.get("e2e_ms") or 0.0 for r in good)
    names = sorted({s for r in good for s in (r.get("stages") or {})})
    rows = []
    for name in names:
        vals = [r["stages"][name] for r in good if name in (r.get("stages") or {})]
        p = percentiles(vals)
        rows.append({"stage": name, "n": p["n"], "p50_ms": p["p50"], "max_ms": p["max"], "mean_ms": p["mean"],
                     "share_of_e2e": round(sum(vals) / e2e_sum, 4) if e2e_sum else None})
    return sorted(rows, key=lambda row: -(row["share_of_e2e"] or 0.0))


def cost(recs: list[dict]) -> dict:
    used = [r for r in recs if r.get("model")]
    real = [r["model"]["usd_real"] for r in used if r["model"].get("usd_real") is not None]
    conf = [float(r["model"].get("usd_config") or 0.0) for r in used]
    n = len(used)
    mean_real = sum(real) / len(real) if real else None
    return {"requests_with_usage": n,
            "usd_real": {"n": len(real), "sum": round(sum(real), 8), "mean": round(mean_real, 8) if real else None,
                         "missing": n - len(real)},
            "usd_config": {"n": n, "sum": round(sum(conf), 8), "mean": round(sum(conf) / n, 8) if n else None},
            "usd_real_per_1000": round(mean_real * 1000, 4) if real else None,
            "usd_config_per_1000": round(sum(conf) / n * 1000, 4) if n else None,
            "tokens": {"in": sum(r["model"].get("tokens_in") or 0 for r in used),
                       "out": sum(r["model"].get("tokens_out") or 0 for r in used),
                       "cached": sum(r["model"].get("cached_tokens") or 0 for r in used)},
            "model_calls": sum(r["model"].get("calls") or 0 for r in used),
            "runs": dict(Counter(run for r in used for run in r["model"].get("runs") or []))}


def summarize(records: list[dict], meta: dict) -> dict:
    """The run's summary (PII-masked): per bucket (cold / warm_c1 / c10) latencies with n, max, statuses and errors;
    per kind; stage breakdown; cost (real and config $, tokens incl. cached); fallback count. The records are
    masked first too: their texts become dict keys (error / stop counters) that mask_obj does not touch."""
    records = [mask_record(r) for r in records]
    by_bucket = {b: [r for r in records if PHASE_BUCKET.get(r.get("phase")) == b] for b in BUCKETS}
    out = {**meta, "requests": len(records),
           "percentile_method": "nearest-rank; p99 = max when n <= 100, so n and max are given with every p99",
           "buckets": {b: bucket_summary(rs) for b, rs in by_bucket.items()},
           "by_kind": {b: {k: {"requests": sum(r["kind"] == k for r in by_bucket[b]),
                               **latency([r for r in by_bucket[b] if r["kind"] == k])} for k in KINDS}
                       for b in ("warm_c1", "c10")},
           "stages": {b: stage_rows(by_bucket[b]) for b in BUCKETS},
           "cost": {"all": cost(records), **{b: cost(rs) for b, rs in by_bucket.items()}},
           "fallback_count": sum(bool((r.get("model") or {}).get("fallback")) for r in records),
           "trace_missing": sum(1 for r in records if r.get("trace_id") and r.get("model") is None
                                and r.get("http_status") == 200)}
    return mask_obj(out)


def fmt(v, digits: int = 0) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def render_md(s: dict) -> str:
    """summary.md from the summary dict (masked again as a whole)."""
    cs = s.get("cold_start") or {}
    L = [f"# Benchmark `{s.get('tag')}`", "",
         f"Date (UTC): {s.get('date', '—')}; git {s.get('git_sha', '—')}; runs: {s.get('runs', '—')}; "
         f"prompt {s.get('prompt_version', '—')}, tools {s.get('tools_version', '—')}, mcp tools "
         f"{s.get('mcp_tools_version', '—')}, search format {s.get('search_format', '—')}.",
         f"Endpoint `POST /v1/ask/stream`, `no_cache=true`, a new session per request; queries "
         f"{s.get('queries', '—')} ({s.get('query_kinds', '—')}); warm passes {s.get('passes', '—')} at concurrency 1, "
         f"one pass at concurrency {s.get('concurrency', '—')}.",
         f"Percentiles: {s.get('percentile_method')}. Times in ms, measured by the client (in the worker container).",
         "", "## Cold start", "",
         "| what | ms |", "|---|---|",
         f"| `docker compose restart api` (stop + start) | {fmt(cs.get('restart_ms'))} |",
         f"| restart returned -> `/readyz` 200 | {fmt(cs.get('ready_ms'))} |",
         f"| ready -> first request sent | {fmt(cs.get('ready_to_first_request_ms'))} |"]
    cold = (s.get("buckets") or {}).get("cold") or {}
    for k in ("ttft_event_ms", "ttft_token_ms", "e2e_ms"):
        L.append(f"| first request: {k} | {fmt((cold.get(k) or {}).get('max'))} |")
    L += ["", "## Latency per bucket", "",
          "| bucket | metric | n | p50 | p99 | max | mean |", "|---|---|---|---|---|---|---|"]
    for b in BUCKETS:
        bs = (s.get("buckets") or {}).get(b) or {}
        for k in ("ttft_event_ms", "ttft_token_ms", "e2e_ms", "server_ms"):
            p = bs.get(k) or {}
            L.append(f"| {b} | {k.removesuffix('_ms')} | {fmt(p.get('n'))} | {fmt(p.get('p50'))} | "
                     f"{fmt(p.get('p99'))} | {fmt(p.get('max'))} | {fmt(p.get('mean'))} |")
    L += ["", "## Per kind (e2e and ttft_token)", "",
          "| bucket | kind | n | e2e p50 | e2e p99 | e2e max | ttft_token p50 | ttft_token max |",
          "|---|---|---|---|---|---|---|---|"]
    for b, kinds in (s.get("by_kind") or {}).items():
        for k, v in kinds.items():
            e, t = v.get("e2e_ms") or {}, v.get("ttft_token_ms") or {}
            L.append(f"| {b} | {k} | {fmt(e.get('n'))} | {fmt(e.get('p50'))} | {fmt(e.get('p99'))} | "
                     f"{fmt(e.get('max'))} | {fmt(t.get('p50'))} | {fmt(t.get('max'))} |")
    for b in ("warm_c1", "c10"):
        L += ["", f"## Stages ({b})", "",
              "Per-request total of each stage over the ok requests; `n` = requests with the stage. Stages nest "
              "(`search.*` and `guardrail.document` run inside `tool`), so the shares do not add up to 100 %.", "",
              "| stage | n | p50 | max | mean | share of e2e |", "|---|---|---|---|---|---|"]
        for row in (s.get("stages") or {}).get(b) or []:
            share = row.get("share_of_e2e")
            L.append(f"| {row['stage']} | {row['n']} | {fmt(row['p50_ms'])} | {fmt(row['max_ms'])} | "
                     f"{fmt(row['mean_ms'])} | {fmt(share * 100 if share is not None else None, 1)} % |")
    L += ["", "## Cost and tokens", "",
          "| bucket | requests | usd_real sum | usd_real mean | usd_config sum | usd_config mean | $ real / 1000 | "
          "$ config / 1000 | tokens in | out | cached | usd_real missing |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for b in ("all", *BUCKETS):
        c = (s.get("cost") or {}).get(b) or {}
        r, cf, t = c.get("usd_real") or {}, c.get("usd_config") or {}, c.get("tokens") or {}
        L.append(f"| {b} | {fmt(c.get('requests_with_usage'))} | {fmt(r.get('sum'), 6)} | {fmt(r.get('mean'), 6)} | "
                 f"{fmt(cf.get('sum'), 6)} | {fmt(cf.get('mean'), 6)} | {fmt(c.get('usd_real_per_1000'), 3)} | "
                 f"{fmt(c.get('usd_config_per_1000'), 3)} | {fmt(t.get('in'))} | {fmt(t.get('out'))} | "
                 f"{fmt(t.get('cached'))} | {fmt(r.get('missing'))} |")
    L += ["", "## Statuses and errors", "",
          "| bucket | requests | ok | http status | errors | answer kind | stop | fallback |",
          "|---|---|---|---|---|---|---|---|"]
    for b in BUCKETS:
        bs = (s.get("buckets") or {}).get(b) or {}
        L.append(f"| {b} | {fmt(bs.get('requests'))} | {fmt(bs.get('ok'))} | {bs.get('http_status')} | "
                 f"{bs.get('errors') or '—'} | {bs.get('answer_kind')} | {bs.get('stop')} | {fmt(bs.get('fallback'))} |")
    p = s.get("pacing") or {}
    L += ["", f"Fallback to the backup run: {s.get('fallback_count')} request(s). Requests without trace spans: "
              f"{s.get('trace_missing')}.",
          f"Pacing: at most {p.get('per_minute_used', '—')} requests per minute (api.rate_limit.per_minute "
          f"{p.get('per_minute', '—')}); waited {fmt(p.get('waited_s'), 1)} s in {fmt(p.get('waits'))} wait(s), "
          "always before a request's clock started (no latency added)."]
    if s.get("aborted"):
        L += ["", f"**Aborted:** {s['aborted']}"]
    return mask_text("\n".join(L) + "\n")


def mask_record(r: dict) -> dict:
    return mask_obj(r)


# --- pacing ------------------------------------------------------------------------------------------------------

class RateGate:
    """Client-side pacing under the API's fixed per-minute window: at most per_minute - margin requests per wall-clock
    minute (epoch // 60, the same window as api/limits.py)."""
    SLACK_S = 0.5               # past the minute boundary, against a small clock skew

    def __init__(self, per_minute: int, margin: int = MARGIN):
        self.limit = max(1, per_minute - margin)
        self.counts: Counter = Counter()

    def room(self, now: float) -> int:
        return self.limit - self.counts[int(now // 60)]

    def delay(self, now: float) -> float:
        """Seconds to wait before a request may be sent at `now` (0: send now)."""
        if self.room(now) > 0:
            return 0.0
        return (int(now // 60) + 1) * 60 - now + self.SLACK_S

    def take(self, now: float) -> None:
        self.counts[int(now // 60)] += 1


# --- the driver (network; not unit-tested) ------------------------------------------------------------------------

class Driver:
    def __init__(self, base_url: str, api_key: str, per_minute: int):
        import httpx
        self.httpx = httpx
        self.url = base_url.rstrip("/") + "/v1/ask/stream"
        self.headers = {"X-API-Key": api_key}
        self.gate = RateGate(per_minute)
        self.lock = asyncio.Lock()
        self.waited_s, self.waits = 0.0, 0
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=10.0))
        self.failures = 0

    async def pace(self) -> None:
        async with self.lock:
            while (d := self.gate.delay(time.time())) > 0:
                self.waits += 1
                self.waited_s += d
                await asyncio.sleep(d)
            self.gate.take(time.time())

    async def wait_fresh_minute(self, need: int) -> None:
        """Before a burst: wait for the next minute when this one has no room for `need` requests."""
        async with self.lock:
            now = time.time()
            if self.gate.room(now) < need:
                d = (int(now // 60) + 1) * 60 - now + RateGate.SLACK_S
                self.waits += 1
                self.waited_s += d
                await asyncio.sleep(d)

    async def one(self, q: Query, phase: str) -> dict:
        await self.pace()                                  # pacing happens before the clock starts
        rec = {"id": q.id, "kind": q.kind, "phase": phase, "sent_at": time.time(), "http_status": None,
               "ttft_event_ms": None, "ttft_token_ms": None, "e2e_ms": None, "error": None, "trace_id": None}
        t0 = time.perf_counter()
        lines = []
        try:
            async with self.client.stream("POST", self.url, headers=self.headers,
                                          json={"question": q.question, "no_cache": True}) as r:
                rec["http_status"] = r.status_code
                rec["trace_id"] = r.headers.get("X-Trace-Id")
                rec["x_cache"] = r.headers.get("X-Cache")
                if r.status_code != 200:
                    body = await r.aread()
                    try:
                        rec["error"] = json.loads(body).get("error") or f"http_{r.status_code}"
                    except (json.JSONDecodeError, AttributeError):
                        rec["error"] = f"http_{r.status_code}"
                else:
                    async for line in r.aiter_lines():
                        lines.append(((time.perf_counter() - t0) * 1000, line))
            rec["e2e_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        except self.httpx.HTTPError as e:
            rec["error"] = f"client_{type(e).__name__}"
            rec["e2e_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if lines:
            t = sse_timings(parse_sse(lines))
            rec.update({"ttft_event_ms": round(t["ttft_event_ms"], 1) if t["ttft_event_ms"] is not None else None,
                        "ttft_token_ms": round(t["ttft_token_ms"], 1) if t["ttft_token_ms"] is not None else None,
                        "n_tokens": t["n_tokens"], "n_steps": t["n_steps"],
                        "answer": (t["answer"] or "")[:ANSWER_CHARS], "answer_chars": len(t["answer"] or ""),
                        "done_fallback": (t["done"] or {}).get("fallback"),
                        "done_stop": (t["done"] or {}).get("stop")})
            rec["trace_id"] = rec["trace_id"] or t["trace_id"]
            if t["error"]:
                rec["error"] = t["error"]
            elif t["done"] is None:
                rec["error"] = "stream_without_done"
        self.failures = self.failures + 1 if not ok(rec) else 0
        print(f"  {phase:5s} {q.id:6s} {rec['http_status']} e2e={rec['e2e_ms']} ttft_event={rec['ttft_event_ms']} "
              f"ttft_token={rec['ttft_token_ms']}{' ERROR ' + rec['error'] if rec['error'] else ''}", flush=True)
        return rec


def first_api_key() -> str:
    raw = os.environ.get("API_KEYS") or ""
    entry = raw.split(",")[0].strip()
    if ":" not in entry:
        sys.exit("bench: API_KEYS (name:key,...) is not set in the container's environment")
    return entry.split(":", 1)[1].strip()


async def run(args, queries: list[Query], cfg: dict) -> tuple[list[dict], str | None, dict]:
    drv = Driver(args.base_url, first_api_key(), int(cfg["api"]["rate_limit"]["per_minute"]))
    records: list[dict] = []
    aborted = None

    def broken() -> bool:
        return drv.failures >= ABORT_AFTER_FAILURES

    try:
        print("bench: cold (the first request after the restart)", flush=True)
        t_first = time.time()
        records.append(await drv.one(queries[0], "cold"))
        if args.ready_epoch:
            records[0]["ready_to_first_request_ms"] = round((t_first - args.ready_epoch) * 1000, 1)
        for p in range(1, args.passes + 1):
            print(f"bench: warm pass {p}/{args.passes}, concurrency 1", flush=True)
            for q in queries:
                records.append(await drv.one(q, f"warm{p}"))
                if broken():
                    aborted = f"{drv.failures} consecutive failed requests in warm pass {p}"
                    break
            if aborted:
                break
        if not aborted and args.concurrency > 0:
            print(f"bench: one pass, concurrency {args.concurrency}", flush=True)
            await drv.wait_fresh_minute(len(queries))
            sem = asyncio.Semaphore(args.concurrency)

            async def guarded(q):
                async with sem:
                    return await drv.one(q, "c10")
            records += await asyncio.gather(*(guarded(q) for q in queries))
    finally:
        await drv.client.aclose()
    pacing = {"per_minute": int(cfg["api"]["rate_limit"]["per_minute"]), "per_minute_used": drv.gate.limit,
              "waited_s": round(drv.waited_s, 1), "waits": drv.waits}
    return records, aborted, pacing


def attach_traces(records: list[dict], trace_path: Path) -> None:
    ids = {r["trace_id"] for r in records if r.get("trace_id")}
    with trace_path.open(encoding="utf-8") as f:
        by = read_spans(f, ids)
    for r in records:
        spans = by.get(r.get("trace_id") or "")
        if spans:
            r.update(request_stages(spans))
        else:
            r.setdefault("stages", {})
            r.setdefault("model", None)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tag", required=True)
    ap.add_argument("--check", action="store_true", help="validate the query file and the tag, then exit (no requests)")
    ap.add_argument("--base-url", default="http://api:8000")
    ap.add_argument("--passes", type=int, default=PASSES)
    ap.add_argument("--concurrency", type=int, default=CONCURRENCY)
    ap.add_argument("--restart-ms", type=float, default=None)
    ap.add_argument("--ready-ms", type=float, default=None)
    ap.add_argument("--ready-epoch", type=float, default=None)
    ap.add_argument("--git-sha", default=None)
    ap.add_argument("--force", action="store_true", help="overwrite bench/results/<tag>/")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", args.tag):
        sys.exit("bench: TAG must be [A-Za-z0-9_.-]{1,40}")
    queries = load_queries()
    out = RESULTS / args.tag
    if (out / "summary.json").exists() and not args.force:
        sys.exit(f"bench: {out.relative_to(ROOT)}/summary.json exists; another TAG or --force")
    if args.check:
        print(f"bench: {len(queries)} queries ok ({dict(Counter(q.kind for q in queries))}); tag {args.tag}")
        return 0

    from rag.rewrite import load_config
    cfg = load_config()
    started = datetime.now(timezone.utc)
    records, aborted, pacing = asyncio.run(run(args, queries, cfg))
    time.sleep(TRACE_SETTLE_S)
    attach_traces(records, Path(os.environ.get("TRACE_PATH") or TRACE_PATH))
    ag = cfg["agent"]
    meta = {"tag": args.tag, "date": started.strftime("%Y-%m-%d %H:%M"), "git_sha": args.git_sha,
            "runs": {"run": ag.get("run"), "fallback_run": ag.get("fallback_run")},
            "prompt_version": ag.get("prompt_version"), "tools_version": ag.get("tools_version"),
            "mcp_tools_version": (ag.get("mcp") or {}).get("tools_version"),        # HW4 C5: the whole set
            "search_format": ag.get("search_format", "full"),
            "queries": len(queries), "query_kinds": dict(Counter(q.kind for q in queries)),
            "passes": args.passes, "concurrency": args.concurrency, "no_cache": True,
            "endpoint": "POST /v1/ask/stream",
            "cold_start": {"restart_ms": args.restart_ms, "ready_ms": args.ready_ms,
                           "ready_to_first_request_ms": (records[0].get("ready_to_first_request_ms")
                                                         if records else None)},
            "pacing": pacing, "aborted": aborted,
            "duration_s": round((datetime.now(timezone.utc) - started).total_seconds(), 1)}
    summary = summarize(records, meta)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "raw.jsonl").open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(mask_record(r), ensure_ascii=False) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "summary.md").write_text(render_md(summary), encoding="utf-8")
    c = summary["cost"]["all"]
    print(f"bench: {summary['requests']} requests, usd_real sum {c['usd_real']['sum']} (missing "
          f"{c['usd_real']['missing']}), usd_config sum {c['usd_config']['sum']}; -> {out.relative_to(ROOT)}/")
    if aborted:
        print(f"bench: ABORTED: {aborted}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
