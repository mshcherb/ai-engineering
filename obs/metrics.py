"""Metrics in Redis, rendered as Prometheus text at GET /metrics (HW4 B6, plan §2.5 "Метрики", §2.3).

Shared by the api and the worker processes through Redis (no prometheus_client: a small own renderer):
    ae:m:c:{name}                 hash, no TTL: counter; field = the label string, value += (HINCRBYFLOAT)
    ae:m:h:{name}                 hash, no TTL: histogram; fields "{labels}|le={bucket}" (cumulative), "{labels}|sum",
                                  "{labels}|count"
    ae:m:w:{name}:{epoch_min}     hash, TTL 900 s: the alert window (obs.alerts); name "llm:{run}", fields calls, failed
    ae:m:g:{name}                 hash, no TTL: a per-process gauge (ae_tool_threads_busy, field proc="api|worker"),
                                  written by each process at every flush, its own value read live at scrape time
    ae:inflight:started           sorted set: the HTTP requests in flight (member trace_id, score = start time), added
                                  and removed by the API middleware; what a killed process left there ages out
                                  (inflight_max_age_s) and is cleared when the api starts
Gauges read at scrape time: ae_queue_length = ZCARD arq:queue; ae_budget_used_ratio{key_id} = today's usd_micro of
ae:budget:{key_id}:{day} / api.budget.daily_usd; ae_ratelimit_window_max_ratio = the largest count of this minute's
ae:rl:{key_id}:{epoch_min} / api.rate_limit.per_minute.

Recording: a Recorder per request (API middleware) / job (worker) collects increments in memory (thread-safe:
tool threads run under a copy of the request's context) and flush() writes them in ONE pipeline at the end of the
request / job; the alert is evaluated right after (plan §1.2: metrics -> alerts.evaluate). The module functions
inc / observe / llm_call / on_span record into the Recorder bound in the current context (bind()); without one
(CLI, evals, unit tests of the loop) they do nothing. Sources: agent.llm (every model call attempt: run, status;
the switch to the backup run), obs.trace (every span: stage duration; `model` spans: tokens and $; `search.wait`),
the request summary (record_request: endpoint, status, cache, answer kind, PII, input guardrail, limits, TTFT),
api.service (document guardrail).
Labels are made by code only (route templates, run names, rule ids, PII types, key_id = sha256(key)[:16]) and are
sanitized once more on the way out (label_value): no label carries user text. A metrics failure is logged, never
raised into a request.
"""
import asyncio
import contextvars
import logging
import re
import sys
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("obs.metrics")

C_KEY, H_KEY, G_KEY = "ae:m:c:{}", "ae:m:h:{}", "ae:m:g:{}"
W_KEY = "ae:m:w:{}:{}"
# not "ae:inflight": the persisted Redis may still hold that name as a string of an older version (WRONGTYPE)
INFLIGHT_KEY = "ae:inflight:started"
INFLIGHT_MARGIN_S = 60.0                # inflight_max_age_s: what a request does outside its turn
QUEUE_KEY = "arq:queue"
WINDOW_TTL_S = 900
# provider failures (the alert's numerator); 401 / 402 / 403: the key or the account is refused, every call fails
FAILED_STATUSES = ("5xx", "429", "timeout", "conn", "401", "402", "403")
LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0, 80.0)
FAST_BUCKETS = (0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# family -> (type, help, buckets). The order is the order of /metrics: latency, traffic, errors, saturation.
FAMILIES: dict[str, tuple[str, str, tuple | None]] = {
    # latency
    "ae_request_duration_seconds": ("histogram", "Duration of a /v1 request (endpoint = route template) or a worker "
                                    "job (endpoint job)", LATENCY_BUCKETS),
    "ae_ttft_seconds": ("histogram", "Time to first SSE event (kind=event: meta) and to the first answer token "
                        "(kind=token)", LATENCY_BUCKETS),
    "ae_stage_duration_seconds": ("histogram", "Duration of a trace stage (obs.trace span stage)", FAST_BUCKETS),
    # traffic
    "ae_requests_total": ("counter", "Finished /v1 requests by endpoint and HTTP status; worker jobs by status "
                          "ok|error", None),
    "ae_llm_tokens_total": ("counter", "Model tokens by run and type=in|out|cached", None),
    "ae_llm_cost_usd_total": ("counter", "Model cost in USD by run and source=real (provider)|config (prices)", None),
    "ae_cache_total": ("counter", "Response cache by result=hit|miss|bypass|stale", None),
    # errors
    "ae_llm_responses_total": ("counter", "Model call attempts by run and status=ok|429|5xx|timeout|conn|401|402|403|"
                               "error", None),
    "ae_llm_fallback_total": ("counter", "Switches from the primary run to the backup run", None),
    "ae_guardrail_blocks_total": ("counter", "Guardrail hits by stage=input (blocked) | document (annotated) | "
                                  "output (answer replaced, cut or flagged) and rule", None),
    "ae_pii_masked_total": ("counter", "PII masks put in by type (input, tool results, answer)", None),
    "ae_answers_total": ("counter", "Answers by kind=answer|dont_know|partial|degraded|error (dont_know share = "
                         "dont_know / sum)", None),
    "ae_http_errors_total": ("counter", "HTTP error responses of /v1 by code", None),
    # saturation
    "ae_ratelimit_rejections_total": ("counter", "Requests refused by the per-key limits, reason=rate|budget", None),
    "ae_queue_length": ("gauge", "Jobs waiting in the arq queue (ZCARD arq:queue)", None),
    "ae_inflight_requests": ("gauge", "HTTP /v1 requests in flight (entries of a killed process age out)", None),
    "ae_budget_used_ratio": ("gauge", "Today's spend of an API key / its daily budget (key_id = sha256 prefix)", None),
    "ae_ratelimit_window_max_ratio": ("gauge", "Largest per-key request count of this minute / the per-minute limit",
                                      None),
    "ae_search_wait_seconds": ("histogram", "Wait for the search semaphore (span search.wait)", FAST_BUCKETS),
    "ae_tool_threads_busy": ("gauge", "Busy threads of the tool executor per process", None),
}

_LABEL_OK = re.compile(r"[^A-Za-z0-9_./:{}+-]")
MAX_LABEL = 64


def now() -> float:
    """Epoch seconds: the one clock of the metrics and the alert window (tests replace it)."""
    return time.time()


def inflight_max_age_s(settings) -> float:
    """An entry of INFLIGHT_KEY older than this was left by a killed process; longer than any request can run.
    A turn ends by agent.limits.max_seconds (60 s: it bounds the model calls, tools and the final call), and
    api.session.lock_ttl_ms (120 s) is set above the longest turn or confirm, so the larger of the two bounds the
    work under the session lock. The margin covers the rest: admission, the wait for `meta` (5 s), the saves and
    other Redis calls (each <= api.redis_timeout_s), the response body. Only a client that reads its SSE stream for
    minutes can outlive it; such a request merely drops out of the gauge."""
    return max(float(settings.cfg["agent"]["limits"]["max_seconds"]),
               settings.session.lock_ttl_ms / 1000) + INFLIGHT_MARGIN_S


async def inflight_add(redis, trace_id: str, settings) -> None:
    """A request started; entries over the maximum age are dropped on the way, so the set stays small."""
    t = now()
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zadd(INFLIGHT_KEY, {trace_id: t})
        if settings is not None:
            pipe.zremrangebyscore(INFLIGHT_KEY, "-inf", t - inflight_max_age_s(settings))
        await pipe.execute()


async def inflight_remove(redis, trace_id: str) -> None:
    await redis.zrem(INFLIGHT_KEY, trace_id)


async def inflight_clear(redis, timeout_s: float) -> None:
    """At the start of the api: whatever is there belongs to a process that is gone (compose runs one api process)."""
    await asyncio.wait_for(redis.delete(INFLIGHT_KEY), timeout_s)


async def inflight_count(redis, settings) -> int:
    oldest = "-inf" if settings is None else now() - inflight_max_age_s(settings)
    return int(await redis.zcount(INFLIGHT_KEY, oldest, "+inf"))


def label_value(v) -> str:
    """A label value safe for the text format and free of anything but code-made tokens."""
    return _LABEL_OK.sub("_", str(v))[:MAX_LABEL]


def labels_str(labels: dict) -> str:
    return ",".join(f'{k}="{label_value(v)}"' for k, v in sorted(labels.items()) if v is not None)


class Recorder:
    """The metric increments of one request / job, written to Redis by flush() (drains: flush twice is safe)."""

    def __init__(self):
        self._ops: list[tuple] = []
        self._lock = threading.Lock()
        self.closed = False             # flushed by its owner: later increments (a detached SSE turn) flush late

    def _add(self, op: tuple) -> None:
        with self._lock:
            self._ops.append(op)

    def inc(self, name: str, value: float = 1.0, **labels) -> None:
        self._add(("c", name, labels_str(labels), float(value)))

    def observe(self, name: str, value: float, **labels) -> None:
        self._add(("h", name, labels_str(labels), max(0.0, float(value))))

    def window(self, name: str, field: str, value: int = 1) -> None:
        self._add(("w", name, field, int(value), int(now()) // 60))

    def _drain(self) -> list[tuple]:
        with self._lock:
            ops, self._ops = self._ops, []
        return ops

    async def flush(self, redis, proc: str | None = None) -> None:
        """Write the collected increments in one pipeline (no transaction: counters only add up); proc: also this
        process's ae_tool_threads_busy."""
        ops = self._drain()
        counters: dict[tuple, float] = {}
        hists: dict[tuple, float] = {}
        windows: dict[tuple, int] = {}
        for op in ops:
            kind, name = op[0], op[1]
            if kind == "c":
                counters[(name, op[2])] = counters.get((name, op[2]), 0.0) + op[3]
            elif kind == "h":
                _, _, labels, v = op
                buckets = FAMILIES.get(name, ("", "", LATENCY_BUCKETS))[2] or LATENCY_BUCKETS
                for b in buckets:
                    if v <= b:
                        hists[(name, f"{labels}|le={b}")] = hists.get((name, f"{labels}|le={b}"), 0) + 1
                for f, inc in ((f"{labels}|le=+Inf", 1), (f"{labels}|count", 1), (f"{labels}|sum", v)):
                    hists[(name, f)] = hists.get((name, f), 0) + inc
            else:
                _, _, field, v, minute = op
                windows[(name, minute, field)] = windows.get((name, minute, field), 0) + v
        if not (counters or hists or windows or proc):
            return
        async with redis.pipeline(transaction=False) as pipe:
            for (name, field), v in counters.items():
                pipe.hincrbyfloat(C_KEY.format(name), field, v)
            for (name, field), v in hists.items():
                if field.endswith("|sum"):
                    pipe.hincrbyfloat(H_KEY.format(name), field, v)
                else:
                    pipe.hincrby(H_KEY.format(name), field, int(v))
            for (name, minute, field), v in windows.items():
                key = W_KEY.format(name, minute)
                pipe.hincrby(key, field, v)
                pipe.expire(key, WINDOW_TTL_S)
            if proc:
                pipe.hset(G_KEY.format("ae_tool_threads_busy"), labels_str({"proc": proc}), tool_threads_busy())
            await pipe.execute()


_current: contextvars.ContextVar[Recorder | None] = contextvars.ContextVar("metrics_recorder", default=None)


def current() -> Recorder | None:
    return _current.get()


@contextmanager
def bind(recorder: Recorder):
    token = _current.set(recorder)
    try:
        yield recorder
    finally:
        _current.reset(token)


def inc(name: str, value: float = 1.0, **labels) -> None:
    rec = _current.get()
    if rec is not None:
        rec.inc(name, value, **labels)


def observe(name: str, value: float, **labels) -> None:
    rec = _current.get()
    if rec is not None:
        rec.observe(name, value, **labels)


def llm_call(run: str | None, status: str) -> None:
    """One model call attempt of `run` ended with status ok | 429 | 5xx | timeout | conn | 401 | 402 | 403 | error
    (agent.llm.call_status): ae_llm_responses_total and the alert window llm:{run} (calls, failed)."""
    rec = _current.get()
    if rec is None:
        return
    run = label_value(run or "unknown")
    rec.inc("ae_llm_responses_total", run=run, status=status)
    rec.window(f"llm:{run}", "calls")
    if status in FAILED_STATUSES:
        rec.window(f"llm:{run}", "failed")


def on_span(stage: str, duration_ms: float, attrs: dict | None) -> None:
    """Every span written by obs.trace: its stage duration; a `model` span: tokens and cost of the run that
    answered; `search.wait`: the semaphore wait."""
    rec = _current.get()
    if rec is None:
        return
    seconds = max(0.0, float(duration_ms or 0.0)) / 1000
    rec.observe("ae_stage_duration_seconds", seconds, stage=stage)
    if stage == "search.wait":
        rec.observe("ae_search_wait_seconds", seconds)
    elif stage == "model" and attrs:
        run = attrs.get("run") or "unknown"
        for kind, key in (("in", "tokens_in"), ("out", "tokens_out"), ("cached", "cached_tokens")):
            if attrs.get(key):
                rec.inc("ae_llm_tokens_total", attrs[key], run=run, type=kind)
        if attrs.get("usd_config"):
            rec.inc("ae_llm_cost_usd_total", attrs["usd_config"], run=run, source="config")
        if attrs.get("usd_real"):
            rec.inc("ae_llm_cost_usd_total", attrs["usd_real"], run=run, source="real")


def answer_kind(trace: dict) -> str:
    """answer | dont_know | partial | degraded | error of a finished turn (or a cached / stale response)."""
    from agent.checks import is_dont_know
    stop = str(trace.get("stop") or "")
    if trace.get("degraded") or trace.get("cache") == "stale":
        return "degraded"
    if stop.startswith("llm_error") or stop == "aborted":
        return "error"
    if stop != "answer" or trace.get("partial") or trace.get("answer_source") not in (None, "model", "cache"):
        return "partial"
    return "dont_know" if is_dont_know(trace.get("answer")) else "answer"


def record_request(rec: Recorder, summary: dict | None, endpoint: str, status, seconds: float) -> None:
    """The request-level metrics of a finished /v1 request (status = HTTP code) or job (status ok | error), from
    the request summary the stages noted (obs.trace.note)."""
    s = summary or {}
    rec.inc("ae_requests_total", endpoint=endpoint, status=status)
    rec.observe("ae_request_duration_seconds", seconds, endpoint=endpoint)
    if isinstance(status, int) and status >= 400:
        rec.inc("ae_http_errors_total", code=status)
    if s.get("cache"):
        rec.inc("ae_cache_total", result=s["cache"])
    if s.get("answer_kind"):
        rec.inc("ae_answers_total", kind=s["answer_kind"])
    for rule in filter(None, str(s.get("blocked_rule") or "").split(",")):
        rec.inc("ae_guardrail_blocks_total", stage="input", rule=rule)
    for kind, n in (s.get("pii_counts") or {}).items():
        if n:
            rec.inc("ae_pii_masked_total", n, type=kind)
    if s.get("limit_rejected"):
        rec.inc("ae_ratelimit_rejections_total", reason=s["limit_rejected"])
    for kind in ("event", "token"):
        ms = s.get(f"ttft_{kind}_ms")
        if ms is not None:
            rec.observe("ae_ttft_seconds", ms / 1000, kind=kind)


def tool_threads_busy() -> int:
    """Busy threads of this process's tool executor (agent.loop; 0 when the agent is not loaded)."""
    loop = sys.modules.get("agent.loop")
    return int(loop.tool_threads_busy()) if loop is not None and hasattr(loop, "tool_threads_busy") else 0


async def finish(redis, rec: Recorder, summary: dict | None, endpoint: str, status, seconds: float, settings,
                 proc: str, trace_id: str | None = None) -> None:
    """End of a request / job: its request metrics, the flush, then the alert evaluation (obs.alerts). Never
    raises: a metrics or alert failure is logged (class name only) and the request goes on."""
    try:
        record_request(rec, summary, endpoint, status, seconds)
        rec.closed = True
        if redis is None:
            return
        await rec.flush(redis, proc=proc)
        if settings is not None:
            from obs import alerts
            await alerts.evaluate(redis, settings.cfg["agent"]["run"], settings.alert_webhook_url,
                                  trace_id=trace_id)
    except Exception as e:                          # noqa: BLE001 - metrics never break a request
        log.warning("metrics / alert not recorded: %s", type(e).__name__)


async def flush_late(redis) -> None:
    """A turn that outlived its request (a detached SSE turn): flush what it recorded after the request's flush."""
    rec = _current.get()
    if rec is None or not rec.closed or redis is None:
        return
    try:
        await rec.flush(redis)
    except Exception as e:                          # noqa: BLE001
        log.warning("late metrics not recorded: %s", type(e).__name__)


def _fmt(v: float) -> str:
    v = float(v)
    return str(int(v)) if v.is_integer() else repr(v)


def _sample(name: str, labels: str, v) -> str:
    return f"{name}{{{labels}}} {_fmt(v)}" if labels else f"{name} {_fmt(v)}"


def _histogram_lines(name: str, fields: dict) -> list[str]:
    series: dict[str, dict] = {}
    for field, v in fields.items():
        labels, _, part = field.rpartition("|")
        series.setdefault(labels, {})[part] = float(v)
    out = []
    for labels in sorted(series):
        parts = series[labels]
        buckets = sorted((p for p in parts if p.startswith("le=") and p != "le=+Inf"), key=lambda p: float(p[3:]))
        for p in buckets + (["le=+Inf"] if "le=+Inf" in parts else []):
            le = p[3:]
            out.append(_sample(f"{name}_bucket", ",".join(x for x in (labels, f'le="{le}"') if x), parts[p]))
        out.append(_sample(f"{name}_sum", labels, parts.get("sum", 0.0)))
        out.append(_sample(f"{name}_count", labels, parts.get("count", 0.0)))
    return out


async def gauges(redis, settings, proc: str) -> dict[str, dict[str, float]]:
    """{family: {labels: value}} of the gauges, read now."""
    from api.limits import Limiter, now as limits_now
    t = limits_now()
    out: dict[str, dict[str, float]] = {}
    out["ae_queue_length"] = {"": float(await redis.zcard(QUEUE_KEY))}
    out["ae_inflight_requests"] = {"": float(await inflight_count(redis, settings))}
    budget: dict[str, float] = {}
    rate_max = 0.0
    if settings is not None:
        lim = Limiter(redis, settings)
        day = lim._day(t)[0]
        async for key in redis.scan_iter(match=f"ae:budget:*:{day}", count=500):
            key_id = str(key).split(":")[2]
            usd_micro = int(await redis.hget(key, "usd_micro") or 0)
            budget[labels_str({"key_id": key_id})] = usd_micro / lim.daily_micro if lim.daily_micro else 0.0
        async for key in redis.scan_iter(match=f"ae:rl:*:{int(t) // 60}", count=500):
            rate_max = max(rate_max, int(await redis.get(key) or 0) / lim.per_minute)
    out["ae_budget_used_ratio"] = budget
    out["ae_ratelimit_window_max_ratio"] = {"": rate_max}
    threads = {str(k): float(v) for k, v in (await redis.hgetall(G_KEY.format("ae_tool_threads_busy"))).items()}
    threads[labels_str({"proc": proc})] = float(tool_threads_busy())
    out["ae_tool_threads_busy"] = threads
    return out


async def render(redis, settings, proc: str = "api") -> str:
    """The Prometheus text exposition (format 0.0.4) of every family, read from Redis now."""
    live = await gauges(redis, settings, proc)
    lines: list[str] = []
    for name, (kind, help_text, _) in FAMILIES.items():
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
        if kind == "counter":
            fields = await redis.hgetall(C_KEY.format(name))
            lines += [_sample(name, str(k), v) for k, v in sorted(fields.items())]
        elif kind == "histogram":
            lines += _histogram_lines(name, await redis.hgetall(H_KEY.format(name)))
        else:
            lines += [_sample(name, k, v) for k, v in sorted(live.get(name, {}).items())]
    return "\n".join(lines) + "\n"
