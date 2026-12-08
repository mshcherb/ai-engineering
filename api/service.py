"""AgentService.handle: the one pipeline of a question, used by the API routes (and later by the arq worker).

A6: the registry and the guard bound to the session, then `await agent.loop.arun_turn`.
A7: the session comes from Redis (api.sessions.SessionStore): no session_id = a new session; otherwise the key's
own session is loaded (unknown or another key's -> 404 not_found, the same answer for both), locked for the turn
(busy -> 409 session_busy, the model is not called), saved after the turn (full TTL again) and unlocked in
`finally` whatever happened. A turn whose model failed (stop llm_error, the route answers 503) is not saved: the
session stays as it was, and a retry of the question is the same turn again (same idempotency key).
A8: limiter (api.limits.Limiter) checks the key's rate limit, then its daily budget, before the session and the
model (429 rate_limited / budget_exhausted; a Redis error propagates -> 503); after the turn the budget is charged
with what the turn consumed (also a turn that ended in llm_error), even if saving the session then fails.
A9: the response cache (api.cache), after the limits (a hit counts toward the rate limit, charges no budget) and
before the session. Looked up only for a first turn of a new session without no_cache, PII or active faults
(FAULTS / LLM_FAULTS) and for a key without active long-term memory facts; otherwise "bypass". A hit creates a
NEW session of the requesting key from the cached snapshot (the requester's own question as its user message, so
follow-ups and the taint check work), saves it and answers the cached response with the new session_id and this
request's trace_id; the model is not called. After a miss the turn is written (fresh + stale) only when
uncacheable_reason(trace) is None: a plain answer with no errors, side effects, memory writes or degradation.
Later steps slot in here, in this order (plan §1.2): input guardrails (before the limits), SSE hooks on_event /
on_delta (A10: handle = prepare + run; the SSE route runs them apart), FallbackLLM, output guardrails, pending actions, trace emit and metrics (3b).
"""
import asyncio
import os
from dataclasses import dataclass
from typing import Any

import api.cache
from agent.guard import Guard
from agent.loop import arun_turn
from api.deps import ApiError
from api.schemas import to_response
from api.sessions import SessionRecord

SESSION_NOT_FOUND = "session not found"
SESSION_BUSY = "the session is answering another question; retry when it is done"
FAILED_TOOL_KINDS = {"timeout", "unavailable", "schema", "exception"}
# fields of a cached response that belong to the request, not to the answer: set anew on every hit
REQUEST_FIELDS = ("session_id", "trace_id", "user_turn_id")
# fields of a session snapshot that belong to its owner: set anew (the requester's key, a new id) on every hit
OWNER_FIELDS = ("session_id", "key_id")


def uncacheable_reason(trace: dict) -> str | None:
    """Why this finished turn must not be cached (plan §2.2 rows 2-4), None = cacheable."""
    stop = str(trace.get("stop") or "")
    if stop != "answer":
        return f"stop {stop.split(':', 1)[0] or 'none'}"
    if trace.get("partial") or trace.get("answer_source") not in (None, "model"):
        return "partial"
    if trace.get("fallback") or trace.get("degraded"):
        return "degraded"
    if trace.get("side_effect_attempts") or trace.get("pending"):
        return "side effect"
    if trace.get("memory_writes"):
        return "memory write"
    if any(c.get("error_kind") in FAILED_TOOL_KINDS for c in trace.get("tool_calls") or []):
        return "tool failed"
    return None


def session_snapshot(session) -> dict:
    """The session after a cacheable first turn, without its owner and id (JSON, never pickle)."""
    record = SessionRecord.of(session).model_dump()
    return {k: v for k, v in record.items() if k not in OWNER_FIELDS}


@dataclass
class PreparedTurn:
    """What AgentService.prepare decided before any model call (everything that can refuse the request is done):
    either a cache hit (`hit`, the finished answer) or a session ready for the turn. A loaded session is LOCKED
    (`lock_token`): run() releases it, or release() when the turn never runs (e.g. the SSE client left first)."""
    question: str
    key_id: str
    trace_id: str
    store: Any = None
    limiter: Any = None
    cache: Any = None
    parts: dict | None = None
    session: Any = None
    lock_token: str | None = None               # held on the session `locked_id` until release()
    locked_id: str | None = None
    cache_label: str = "bypass"                 # X-Cache: hit | miss | bypass
    hit: dict | None = None

    @property
    def session_id(self) -> str | None:
        return self.hit["session_id"] if self.hit is not None else self.session.session_id


class AgentService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def handle(self, question: str, key_id: str, trace_id: str, llm, store=None,
                     session_id: str | None = None, limiter=None, cache=None, no_cache: bool = False,
                     hooks: dict | None = None) -> dict:
        """One user turn -> the HW3 trace (answer, stop, usage, ...) with session_id / user_turn_id.
        store: api.sessions.SessionStore (None = a throwaway session, nothing kept; session_id must be None then).
        limiter: api.limits.Limiter (None = no rate limit / budget, e.g. unit tests of the turn itself).
        cache: api.cache.ResponseCache (None = no cache). The result says trace["cache"] = hit | miss | bypass;
        a hit is {"cache": "hit", "response": AskResponse fields} (no turn ran).
        hooks: on_event / on_delta for the turn (agent.loop.arun_agent; the SSE route), None = none.
        = prepare() then run(): the SSE route calls the two apart, so its refusals come before the stream.
        The guard has no person to ask yet: under autonomy "confirm" a side effect is declined (pending/confirm
        through the API comes in 3b); "read_only" refuses it outright."""
        turn = await self.prepare(question, key_id, trace_id, store=store, session_id=session_id,
                                  limiter=limiter, cache=cache, no_cache=no_cache)
        if turn.hit is not None:
            return turn.hit
        return await self.run(turn, llm, hooks=hooks)

    async def prepare(self, question: str, key_id: str, trace_id: str, store=None, session_id: str | None = None,
                      limiter=None, cache=None, no_cache: bool = False) -> PreparedTurn:
        """Everything before the model: limits (429), cache lookup (a hit is answered here: its new session is
        saved), the session (new; or loaded with an ownership check 404 and locked 409)."""
        rt = self.runtime
        turn = PreparedTurn(question, key_id, trace_id, store=store, limiter=limiter)
        if limiter is not None:
            await limiter.check(key_id)                 # rate, then budget: before the session and the model
        if session_id is None:
            parts = await self._cache_parts(question, key_id, store, cache, no_cache)
            if parts is not None:
                value = await cache.get(parts)
                if value is not None:
                    turn.hit, turn.cache_label = await self._hit(value, question, key_id, trace_id, store), "hit"
                    return turn
                turn.cache, turn.parts, turn.cache_label = cache, parts, "miss"
            turn.session = rt.new_session(key_id)       # nobody else knows its id yet: no lock needed
            return turn
        if store is None:
            raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        # ownership first, so a foreign key learns nothing (not even "busy") about another key's session
        if await store.load(session_id, key_id) is None:
            raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        token = await store.lock(session_id)
        if token is None:
            raise ApiError(409, "session_busy", SESSION_BUSY)
        turn.lock_token, turn.locked_id = token, session_id
        try:
            session = await store.load(session_id, key_id, memory=rt.memory, today=rt.today)   # fresh, under lock
            if session is None:                         # expired between the check and the lock
                raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        except BaseException:
            await self.release(turn)
            raise
        turn.session = session                          # a turn >= 2 depends on the history: never cached
        return turn

    async def run(self, turn: PreparedTurn, llm, hooks: dict | None = None,
                  trace_extra: dict | None = None) -> dict:
        """The turn of a prepared (not hit) request, then the after-turn work (session save, cache write, budget
        charge); the session lock is released in `finally`, also when the task is cancelled (SSE client gone).
        trace_extra: fields merged into the trace before the after-turn work (the SSE route's TTFT)."""
        if turn.hit is not None:
            raise ValueError("a cache hit has no turn to run")
        try:
            trace = await self._turn(turn.session, turn.question, turn.trace_id, llm, hooks)
            trace["cache"] = turn.cache_label
            if trace_extra:
                trace.update(trace_extra)
            await self._after_turn(turn.store, turn.limiter, turn.key_id, turn.session, trace,
                                   cache=turn.cache, parts=turn.parts)
            return trace
        finally:
            await self.release(turn)

    @staticmethod
    async def release(turn: PreparedTurn) -> None:
        """Unlock the turn's session if it holds the lock (idempotent)."""
        token, turn.lock_token = turn.lock_token, None
        if token is not None:
            await turn.store.unlock(turn.locked_id, token)

    async def _cache_parts(self, question: str, key_id: str, store, cache, no_cache: bool) -> dict | None:
        """The cache key parts of a first turn, None = bypass (neither read nor written)."""
        rt = self.runtime
        if cache is None or store is None or no_cache:
            return None
        if api.cache.contains_pii(question):        # the raw question (module global: the 3b seam)
            return None
        if os.environ.get("FAULTS") or rt.settings.llm_faults:
            return None
        if rt.memory is not None and await asyncio.to_thread(rt.memory.active, key_id):
            return None                             # the answer may use the key's personal facts
        return api.cache.cache_parts(rt, question)

    async def _hit(self, value: dict, question: str, key_id: str, trace_id: str, store) -> dict:
        """A new session of this key from the cached snapshot, saved; the cached response with its id."""
        rt = self.runtime
        snap = dict(value["session_snapshot"])
        if len(snap.get("user_messages") or []) != 1:
            raise ValueError("a cached session snapshot holds exactly one user turn")
        snap["user_messages"] = [question]          # the requester's own words: the taint check of turn 2
        history = [dict(m) for m in snap.get("history") or []]
        for m in history:
            if m.get("role") == "user":
                m["content"] = question
        snap["history"] = history
        session = rt.new_session(key_id)
        record = SessionRecord.model_validate({**snap, "session_id": session.session_id, "key_id": key_id})
        session = record.session(memory=rt.memory, today=rt.today)
        await store.save(session)
        response = {**value["response"], "session_id": session.session_id, "trace_id": trace_id,
                    "user_turn_id": session.user_turn_id}
        return {"cache": "hit", "response": response, "session_id": session.session_id}

    @staticmethod
    async def _after_turn(store, limiter, key_id: str, session, trace: dict, cache=None, parts=None) -> None:
        """Session save (not after llm_error), then the cache write (a cacheable miss only), then the budget
        charge, which runs even if the save failed: the money is spent either way."""
        try:
            if store is not None and not str(trace.get("stop") or "").startswith("llm_error"):
                await store.save(session)
            if cache is not None and parts is not None and uncacheable_reason(trace) is None:
                response = to_response(trace, trace.get("trace_id") or "").model_dump()
                for k in REQUEST_FIELDS:
                    response.pop(k, None)
                await cache.set(parts, {"response": response, "session_snapshot": session_snapshot(session)})
        finally:
            if limiter is not None:
                await limiter.charge(key_id, trace)

    async def _turn(self, session, question: str, trace_id: str, llm, hooks: dict | None = None) -> dict:
        rt = self.runtime
        registry = rt.registry(session)
        guard = Guard(session, registry, rt.settings.autonomy)     # confirm=None -> agent.guard.deny
        system = rt.system_prompt(rt.today())
        extra = {"hooks": hooks} if hooks is not None else {}
        trace = await arun_turn(session, llm, question, registry, rt.specs(registry), system, rt.limits,
                                guard=guard, **extra, **rt.turn_kwargs())
        trace["trace_id"] = trace_id
        return trace
