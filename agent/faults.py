"""Fault injection over tool functions, switched on by the env variable FAULTS (off when it is empty).

    FAULTS=503                          every tool: raise ServiceUnavailable (status 503) on every call
    FAULTS=timeout,schema               every tool hangs; every tool's result changes its format
    FAULTS=503x2:search_docs            search_docs fails its first 2 calls with 503, then works
    FAULTS=429:get_opinions,schema:search_docs

Syntax: a comma-separated list of entries `kind[xN][:tool]`.
    kind   timeout | 503 | 429 | schema | drop_after_write | empty
    xN     the fault fires on the first N calls of that tool in the session, then the tool works
           (shows retry -> success); without xN it fires on every call (shows retry -> give up)
    :tool  one tool name; without it the entry applies to every tool of the registry. To target several
           tools, repeat the entry: `503:search_docs,503:get_post`. An unknown kind or tool raises ValueError
           (a typo must not turn a fault task into a happy-path run).

Kinds:
    timeout           the call really hangs for `hang_s` seconds (config agent.faults.hang_s, longer than the tool
                      timeout), so the loop's own timeout path (agent.loop.run_tool: asyncio.wait_for ->
                      ToolTimeout) fires, not a shortcut. For an async tool (meta["afn"], the MCP tools) the hang
                      is `await asyncio.sleep(hang_s)`: the event loop keeps running. Wall time per attempt =
                      the tool timeout; eval tasks with this fault should set a short tool_timeout_s.
    503               raise ServiceUnavailable (a TransientError, status 503) before the tool runs
    429               raise RateLimited (status 429, retry_after = agent.faults.retry_after_s) before the tool runs
    schema            the tool runs, then its result is changed like an upstream API change: in every nested
                      dict `text` is renamed to `content` and `label` is dropped; if neither exists, the first
                      top-level key gets a `_v2` suffix. The loop's output validation must catch it (error_kind
                      schema), never pass a silent None on.
    drop_after_write  side-effect tools only (meta side_effect): the real function runs and commits, THEN a
                      ConnectionError is raised, so the caller does not know the write happened. Ignored for
                      tools without side effects.
    empty             tools WITHOUT side effects only: the tool runs, then its result is emptied (empty_result):
                      every top-level list ("hits", "opinions", ...) becomes [], a "total" becomes 0 and a "note"
                      says nothing matched - a schema-VALID result with zero hits, not an error (the search
                      "found nothing"; the agent should try again with another query). `empty x1:search_docs`
                      = the first search finds nothing, the next works. Ignored for side-effect tools and for
                      memory writes (meta memory_write: remember_fact): an emptied write result would hide
                      whether the fact was saved (review 2 of step 3, R7).

The wrapper works on the registry (wrap_registry), so local and MCP tools go through the same code; it wraps both
Tool.fn and meta["afn"] (if any) with the same faults and shared counters, keeps Tool.args / Tool.out / meta and
adds meta["faults"] (the entries applied) for the trace. Fault counters
live in the wrapper, one per (entry, tool), so they are per registry = per agent session.

The model provider has its own switch, LLM_FAULTS (HW4 B8): parse_llm / LlmFaults at the end of this module.
"""
import asyncio
import os
import re
import threading
import time
from dataclasses import dataclass

from pydantic import BaseModel

from agent.tools import Registry, Tool

KINDS = ("timeout", "503", "429", "schema", "drop_after_write", "empty")
EMPTY_NOTE = "No documents matched. Try another wording, a wider period or fewer filters."
BEFORE = ("timeout", "503", "429")        # fire instead of running the tool
DEFAULTS = {"hang_s": 30.0, "retry_after_s": 0.5}
ENTRY_RE = re.compile(r"^(?P<kind>[a-z_0-9]+?)(?:x(?P<n>\d+))?(?::(?P<tool>[\w.-]+))?$")


class TransientError(Exception):
    """A temporary failure of the service behind a tool: may pass on a retry (if the tool is safe to retry)."""

    def __init__(self, message: str, status: int, retry_after: float | None = None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


class ServiceUnavailable(TransientError):
    def __init__(self, message: str = "503 Service Unavailable"):
        super().__init__(message, 503)


class RateLimited(TransientError):
    def __init__(self, message: str = "429 Too Many Requests", retry_after: float | None = None):
        super().__init__(message + (f" (retry after {retry_after} s)" if retry_after is not None else ""),
                         429, retry_after)


@dataclass(frozen=True)
class Fault:
    kind: str
    times: int | None = None       # None = every call
    tool: str | None = None        # None = every tool

    def __str__(self):
        return self.kind + (f"x{self.times}" if self.times is not None else "") + (f":{self.tool}" if self.tool else "")


def parse(spec: str | None) -> list[Fault]:
    """'503x2:search_docs,schema' -> [Fault('503', 2, 'search_docs'), Fault('schema')]; '' / None -> []."""
    faults = []
    for raw in (spec or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        m = ENTRY_RE.match(raw)
        if not m or m["kind"] not in KINDS:
            raise ValueError(f"FAULTS: bad entry {raw!r}; expected kind[xN][:tool], kind one of {', '.join(KINDS)}")
        faults.append(Fault(m["kind"], int(m["n"]) if m["n"] else None, m["tool"]))
    return faults


def change_format(result):
    """An upstream API change: `text` -> `content` and `label` dropped in every nested dict; if there is
    neither, the first top-level key is renamed to `<key>_v2`."""
    if isinstance(result, BaseModel):
        result = result.model_dump(mode="json")
    changed = False

    def walk(x):
        nonlocal changed
        if isinstance(x, dict):
            out = {}
            for k, v in x.items():
                if k == "label":
                    changed = True
                    continue
                if k == "text":
                    changed = True
                    k = "content"
                out[k] = walk(v)
            return out
        if isinstance(x, list):
            return [walk(v) for v in x]
        return x

    new = walk(result)
    if not changed and isinstance(new, dict) and new:
        first = next(iter(new))
        new = {(f"{k}_v2" if k == first else k): v for k, v in new.items()}
    return new


def empty_result(result):
    """The `empty` fault: the same result shape with nothing found (lists [], total 0, a "nothing matched" note)."""
    if isinstance(result, BaseModel):
        result = result.model_dump(mode="json")
    if not isinstance(result, dict):
        return result
    out = {}
    for k, v in result.items():
        if isinstance(v, list):
            v = []
        elif k == "total" and isinstance(v, int):
            v = 0
        elif k == "note":
            v = EMPTY_NOTE
        out[k] = v
    return out


def wrap(name: str, tool: Tool, faults: list[Fault], hang_s: float, retry_after_s: float) -> Tool:
    """Tool with the same args/out/meta whose fn (and meta["afn"], if any) goes through the faults that apply."""
    mine = [f for f in faults if f.tool in (None, name)
            and (f.kind != "drop_after_write" or tool.meta.get("side_effect"))
            and (f.kind != "empty" or not (tool.meta.get("side_effect") or tool.meta.get("memory_write")))]
    if not mine:
        return tool
    fired = {f: 0 for f in mine}
    lock = threading.Lock()
    fn = tool.fn

    def due(f: Fault) -> bool:
        with lock:
            if f.times is not None and fired[f] >= f.times:
                return False
            fired[f] += 1
            return True

    def before() -> bool:
        """Raise the 503 / 429 that is due; True if a hang is due (the caller sleeps its own way)."""
        for f in mine:
            if f.kind in BEFORE and due(f):
                if f.kind == "timeout":
                    return True
                if f.kind == "503":
                    raise ServiceUnavailable()
                raise RateLimited(retry_after=retry_after_s)
        return False

    def after(result):
        for f in mine:
            if f.kind == "schema" and due(f):
                result = change_format(result)
            elif f.kind == "empty" and due(f):
                result = empty_result(result)
            elif f.kind == "drop_after_write" and due(f):
                raise ConnectionError("connection dropped after the request was sent; the server may have applied it")
        return result

    def faulty(args):
        if before():
            time.sleep(hang_s)                  # a real hang: the loop's timeout fires first
            raise TimeoutError(f"injected hang of {hang_s} s")
        return after(fn(args))

    meta = {**tool.meta, "faults": [str(f) for f in mine]}
    afn = tool.meta.get("afn")
    if afn is not None:
        async def afaulty(args):
            if before():
                await asyncio.sleep(hang_s)     # a hang that does not block the event loop
                raise TimeoutError(f"injected hang of {hang_s} s")
            return after(await afn(args))
        meta["afn"] = afaulty
    return Tool(tool.args, tool.out, faulty, meta)


def wrap_registry(registry: Registry, spec: str | None = None, hang_s: float | None = None,
                  retry_after_s: float | None = None) -> Registry:
    """The registry with faults applied; spec None = the env variable FAULTS. Without faults: the same tools."""
    faults = parse(os.environ.get("FAULTS", "") if spec is None else spec)
    unknown = {f.tool for f in faults if f.tool and f.tool not in registry}
    if unknown:
        raise ValueError(f"FAULTS: unknown tool(s) {sorted(unknown)}; tools: {', '.join(sorted(registry))}")
    hang = DEFAULTS["hang_s"] if hang_s is None else hang_s
    after = DEFAULTS["retry_after_s"] if retry_after_s is None else retry_after_s
    return {name: wrap(name, t, faults, hang, after) for name, t in registry.items()}


# ---------------------------------------------------------------- LLM_FAULTS: faults of the model provider (HW4 B8)
#
#     LLM_FAULTS=503                      both runs: every model call fails with a 503 (-> stale copy or 503)
#     LLM_FAULTS=503:primary              the primary run fails, the backup run answers (X-Fallback: backup)
#     LLM_FAULTS=429x2:primary            the primary's first 2 attempts get a 429, its own retry then works
#     LLM_FAULTS=timeout:primary,conn:backup
#
# Syntax: a comma-separated list of `kind[xN][:primary|backup]`; kind 503 | 429 | timeout | conn. Without a target
# the entry applies to both runs; xN = the first N calls of that run (every attempt, retries included, is a call),
# counted per entry and run. An unknown kind or target raises ValueError (a typo must not silently test nothing).
# The fault fires at the start of an attempt in agent.llm.LLM.achat, before anything is sent (so also before the
# first token of a stream) and raises what the openai SDK raises for that failure (all of them RETRYABLE):
#     503 -> InternalServerError (status 503)   429 -> RateLimitError (status 429)
#     timeout -> APITimeoutError (at once: no real hang, the request deadline stays free for the backup)
#     conn -> APIConnectionError
# Read by api.settings.Settings (env LLM_FAULTS, validated at start); off when empty. Counters live in an
# LlmFaults object: one per request in the API (get_llm) and per job in the worker (FallbackLLM.for_request).

LLM_KINDS = ("503", "429", "timeout", "conn")
LLM_TARGETS = ("primary", "backup")
LLM_ENTRY_RE = re.compile(r"^(?P<kind>[0-9a-z]+?)(?:x(?P<n>\d+))?(?::(?P<target>[a-z]+))?$")
_FAKE_REQUEST_URL = "http://llm-faults.invalid/v1/chat/completions"


@dataclass(frozen=True)
class LlmFault:
    kind: str
    times: int | None = None       # None = every call
    target: str | None = None      # None = both runs

    def __str__(self):
        return self.kind + (f"x{self.times}" if self.times is not None else "") + \
            (f":{self.target}" if self.target else "")


def parse_llm(spec: str | None) -> list[LlmFault]:
    """'503x2:primary,conn' -> [LlmFault('503', 2, 'primary'), LlmFault('conn')]; '' / None -> []."""
    out = []
    for raw in (spec or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        m = LLM_ENTRY_RE.match(raw)
        if not m or m["kind"] not in LLM_KINDS or (m["target"] is not None and m["target"] not in LLM_TARGETS):
            raise ValueError(f"LLM_FAULTS: bad entry {raw!r}; expected kind[xN][:primary|backup], kind one of "
                             f"{', '.join(LLM_KINDS)}")
        out.append(LlmFault(m["kind"], int(m["n"]) if m["n"] else None, m["target"]))
    return out


def llm_error(kind: str) -> Exception:
    """The exception the openai SDK raises for this provider failure (no network: a synthetic request)."""
    import httpx
    import openai
    request = httpx.Request("POST", _FAKE_REQUEST_URL)
    if kind == "503":
        return openai.InternalServerError("injected fault LLM_FAULTS=503: 503 Service Unavailable",
                                          response=httpx.Response(503, request=request), body=None)
    if kind == "429":
        return openai.RateLimitError("injected fault LLM_FAULTS=429: 429 Too Many Requests",
                                     response=httpx.Response(429, request=request), body=None)
    if kind == "timeout":
        return openai.APITimeoutError(request=request)
    if kind == "conn":
        return openai.APIConnectionError(message="injected fault LLM_FAULTS=conn: connection error", request=request)
    raise ValueError(f"LLM_FAULTS: unknown kind {kind!r}")


class LlmFaults:
    """The parsed LLM_FAULTS with their counters (per entry and run role). Falsy when there is no entry."""

    def __init__(self, spec: str | list[LlmFault] | None = None):
        self.entries = list(spec) if isinstance(spec, list) else parse_llm(spec)
        self._fired: dict[tuple[LlmFault, str], int] = {}
        self._lock = threading.Lock()

    def __bool__(self) -> bool:
        return bool(self.entries)

    def __str__(self) -> str:
        return ",".join(str(f) for f in self.entries)

    def fresh(self) -> "LlmFaults":
        """The same entries with zeroed counters (a new request / job)."""
        return LlmFaults(list(self.entries))

    def fire(self, role: str) -> None:
        """Raise the provider error that is due for this run role ("primary" | "backup"), else return."""
        for f in self.entries:
            if f.target not in (None, role):
                continue
            with self._lock:
                n = self._fired.get((f, role), 0)
                if f.times is not None and n >= f.times:
                    continue
                self._fired[(f, role)] = n + 1
            raise llm_error(f.kind)


# ---------------------------------------------------------------- start-up warning (3b security review L5)

def warn_active(log, llm_faults: str | None) -> list[str]:
    """A WARNING at api / worker start-up when fault injection is on: FAULTS (env, tools) and LLM_FAULTS
    (api.settings.Settings.llm_faults, the model). Only the parsed fault names are logged. -> the names
    (["FAULTS=503x2:search_docs", "LLM_FAULTS=503:primary"]; [] = none, nothing logged)."""
    names = [f"FAULTS={f}" for f in parse(os.environ.get("FAULTS", ""))]
    names += [f"LLM_FAULTS={f}" for f in parse_llm(llm_faults)]
    if names:
        log.warning("fault injection is active (not for production): %s", ", ".join(names))
    return names
