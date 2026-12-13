"""The trace of a request as spans (HW4 B5, plan §2.5, §2.8).

A span is ONE JSON line
    {"ts", "trace_id", "span_id", "parent_id", "name", "stage", "start", "duration_ms", "status", "attrs"}
appended to TRACE_PATH (env; default logs/trace.jsonl, gitignored) and printed to stdout (TRACE_STDOUT=0 turns
stdout off). ts = when the line was written, start = when the span began (both Unix seconds, UTC), duration_ms
from time.perf_counter. Everything (attrs included) goes through guardrails.pii.mask_obj before it is written.

The current trace lives in contextvars: bind(trace_id) at the root (the API middleware per /v1 request, the
worker per job), span(...) for a timed stage (it is the parent of the spans opened inside it, also in tool
threads: the loop runs tools under contextvars.copy_context()), add_span(...) for a stage measured elsewhere
(the search timings, the queue wait). Without a bound trace (CLI, evals, unit tests of the loop) nothing is
written: span() still yields its attrs dict, add_span() returns None.
summary() is the request's summary dict (bind(..., summary={})): the stages note into it (note(**fields)) and the
root writes it as the `request` span at the end.
Writes are small appends under a lock (one line each); a failure to write is logged, never raised.
Every span written also feeds obs.metrics.on_span (B6: ae_stage_duration_seconds, model tokens / $, search wait).
"""
import contextvars
import json
import logging
import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from guardrails.pii import mask_obj
from obs import metrics

log = logging.getLogger("obs.trace")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "logs" / "trace.jsonl"
FIELDS = ("ts", "trace_id", "span_id", "parent_id", "name", "stage", "start", "duration_ms", "status", "attrs")

_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)
_parent: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_parent", default=None)
_summary: contextvars.ContextVar[dict | None] = contextvars.ContextVar("trace_summary", default=None)
_lock = threading.Lock()


def new_trace_id() -> str:
    return uuid.uuid4().hex


def new_span_id() -> str:
    return uuid.uuid4().hex[:16]


def trace_path() -> Path:
    return Path(os.environ.get("TRACE_PATH") or DEFAULT_PATH)


def current_trace_id() -> str | None:
    return _trace_id.get()


def current_span_id() -> str | None:
    return _parent.get()


def summary() -> dict | None:
    """The bound request's summary dict (None: no summary bound)."""
    return _summary.get()


def note(**fields) -> None:
    """Add fields to the request summary (no-op without one)."""
    s = _summary.get()
    if s is not None:
        s.update(fields)


REQUEST_DEFAULTS = {"stop": None, "answer_source": None, "tokens": {"in": 0, "out": 0, "cached": 0},
                    "usd_config": 0.0, "usd_real": None, "cache": None, "degraded": False, "fallback": None,
                    "pii_types": [], "blocked_rule": None}


def request_attrs(summary: dict | None, **extra) -> dict:
    """The attrs of the `request` span: REQUEST_DEFAULTS, then what the stages noted, then extra."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in REQUEST_DEFAULTS.items()}
    out.update({k: v for k, v in (summary or {}).items() if k != "status"})
    out.update(extra)
    return out


@contextmanager
def bind(trace_id: str, parent_id: str | None = None, summary: dict | None = None):
    """Make trace_id (and the parent span, the summary dict) current for the block."""
    tokens = (_trace_id.set(trace_id), _parent.set(parent_id), _summary.set(summary))
    try:
        yield
    finally:
        _summary.reset(tokens[2])
        _parent.reset(tokens[1])
        _trace_id.reset(tokens[0])


def _write(record: dict) -> None:
    line = json.dumps(mask_obj(record), ensure_ascii=False, default=str)
    try:
        path = trace_path()
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            if os.environ.get("TRACE_STDOUT", "1") != "0":
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
    except OSError as e:
        log.error("trace span not written: %s", type(e).__name__)


def add_span(name: str, stage: str | None = None, *, duration_ms: float, start: float | None = None,
             status: str = "ok", attrs: dict | None = None, parent_id: str | None = None,
             span_id: str | None = None, trace_id: str | None = None, root: bool = False) -> dict | None:
    """Write one finished span of the current trace (or of trace_id). parent_id None = the current span (root=True:
    no parent). start None = now - duration. -> the span written, None when there is no trace."""
    tid = trace_id or _trace_id.get()
    if tid is None:
        return None
    now = time.time()
    record = {"ts": round(now, 6), "trace_id": tid, "span_id": span_id or new_span_id(),
              "parent_id": None if root else (parent_id or _parent.get()), "name": name, "stage": stage or name,
              "start": round(start if start is not None else now - duration_ms / 1000, 6),
              "duration_ms": round(max(0.0, duration_ms), 3), "status": status, "attrs": attrs or {}}
    _write(record)
    metrics.on_span(record["stage"], record["duration_ms"], record["attrs"])    # B6: stage durations, tokens, $
    return record


class Span:
    """A timed stage: `with span("cache") as sp: ...; sp.attrs[...] = ...; sp.status = ...`. Inside the block it is
    the current parent. An exception sets status "error" (unless the block set another status) and attrs
    error = the exception's `error` code or class name; the exception propagates."""

    def __init__(self, name: str, stage: str | None = None, attrs: dict | None = None, root: bool = False):
        self.name, self.stage, self.attrs, self.root = name, stage or name, dict(attrs or {}), root
        self.status: str | None = None
        self.span_id = new_span_id()
        self.active = False

    def __enter__(self) -> "Span":
        self.active = _trace_id.get() is not None
        self.parent_id = None if self.root else _parent.get()
        self.start, self._t0 = time.time(), time.perf_counter()
        self._token = _parent.set(self.span_id) if self.active else None
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            _parent.reset(self._token)
        if exc is not None and self.status is None:
            self.status = "error"
            self.attrs.setdefault("error", getattr(exc, "error", None) or exc_type.__name__)
        if self.active:
            add_span(self.name, self.stage, duration_ms=(time.perf_counter() - self._t0) * 1000, start=self.start,
                     status=self.status or "ok", attrs=self.attrs, parent_id=self.parent_id,
                     span_id=self.span_id, root=self.parent_id is None)
        return False

    def ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000


def span(span_name: str, /, stage: str | None = None, *, root: bool = False, **attrs) -> Span:
    """A Span (span name positional-only, so an attr may be called `name`)."""
    return Span(span_name, stage, attrs, root=root)
