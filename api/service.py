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
Later steps slot in here, in this order (plan §1.2): input guardrails (before the limits), cache (A9, after the
limits), SSE hooks on_event / on_delta (A10), FallbackLLM, output guardrails, pending actions, trace emit and
metrics (3b).
"""
from agent.guard import Guard
from agent.loop import arun_turn
from api.deps import ApiError

SESSION_NOT_FOUND = "session not found"
SESSION_BUSY = "the session is answering another question; retry when it is done"


class AgentService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def handle(self, question: str, key_id: str, trace_id: str, llm, store=None,
                     session_id: str | None = None, limiter=None) -> dict:
        """One user turn -> the HW3 trace (answer, stop, usage, ...) with session_id / user_turn_id.
        store: api.sessions.SessionStore (None = a throwaway session, nothing kept; session_id must be None then).
        limiter: api.limits.Limiter (None = no rate limit / budget, e.g. unit tests of the turn itself).
        The guard has no person to ask yet: under autonomy "confirm" a side effect is declined (pending/confirm
        through the API comes in 3b); "read_only" refuses it outright."""
        rt = self.runtime
        if limiter is not None:
            await limiter.check(key_id)                 # rate, then budget: before the session and the model
        if session_id is None:
            session = rt.new_session(key_id)            # nobody else knows its id yet: no lock needed
            trace = await self._turn(session, question, trace_id, llm)
            await self._after_turn(store, limiter, key_id, session, trace)
            return trace
        if store is None:
            raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        # ownership first, so a foreign key learns nothing (not even "busy") about another key's session
        if await store.load(session_id, key_id) is None:
            raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        token = await store.lock(session_id)
        if token is None:
            raise ApiError(409, "session_busy", SESSION_BUSY)
        try:
            session = await store.load(session_id, key_id, memory=rt.memory, today=rt.today)   # fresh, under lock
            if session is None:                         # expired between the check and the lock
                raise ApiError(404, "not_found", SESSION_NOT_FOUND)
            trace = await self._turn(session, question, trace_id, llm)
            await self._after_turn(store, limiter, key_id, session, trace)
            return trace
        finally:
            await store.unlock(session_id, token)

    @staticmethod
    async def _after_turn(store, limiter, key_id: str, session, trace: dict) -> None:
        """Session save (not after llm_error), then the budget charge, which runs even if the save failed: the
        money is spent either way."""
        try:
            if store is not None and not str(trace.get("stop") or "").startswith("llm_error"):
                await store.save(session)
        finally:
            if limiter is not None:
                await limiter.charge(key_id, trace)

    async def _turn(self, session, question: str, trace_id: str, llm) -> dict:
        rt = self.runtime
        registry = rt.registry(session)
        guard = Guard(session, registry, rt.settings.autonomy)     # confirm=None -> agent.guard.deny
        system = rt.system_prompt(rt.today())
        trace = await arun_turn(session, llm, question, registry, rt.specs(registry), system, rt.limits,
                                guard=guard, **rt.turn_kwargs())
        trace["trace_id"] = trace_id
        return trace
