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
Admission (review F8): admit() is the ONE admission path of /v1/ask, /v1/ask/stream and /v1/jobs (prepare() calls
it; the jobs route calls it before the enqueue): question length (422), the PII mask (B1), the injection check (B2:
400 guardrail_blocked), limits (429), session ownership (404). The same refusals in the same order on every endpoint.
PII (3b B1, plan §2.8): admit() returns the MASKED question (guardrails.pii); everything after it (cache key,
session, model, arq job args) sees only masks. Tool results are masked by the loop's `redact` hook before the
model and the trace see them; the finished trace (answer included) is masked as a whole; the session is masked by
SessionStore before it is written. trace["pii_types"] / trace["pii_counts"]: what was masked in the turn (input,
tool results, answer), counting everything; trace["pii_input_types"] / trace["pii_output_types"]: the question's
and the answer's part (the answer mask + the output check). A turn with PII in the question or the answer is not
cached (uncacheable_reason), a question with PII (or its masks) is not even looked up. PII found only in tool
results does not stop caching: it is masked before the model sees it (Q7), so it cannot reach the answer (plan §2.2
row 5 = requests with PII; 3b smoke: an EDGAR url once counted as a CARD and blocked a plain question's cache).
Charging (review F3): the turn's running totals are reachable before it ends (agent.loop live["trace"]), and run()
charges the budget exactly once in `finally`: also a turn that was cancelled (client gone, shutdown, job timeout)
or raised after a model call.
Injection (3b B2, plan §2.9, Q6): admit() runs guardrails.injection.check_input on the (masked) question; any rule
-> 400 guardrail_blocked with a generic message (no rule id in the body; the rules go to the log), before the limits,
so the model is never called and nothing is counted or queued. Tool results of the document tools are annotated,
never blocked: the loop's doc_check hook (guardrails.injection.doc_check) puts a SECURITY NOTICE in front of a
document with an embedded instruction in the model's copy; trace["guardrails"]["doc_check"] records it. The side
effects stay guarded in code (taint check, the person's yes).
Fencing (review F13): a loaded session is saved with its lock token (SessionStore.save(token=...)); a turn that
outlived its lock does not overwrite the session -> 409 session_busy (the turn is still charged).
Pending actions (3b B4, plan §2.4, D5): with a pending store (api.pending.PendingStore) and a session store, the
guard's confirm answers agent.guard.PENDING: a side-effect call that passes the taint and source checks is not run
(outcome "pending"); after the session is saved, every distinct pending call becomes ae:pending:{id} (args masked)
and trace["pending"] = [PendingAction fields] -> AskResponse.pending_action(s). Such a turn is never cached
(uncacheable_reason: side effect). Without a store (a throwaway session) the guard declines as before. confirm()
is the second phase (POST /v1/actions/{id}/confirm).
Fallback (3b B8, plan §2.7, D6): the routes hand in an agent.llm.FallbackLLM (primary run, then the backup run on a
transient error); a backup answer is trace["fallback"] = "backup" (never cached). When both runs failed (stop
llm_error) and the request could have been answered from the cache (a first turn of a new session without no_cache,
PII or the key's memory facts), run() answers the STALE copy of the same key (ae:stale:v1:{h}) instead:
{"cache": "stale", "degraded": True, "response": ..., "session_id": ...} with a new session of the requesting key
(as a hit). Active FAULTS / LLM_FAULTS skip the fresh copy (neither read nor written) but not the stale one: the
degradation itself is what LLM_FAULTS demonstrates. No stale copy -> the trace with stop llm_error (the routes
answer 503 model_unavailable + Retry-After, the job "failed").
Trace (3b B5, plan §2.5): the stages open obs.trace spans (guardrail.input, limits, session, cache, guardrail.document;
the loop: model, tool; search_docs: search.*), and note the request summary (stop, tokens, $, cache, degraded,
pii_types, blocked_rule) that the root (API middleware / worker) writes as the `request` span; confirm() writes
the action.confirm span. Spans are masked by obs.trace before they are written.
Metrics (3b B6, plan §2.5): the stages note what the request metrics need into the request summary (pii_counts,
limit_rejected = rate | budget, answer_kind = obs.metrics.answer_kind); the document guardrail counts its hits
(ae_guardrail_blocks_total{stage="document"}); the root (API middleware / worker) records and flushes them
(obs.metrics.finish), then the alert is evaluated (B7).
Output check (3b B3, plan §2.9 "Output", §1.2): _turn runs guardrails.output.check on the final answer of every
turn that did not end in llm_error, BEFORE note_turn, the session save, the cache write and the response (JSON, job
result, SSE tokens): the checked answer replaces the raw one in the trace and in the session history (what the
model sees next turn); trace["warnings"] -> AskResponse.warnings; one `guardrail.output` span (status ok | flagged |
replaced, attrs rules / warnings), ae_guardrail_blocks_total{stage="output", rule} per rule, the request summary's
output_rules. A turn with any output rule fired is not cached (uncacheable_reason "output guardrail").
SSE meta before the first save (3a deferred item): run(before_save=...) awaits the route's hook (meta sent, or the
client gone, or a timeout) before the session save, so the client has the session_id before it can be used.
"""
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, NamedTuple

import api.cache
from agent.guard import PENDING, Guard
from agent.loop import aexecute, arun_turn
from api.deps import ApiError
from api.schemas import AskResponse, to_response
from api.sessions import SessionRecord
from guardrails import injection, output, pii
from obs import metrics as obs_metrics
from obs import trace as obs_trace

log = logging.getLogger("api.service")
SESSION_NOT_FOUND = "session not found"
SESSION_BUSY = "the session is answering another question; retry when it is done"
SESSION_LOST = "the session was taken over by another request during this turn; this turn was not saved"
ACTION_NOT_FOUND = "action not found"
ACTION_BLOCKED = "the action no longer passes the safety checks; it was not done"
ACTION_FAILED = "the action could not be done now; retry later"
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
    if trace.get("pii_input_types") or trace.get("pii_output_types"):   # plan §2.2 row 5: the question or the
        return "pii"                                                        # answer held PII (tool results: masked)
    if trace.get("partial") or trace.get("answer_source") not in (None, "model"):
        return "partial"
    if trace.get("fallback") or trace.get("degraded"):
        return "degraded"
    if trace.get("side_effect_attempts") or trace.get("pending"):
        return "side effect"
    if trace.get("memory_writes"):
        return "memory write"
    if trace.get("output_rules"):               # B3: the output check changed or flagged the answer
        return "output guardrail"
    if (trace.get("guardrails") or {}).get("doc_check"):   # 3b review N7: a document tool result held an
        return "document injection"                         # instruction (defence in depth: not served to others)
    if any(c.get("error_kind") in FAILED_TOOL_KINDS for c in trace.get("tool_calls") or []):
        return "tool failed"
    return None


def doc_check(tool: str, text):
    """guardrails.injection.doc_check with a `guardrail.document` span per checked document tool result (B5):
    status "flagged" with the rules, or "ok"."""
    if tool not in injection.DOC_TOOLS:
        return injection.doc_check(tool, text)
    with obs_trace.span("guardrail.document", tool=tool) as sp:
        out, rules = injection.doc_check(tool, text)
        sp.attrs["rules"] = list(rules)
        sp.status = "flagged" if rules else "ok"
    for rule in rules:
        obs_metrics.inc("ae_guardrail_blocks_total", stage="document", rule=rule)
    return out, rules


def note_turn(trace: dict, turn) -> None:
    """The turn's part of the request summary (obs.trace `request` span; obs.metrics: pii_counts = the masks put
    in during this request, answer_kind)."""
    counts = dict(trace.get("pii_counts") or turn.pii or {})
    if turn.pii_premasked:                      # a job's question came masked: its masks were counted at enqueue
        counts = {k: n - (turn.pii or {}).get(k, 0) for k, n in counts.items()}
        counts = {k: n for k, n in counts.items() if n > 0}
    obs_trace.note(pii_counts=counts, answer_kind=obs_metrics.answer_kind(trace))
    obs_trace.note(stop=trace.get("stop"), answer_source=trace.get("answer_source"),
                   tokens={"in": trace.get("tokens_in") or 0, "out": trace.get("tokens_out") or 0,
                           "cached": trace.get("cached_tokens") or 0},
                   usd_config=round(trace.get("usd") or 0.0, 8), usd_real=trace.get("usd_real"),
                   cache=trace.get("cache") or turn.cache_label, degraded=bool(trace.get("degraded")),
                   fallback=trace.get("fallback"),
                   pii_types=trace.get("pii_types") or sorted(turn.pii or {}),
                   session_id=getattr(turn.session, "session_id", None), user_turn_id=trace.get("user_turn_id"),
                   **{k: trace[k] for k in ("ttft_event_ms", "ttft_token_ms") if trace.get(k) is not None})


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
    cache_label: str = "bypass"                 # X-Cache: hit | miss | bypass (| stale: run() degraded)
    stale_cache: Any = None                     # where run() looks for the stale copy when both models are down
    stale_parts: dict | None = None
    hit: dict | None = None
    pii: dict | None = None                     # {type: count} masked in the question (admit, or masks it holds)
    pii_premasked: bool = False                 # the question came masked (a job): its masks are not new
    pending: Any = None                         # api.pending.PendingStore: side effects wait for the person

    @property
    def session_id(self) -> str | None:
        return self.hit["session_id"] if self.hit is not None else self.session.session_id


class Admitted(NamedTuple):
    """What admit() lets through: the question with its PII masked, and {type: count} of the masks it put in."""
    question: str
    pii: dict


class AgentService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def handle(self, question: str, key_id: str, trace_id: str, llm, store=None,
                     session_id: str | None = None, limiter=None, cache=None, no_cache: bool = False,
                     hooks: dict | None = None, pending=None) -> dict:
        """One user turn -> the HW3 trace (answer, stop, usage, ...) with session_id / user_turn_id.
        store: api.sessions.SessionStore (None = a throwaway session, nothing kept; session_id must be None then).
        limiter: api.limits.Limiter (None = no rate limit / budget, e.g. unit tests of the turn itself).
        cache: api.cache.ResponseCache (None = no cache). The result says trace["cache"] = hit | miss | bypass;
        a hit is {"cache": "hit", "response": AskResponse fields} (no turn ran).
        hooks: on_event / on_delta for the turn (agent.loop.arun_agent; the SSE route), None = none.
        = prepare() then run(): the SSE route calls the two apart, so its refusals come before the stream.
        pending: api.pending.PendingStore. With it (and a store) a side effect under autonomy "confirm" becomes a
        pending action (B4); without it the guard declines it; "read_only" refuses it outright."""
        turn = await self.prepare(question, key_id, trace_id, store=store, session_id=session_id,
                                  limiter=limiter, cache=cache, no_cache=no_cache, pending=pending)
        if turn.hit is not None:
            return turn.hit
        return await self.run(turn, llm, hooks=hooks)

    async def admit(self, question: str, key_id: str, session_id: str | None = None, *, limiter=None,
                    store=None) -> Admitted:
        """The ONE admission path of /v1/ask, /v1/ask/stream and /v1/jobs (plan §1.2 order), before the cache,
        the session lock and the model:
          1. question length: Settings.max_question_chars -> 422 invalid_request;
          2. input guardrails: the PII mask of the question (B1, guardrails.pii), then the injection check (B2,
             guardrails.injection.check_input -> 400 guardrail_blocked), before the limits, so a blocked request
             costs no rate / budget and never reaches the model;
          3. limits: rate, then budget -> 429 (limiter None = none; the worker's JobLimiter = budget only);
          4. session ownership: a session_id that is not this key's (or unknown) -> 404 not_found; a foreign key
             learns nothing (not even "busy") about another key's session.
        Raises ApiError (or a RedisError -> 503); returns Admitted(masked question, PII counts) when admitted:
        the caller goes on with the MASKED question only."""
        max_chars = self.runtime.settings.max_question_chars
        if len(question) > max_chars:
            raise ApiError(422, "invalid_request", f"question: at most {max_chars} characters")
        with obs_trace.span("guardrail.input") as sp:
            masked, counts = pii.mask(question)         # before the cache key, session, model and job args
            verdict = injection.check_input(masked)
            sp.attrs.update(pii_types=sorted(counts), rules=list(verdict.rules))
            obs_trace.note(pii_types=sorted(counts), pii_counts=dict(counts))
            if verdict.blocked:                         # Q6: 400, the model is not called; rules: log and trace
                log.warning("input refused by the injection guardrail: rules %s (key %s)", ",".join(verdict.rules),
                            key_id)
                sp.status = "blocked"
                obs_trace.note(blocked_rule=",".join(verdict.rules), status="blocked", stop="guardrail_input")
                raise ApiError(400, "guardrail_blocked", injection.BLOCKED_MESSAGE)
        if limiter is not None:
            with obs_trace.span("limits"):
                try:
                    await limiter.check(key_id)         # rate, then budget: before the session and the model
                except ApiError as e:
                    if e.status == 429:                 # B6: ae_ratelimit_rejections_total{reason}
                        obs_trace.note(limit_rejected="budget" if e.error == "budget_exhausted" else "rate")
                    raise
        if session_id is not None:
            with obs_trace.span("session", op="owner"):
                if store is None or await store.load(session_id, key_id) is None:
                    raise ApiError(404, "not_found", SESSION_NOT_FOUND)
        return Admitted(masked, counts)

    async def prepare(self, question: str, key_id: str, trace_id: str, store=None, session_id: str | None = None,
                      limiter=None, cache=None, no_cache: bool = False, pending=None) -> PreparedTurn:
        """Everything before the model: admit() (length 422, PII mask, limits 429, ownership 404), cache lookup (a
        hit is answered here: its new session is saved), the session (new; or loaded and locked 409). From admit()
        on only the masked question is used."""
        rt = self.runtime
        question, counts = await self.admit(question, key_id, session_id, limiter=limiter, store=store)
        turn = PreparedTurn(question, key_id, trace_id, store=store, limiter=limiter,
                            pii=counts or pii.masks_in(question),       # a job's question comes masked already
                            pii_premasked=not counts and bool(pii.masks_in(question)),
                            pending=pending if store is not None else None)
        if session_id is None:
            with obs_trace.span("cache") as sp:
                parts, fresh = await self._cache_parts(question, key_id, store, cache, no_cache)
                if parts is not None:
                    turn.stale_cache, turn.stale_parts = cache, parts    # degradation only (D6)
                if fresh:
                    value = await cache.get(parts)
                    if value is not None:
                        try:
                            turn.hit = await self._hit(value, question, key_id, trace_id, store)
                            turn.cache_label = "hit"
                        except (ValueError, TypeError, KeyError, AttributeError) as e:   # unusable value: a miss
                            await cache.drop(parts, type(e).__name__)
                    if turn.hit is None:
                        turn.cache, turn.parts, turn.cache_label = cache, parts, "miss"
                sp.attrs["result"] = turn.cache_label
            obs_trace.note(cache=turn.cache_label)
            if turn.hit is not None:
                obs_trace.note(stop=turn.hit["response"].get("stop"), answer_source="cache",
                               session_id=turn.hit["session_id"],
                               answer_kind=obs_metrics.answer_kind({**turn.hit["response"], "answer_source": "cache"}))
                return turn
            with obs_trace.span("session", session="new"):
                turn.session = rt.new_session(key_id)   # nobody else knows its id yet: no lock needed
            return turn
        obs_trace.add_span("cache", duration_ms=0.0, attrs={"result": "bypass", "reason": "session turn"})
        obs_trace.note(cache="bypass")
        with obs_trace.span("session", session="loaded"):
            token = await store.lock(session_id)
            if token is None:
                raise ApiError(409, "session_busy", SESSION_BUSY)
            turn.lock_token, turn.locked_id = token, session_id
            try:
                session = await store.load(session_id, key_id, memory=rt.memory, today=rt.today)  # under lock
                if session is None:                     # expired between the check and the lock
                    raise ApiError(404, "not_found", SESSION_NOT_FOUND)
            except BaseException:
                await self.release(turn)
                raise
        turn.session = session                          # a turn >= 2 depends on the history: never cached
        return turn

    async def run(self, turn: PreparedTurn, llm, hooks: dict | None = None,
                  trace_extra: dict | None = None, before_save=None) -> dict:
        """The turn of a prepared (not hit) request (its answer output-checked), then the after-turn work (session
        save, cache write, budget charge); the session lock is released in `finally`, also when the task is
        cancelled (SSE client gone). trace_extra: fields merged into the trace before the after-turn work.
        before_save: an async callable awaited before the session save (the SSE route: until `meta` is sent)."""
        if turn.hit is not None:
            raise ValueError("a cache hit has no turn to run")
        live: dict = {}                     # live["trace"]: the turn's running totals (agent.loop arun_agent)
        trace = None
        try:
            trace = await self._turn(turn.session, turn.question, turn.trace_id, llm, hooks, live=live,
                                     pii_in=turn.pii, ask_later=turn.pending is not None)
            trace["cache"] = turn.cache_label
            if trace_extra:
                trace.update(trace_extra)
            note_turn(trace, turn)
            if before_save is not None:
                await before_save()
            await self._after_turn(turn.store, turn.session, trace, cache=turn.cache, parts=turn.parts,
                                   token=turn.lock_token)
            if str(trace.get("stop") or "").startswith("llm_error"):
                degraded = await self._degrade(turn, trace)
                if degraded is not None:
                    obs_trace.note(cache="stale", degraded=True, answer_source="stale_cache",
                                   session_id=degraded["session_id"], answer_kind="degraded")
                    return degraded
            await self._pending(turn, trace)
            if trace.get("pending"):
                obs_trace.note(pending=[p["action_id"] for p in trace["pending"]])
            return trace
        finally:
            if trace is None:                   # cancelled or raised mid-turn: what it consumed so far
                note_turn({**(live.get("trace") or {}), "stop": (live.get("trace") or {}).get("stop") or "aborted"},
                          turn)
            try:
                if turn.limiter is not None:    # exactly once, whatever happened: the money is spent either way
                    await turn.limiter.charge(turn.key_id, live.get("trace") or {})
            finally:
                await self.release(turn)

    async def _degrade(self, turn: PreparedTurn, trace: dict) -> dict | None:
        """Both models failed: the stale copy of this request's cache key as a degraded answer (a new session of the
        key from its snapshot, as a hit), None = no usable stale copy (-> 503). trace: the failed turn (kept for the
        trace emit of B5 under "failed_trace")."""
        if turn.stale_cache is None or turn.stale_parts is None:
            return None
        value = await turn.stale_cache.get_stale(turn.stale_parts)
        if value is None:
            return None
        try:
            out = await self._hit(value, turn.question, turn.key_id, turn.trace_id, turn.store)
        except (ValueError, TypeError, KeyError, AttributeError) as e:      # an unusable stale value: 503 as without
            log.error("stale cache copy unusable (%s; trace_id %s): 503", type(e).__name__, turn.trace_id)
            return None
        log.warning("both models down (%s): the stale cache copy answers (trace_id %s)",
                    str(trace.get("stop"))[:120], turn.trace_id)
        out["response"].update(degraded=True, fallback=None)
        out.update(cache="stale", degraded=True, failed_trace=trace)
        return out

    @staticmethod
    async def _pending(turn: PreparedTurn, trace: dict) -> None:
        """After the session is saved: one ae:pending:{id} per distinct pending call of the turn (tool + ticker / args)
        -> trace["pending"] = [PendingAction fields]. Not after llm_error (the turn was not saved)."""
        if turn.pending is None or str(trace.get("stop") or "").startswith("llm_error"):
            return
        seen, out = set(), []
        for a in trace.get("side_effect_attempts") or []:
            if a.get("outcome") != "pending" or not isinstance(a.get("args"), dict):
                continue
            ident = (a["name"], json.dumps(a["args"], sort_keys=True, ensure_ascii=False))
            if ident in seen:
                continue
            seen.add(ident)
            rec = await turn.pending.create(turn.key_id, turn.session.session_id, trace["user_turn_id"], a["name"],
                                            a["args"])
            out.append({"action_id": rec["action_id"], "tool": rec["tool"], "args": rec["args"],
                        "expires_in_s": turn.pending.expires_in_s(rec)})
        if out:
            trace["pending"] = out

    async def confirm(self, action_id: str, approve: bool, key_id: str, trace_id: str, store, pending) -> dict:
        """The second phase of a side effect (plan §2.4, D5): POST /v1/actions/{id}/confirm -> ConfirmResponse fields.
          1. take the action (GET + GETDEL): another key's, expired, used or unknown id -> 404 not_found;
          2. lock its session (busy -> 409 session_busy, the action is put back for a retry); the session is
             loaded fresh under the lock (gone -> 404);
          3. approve=false -> a decline note in the history, nothing runs;
          4. approve=true -> agent.guard.Guard with a confirm that says yes, the session's user_turn_id set to the
             action's turn (the idempotency key of the write), agent.loop.aexecute: the guard re-checks autonomy,
             taint and sources -> 409 action_blocked when they fail (the action is used up); a tool error ->
             503 action_failed (the action is put back: the write is idempotent, a retry is safe);
          5. the result as a note in the history (session saved, fenced by the lock), and one action.confirm span
             (obs.trace, masked). The session's own turn counter is not changed."""
        rt = self.runtime
        t0 = time.perf_counter()
        rec = await pending.take(action_id, key_id)
        if rec is None:
            raise ApiError(404, "not_found", ACTION_NOT_FOUND)
        sid, tool_name, args = rec["session_id"], rec["tool"], rec["args"]
        token = await store.lock(sid)
        if token is None:
            await pending.put_back(rec)
            raise ApiError(409, "session_busy", SESSION_BUSY)
        outcome, result = "declined", None
        try:
            session = await store.load(sid, key_id, memory=rt.memory, today=rt.today)
            if session is None:
                outcome = "no_session"
                raise ApiError(404, "not_found", ACTION_NOT_FOUND)
            what = f"{tool_name}" + (f" (ticker {args['ticker']})" if args.get("ticker") else "")
            if not approve:
                note = f"[The user declined the pending action {what}; it was NOT done.]"
            else:
                registry = rt.registry(session)
                tool = registry.get(tool_name)
                if tool is None or not tool.meta.get("side_effect"):
                    outcome = "not_an_action"
                    raise ApiError(409, "action_blocked", ACTION_BLOCKED)
                guard = Guard(session, registry, rt.settings.autonomy, confirm=lambda *_: True)
                own_turn, session.user_turn_id = session.user_turn_id, rec["turn"]
                try:
                    r = await aexecute(tool_name, json.dumps(args, ensure_ascii=False), registry, guard=guard,
                                       timeout=rt.acfg["tool_timeout_s"], retry=rt.acfg.get("retries"))
                finally:
                    session.user_turn_id = own_turn
                if r["status"] == "blocked":
                    outcome = r.get("guard") or r.get("error_kind") or "blocked"
                    log.warning("action %s refused at confirm: %s (trace_id %s)", action_id, outcome, trace_id)
                    raise ApiError(409, "action_blocked", ACTION_BLOCKED)
                if r["status"] != "ok":
                    outcome = f"error:{r.get('error_kind')}"
                    await pending.put_back(rec)
                    raise ApiError(503, "action_failed", ACTION_FAILED,
                                   {"Retry-After": str(rt.settings.retry_after_s)})
                result = pii.mask_obj(json.loads(r["result"]))
                outcome = "done"
                note = (f"[The user confirmed the pending action {what}: it was done, status "
                        f"{result.get('status', 'ok')}.]")
            session.history.append({"role": "assistant", "content": note})
            if not await store.save(session, token=token):
                log.error("session %s: lock lost during the confirm of %s (trace_id %s); note not saved",
                          sid, action_id, trace_id)
        finally:
            try:
                await store.unlock(sid, token)
            finally:
                obs_trace.add_span("action.confirm", duration_ms=(time.perf_counter() - t0) * 1000,
                                   start=time.time() - (time.perf_counter() - t0),
                                   status="ok" if outcome in ("done", "declined") else "error",
                                   attrs={"action_id": action_id, "session_id": sid, "turn": rec["turn"],
                                          "tool": tool_name, "args": args, "approve": approve, "outcome": outcome},
                                   trace_id=trace_id)                  # masked by obs.trace before writing
                obs_trace.note(stop=f"action_{outcome}", action_id=action_id, session_id=sid)
        return {"action_id": action_id, "status": "done" if approve else "declined", "tool": tool_name,
                "args": args, "result": result, "session_id": sid, "trace_id": trace_id}

    @staticmethod
    async def release(turn: PreparedTurn) -> None:
        """Unlock the turn's session if it holds the lock (idempotent)."""
        token, turn.lock_token = turn.lock_token, None
        if token is not None:
            await turn.store.unlock(turn.locked_id, token)

    async def _cache_parts(self, question: str, key_id: str, store, cache, no_cache: bool
                           ) -> tuple[dict | None, bool]:
        """(the cache key parts of a first turn, whether the FRESH copy may be read and written). (None, False) =
        bypass (nothing read or written, no stale copy either); (parts, False) with active FAULTS / LLM_FAULTS:
        the fresh copy is bypassed, the stale copy may still answer when both models are down (D6 demo)."""
        rt = self.runtime
        if cache is None or store is None or no_cache:
            return None, False
        if api.cache.contains_pii(question):        # PII or its masks (the question is masked by admit)
            return None, False
        if rt.memory is not None and await asyncio.to_thread(rt.memory.active, key_id):
            return None, False                      # the answer may use the key's personal facts
        parts = api.cache.cache_parts(rt, question)
        if os.environ.get("FAULTS") or rt.settings.llm_faults:
            return parts, False
        return parts, True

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
        response = {**value["response"], "session_id": session.session_id, "trace_id": trace_id,
                    "user_turn_id": session.user_turn_id}
        AskResponse.model_validate(response)        # an unusable cached response is a miss, before any save
        await store.save(session)
        return {"cache": "hit", "response": response, "session_id": session.session_id}

    @staticmethod
    async def _after_turn(store, session, trace: dict, cache=None, parts=None, token: str | None = None) -> None:
        """Session save (not after llm_error; fenced by the lock token of a loaded session), then the cache write
        (a cacheable miss only). The budget charge is run()'s, in its `finally`."""
        if store is not None and not str(trace.get("stop") or "").startswith("llm_error"):
            if not await store.save(session, token=token):
                log.error("session %s: lock lost during the turn (trace_id %s); not saved",
                          session.session_id, trace.get("trace_id"))
                raise ApiError(409, "session_busy", SESSION_LOST)
        if cache is not None and parts is not None and uncacheable_reason(trace) is None:
            response = to_response(trace, trace.get("trace_id") or "").model_dump()
            for k in REQUEST_FIELDS:
                response.pop(k, None)
            await cache.set(parts, {"response": response, "session_snapshot": session_snapshot(session)})

    async def _turn(self, session, question: str, trace_id: str, llm, hooks: dict | None = None,
                    live: dict | None = None, pii_in: dict | None = None, ask_later: bool = False) -> dict:
        """One turn of the agent with the PII redact hook and the injection doc_check hook (B2: document tools,
        annotate only) on tool results; -> the trace, masked as a whole
        (the answer first, so its counts are the output's), with pii_types / pii_counts of the whole turn."""
        rt = self.runtime
        counts = dict(pii_in or {})
        out_counts: dict[str, int] = {}                 # the answer's part of counts (uncacheable_reason)

        def redact(text: str) -> str:
            masked, c = pii.mask(text)
            pii.add_counts(counts, c)
            return masked
        registry = rt.registry(session)
        # ask_later (B4): the person answers through POST /v1/actions/{id}/confirm; else agent.guard.deny
        guard = Guard(session, registry, rt.settings.autonomy, confirm=(lambda *_: PENDING) if ask_later else None)
        system = rt.system_prompt(rt.today())
        extra = {"hooks": {**(hooks or {}), "redact": redact, "doc_check": doc_check}}
        if live is not None:
            extra["live"] = live
        trace = await arun_turn(session, llm, question, registry, rt.specs(registry), system, rt.limits,
                                guard=guard, **extra, **rt.turn_kwargs())
        if isinstance(trace.get("answer"), str):        # output: masked (B3 re-checks it)
            trace["answer"] = pii.mask_obj(trace["answer"], out_counts)
        trace = pii.mask_obj(trace)                     # steps, messages, ...: what B5 emits holds masks only
        if not str(trace.get("stop") or "").startswith("llm_error"):   # that answer never goes out
            self._check_output(session, trace, system, out_counts)
        pii.add_counts(counts, out_counts)
        trace["pii_counts"], trace["pii_types"] = counts, sorted(counts)
        trace["pii_input_types"], trace["pii_output_types"] = sorted(pii_in or {}), sorted(out_counts)
        trace["trace_id"] = trace_id
        return trace

    def _check_output(self, session, trace: dict, system: str, counts: dict) -> None:
        """B3: guardrails.output.check on the turn's answer (one guardrail.output span, metrics, summary); the
        checked answer replaces the raw one in the trace (answer, the last model step and message) and in the
        session history, before anything is saved, cached or sent."""
        raw = trace.get("answer")
        with obs_trace.span("guardrail.output") as sp:
            res = output.check(raw, system_prompt=system, max_chars=self.runtime.settings.answer_max_chars,
                               dangling=(trace.get("citations") or {}).get("dangling") or [],
                               side_effect_attempts=trace.get("side_effect_attempts") or [])
            sp.attrs.update(rules=list(res.rules), warnings=list(res.warnings))
            sp.status = "replaced" if res.replaced else ("flagged" if res.rules else "ok")
        pii.add_counts(counts, res.pii)
        trace["answer"], trace["warnings"] = res.answer, list(res.warnings)
        if res.rules:
            trace["output_rules"] = list(res.rules)
            obs_trace.note(output_rules=list(res.rules))
            log.warning("output check: rules %s (trace_id %s)", ",".join(res.rules), trace.get("trace_id"))
        for rule in res.rules:
            obs_metrics.inc("ae_guardrail_blocks_total", stage="output", rule=rule)
        if res.answer == raw or not raw:
            return
        for holder in (trace.get("messages") or [])[-1:] + (trace.get("steps") or [])[-1:]:
            if isinstance(holder, dict) and holder.get("content") == raw:
                holder["content"] = res.answer
        if session.history and session.history[-1].get("role") == "assistant":    # this turn's answer
            session.history[-1]["content"] = res.answer
