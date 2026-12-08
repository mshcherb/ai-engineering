"""POST /v1/ask: one question -> one answer (JSON). POST /v1/ask/stream: the same as Server-Sent Events (A10).

X-Cache on every 200: hit (answered from the response cache, the model not called), miss (looked up, not found)
or bypass (not looked up: a session turn, PII, faults, no_cache, ...), stale (both models down: the stale copy).
Fallback (3b B8, plan §2.7): the model is api.deps.get_llm's FallbackLLM. The primary failed and the backup run
answered -> 200 with "fallback": "backup" and X-Fallback: backup; both failed -> the stale copy of the cache key
(200, "degraded": true, X-Degraded: stale-cache, X-Cache: stale) or 503 model_unavailable + Retry-After. On the
stream both are fields of `done`; without a stale copy it is `event: error` with retry_after.

The stream runs the same pipeline (AgentService.prepare + run = handle). Everything that can refuse the request
(401 key, 422 body / length, 503 not ready / Redis, 429 rate / budget, 404 / 409 session) and the cache lookup
happen BEFORE the response starts, so they stay ErrorBody JSON and X-Cache is a header. Then 200
text/event-stream, one `event: <name>` + one `data: <json>` line per event, blank-line separated:
    meta     {trace_id, session_id, cache}; the TTFT of the event ends here (plan §2.11)
    step     one per model step / tool call (agent.loop hooks: names and statuses, never a tool's output)
    token    {"text": piece} of the final answer; joined == done.answer. The TTFT of the token ends at the first
    done     the AskResponse fields (fallback, degraded included) + "warnings": [..]
    error    instead of done: {error, message, retry_after}; both models down and no stale copy, or the primary's
             stream broke after its first piece (§2.7 item 4: no switch then) -> model_unavailable
The turn is started as a task before the response (StreamedTurn) and feeds an asyncio.Queue through the hooks; the
after-turn work (session save, cache write, budget charge, unlock) is the service's, as for /v1/ask. When the client
goes away the turn is NOT cancelled (the tokens are spent; the budget, session and cache must stay consistent): its
events are dropped and it finishes detached, held in app.state.turn_tasks; only app shutdown cancels it (after
SHUTDOWN_TURNS_S, drain_turns). Partial answers (a limit) and cache hits are sent as one token.
trace["ttft_event_ms"] / trace["ttft_token_ms"]: ms since the request came in (request.state.t0), for the
observability of 3b.
"""
import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from api.cache import ResponseCache
from api.deps import ApiError, get_llm, get_redis, get_service, get_settings, require_key
from api.limits import Limiter
from api.pending import PendingStore
from api.schemas import AskRequest, AskResponse, to_response
from api.sessions import SessionStore
from obs import metrics as obs_metrics

router = APIRouter()
log = logging.getLogger("api")

MODEL_UNAVAILABLE = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"
STORAGE_UNAVAILABLE = "storage temporarily unavailable, retry later"
SHUTDOWN_TURNS_S = 5.0         # app shutdown: how long detached stream turns may still run
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def precheck(body: AskRequest, request: Request, settings) -> None:
    """The route's own check before the service: runtime readiness (503, a generic reason only). Length, limits
    and session ownership are AgentService.admit's (one admission path for every endpoint)."""
    precheck_ready(request, settings)


def precheck_ready(request: Request, settings) -> None:
    """503 not_ready while the runtime warms up or after its start failed (a generic reason only)."""
    ready, why = request.app.state.runtime.status()
    if not ready:
        raise ApiError(503, "not_ready", f"the service is not ready ({why})",
                       {"Retry-After": str(settings.retry_after_s)})


def stores(rds, settings) -> dict:
    return dict(store=SessionStore(rds, settings.session.ttl_s, settings.session.lock_ttl_ms),
                limiter=Limiter(rds, settings),
                cache=ResponseCache(rds, settings.cache.ttl_s, settings.cache.stale_ttl_s),
                pending=PendingStore(rds))


@router.post("/v1/ask", response_model=AskResponse)
async def ask(body: AskRequest, request: Request, response: Response, key_id: str = Depends(require_key),
              settings=Depends(get_settings), llm=Depends(get_llm), service=Depends(get_service),
              rds=Depends(get_redis)) -> AskResponse:
    precheck(body, request, settings)
    trace_id = request.state.trace_id
    trace = await service.handle(body.question, key_id, trace_id, llm, session_id=body.session_id,
                                 no_cache=body.no_cache, **stores(rds, settings))
    if trace.get("cache") in ("hit", "stale"):                 # stale: both models down, degraded answer
        response.headers["X-Cache"] = trace["cache"]
        if trace.get("degraded"):
            response.headers["X-Degraded"] = "stale-cache"
        return AskResponse.model_validate(trace["response"])
    if str(trace.get("stop") or "").startswith("llm_error"):   # both runs failed and no stale copy
        raise ApiError(503, "model_unavailable", MODEL_UNAVAILABLE, {"Retry-After": str(settings.retry_after_s)})
    response.headers["X-Cache"] = trace.get("cache") or "bypass"
    if trace.get("fallback"):
        response.headers["X-Fallback"] = trace["fallback"]
    return to_response(trace, trace_id)


@router.post("/v1/ask/stream", response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}},
                              "description": "events meta, step*, token+, done | error"}})
async def ask_stream(body: AskRequest, request: Request, key_id: str = Depends(require_key),
                     settings=Depends(get_settings), llm=Depends(get_llm), service=Depends(get_service),
                     rds=Depends(get_redis)) -> StreamingResponse:
    precheck(body, request, settings)
    trace_id = request.state.trace_id
    t0 = getattr(request.state, "t0", None) or time.perf_counter()
    turn = await service.prepare(body.question, key_id, trace_id, session_id=body.session_id,
                                 no_cache=body.no_cache, **stores(rds, settings))
    if turn.hit is not None:
        events = hit_events(turn)
    else:
        events = turn_events(start_turn(request.app, service, turn, llm, t0, rds), turn, settings)
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={**SSE_HEADERS, "X-Cache": turn.cache_label})


class StreamedTurn:
    """The turn of one SSE request, started as a task BEFORE the response (so it runs, and frees its session lock,
    even if the body is never iterated). Its hooks feed `queue` while somebody listens; after a disconnect the
    events are dropped and the task runs on to the end (session save, cache write, budget charge, unlock: the
    tokens are spent anyway). The task is held in app.state.turn_tasks until it is done (the lifespan waits for
    or cancels the remaining ones at shutdown)."""

    def __init__(self, t0: float):
        self.t0 = t0
        self.queue: asyncio.Queue = asyncio.Queue()
        self.timing = {"ttft_event_ms": None, "ttft_token_ms": None}
        self.streamed: list[str] = []
        self.listening = True
        self.task: asyncio.Task | None = None

    def ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def on_event(self, name: str, data: dict) -> None:
        if self.listening:
            self.queue.put_nowait(("step", data))

    def on_delta(self, piece: str) -> None:
        if self.timing["ttft_token_ms"] is None:
            self.timing["ttft_token_ms"] = self.ms()
        if self.listening:
            self.streamed.append(piece)
            self.queue.put_nowait(("token", {"text": piece}))

    def finished(self, task: asyncio.Task) -> None:
        if self.listening:
            self.queue.put_nowait(None)
        elif not task.cancelled() and task.exception() is not None:      # detached: nobody else will see it
            e = task.exception()
            log.error("detached stream turn failed: %s: %s", type(e).__name__, e, exc_info=e)


async def run_detachable(service, turn, llm, st: StreamedTurn, rds) -> dict:
    """service.run, then the metrics the turn recorded after its request was already measured (a detached turn
    whose client left; obs.metrics.flush_late: a no-op while the request is still open)."""
    try:
        return await service.run(turn, llm, hooks={"on_event": st.on_event, "on_delta": st.on_delta},
                                 trace_extra=st.timing)
    finally:
        await obs_metrics.flush_late(rds)


def start_turn(app, service, turn, llm, t0: float, rds=None) -> StreamedTurn:
    st = StreamedTurn(t0)
    st.task = asyncio.create_task(run_detachable(service, turn, llm, st, rds))
    tasks = app.state.turn_tasks
    tasks.add(st.task)                                  # a strong reference: the loop keeps only weak ones
    st.task.add_done_callback(tasks.discard)
    st.task.add_done_callback(st.finished)
    return st


def sse(name: str, data) -> str:
    """One event: `event:` and a single `data:` line (json.dumps never writes a raw newline), then a blank line."""
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def meta(turn) -> str:
    return sse("meta", {"trace_id": turn.trace_id, "session_id": turn.session_id, "cache": turn.cache_label})


def done(response: AskResponse, warnings: list[str]) -> str:
    return sse("done", {**response.model_dump(), "warnings": warnings})


async def hit_events(turn):
    """A cache hit: the cached answer as one token; the model is not called."""
    response = AskResponse.model_validate(turn.hit["response"])
    yield meta(turn)
    yield sse("token", {"text": response.answer})
    yield done(response, [])


async def turn_events(st: StreamedTurn, turn, settings):
    """meta, then the step / token events of the running turn, then done or error. If the client goes away (the
    generator is closed or cancelled) the turn is NOT cancelled: it is detached and finishes on its own."""
    try:
        yield meta(turn)
        st.timing["ttft_event_ms"] = st.ms()
        while (item := await st.queue.get()) is not None:
            yield sse(*item)
        try:
            trace = st.task.result()
        except ApiError as e:                                   # e.g. 409: the session lock was lost in the turn
            yield sse("error", {"error": e.error, "message": e.message, "retry_after": None})
            return
        except RedisError as e:
            log.error("redis error in the stream (trace_id %s): %s", turn.trace_id, type(e).__name__)
            yield sse("error", {"error": "unavailable", "message": STORAGE_UNAVAILABLE,
                                "retry_after": settings.retry_after_s})
            return
        except Exception:                                       # noqa: BLE001 - the status (200) is already sent
            log.exception("unhandled error in the stream (trace_id %s)", turn.trace_id)
            yield sse("error", {"error": "internal_error", "message": "internal error", "retry_after": None})
            return
        if trace.get("cache") == "stale":                      # both models down: the stale copy, as one token
            response = AskResponse.model_validate(trace["response"])
            yield sse("token", {"text": response.answer})
            yield done(response, ["both models are unavailable: this is an earlier cached answer"])
            return
        trace["ttft_event_ms"] = st.timing["ttft_event_ms"]    # the turn may have ended before meta went out
        if str(trace.get("stop") or "").startswith("llm_error"):   # both runs failed (backup tried), no stale copy
            yield sse("error", {"error": "model_unavailable", "message": MODEL_UNAVAILABLE,
                                "retry_after": settings.retry_after_s})
            return
        response = to_response(trace, turn.trace_id)
        warnings = []
        if not st.streamed:                                     # a partial answer (final_call / code): one token
            trace["ttft_token_ms"] = st.ms()
            yield sse("token", {"text": response.answer})
        elif "".join(st.streamed) != response.answer:           # agent.loop guarantees equality; never silent
            log.error("streamed text differs from the answer (trace_id %s)", turn.trace_id)
            warnings.append("the streamed text differs from the final answer; the answer in this event is final")
        yield done(response, warnings)
    finally:
        st.listening = False                                    # client gone: drop further events, keep the turn
        if not st.task.done():
            log.info("stream client left (trace_id %s): the turn finishes detached", turn.trace_id)


async def drain_turns(tasks: set, timeout_s: float) -> None:
    """App shutdown: wait up to timeout_s for the detached stream turns, then cancel the rest (their `finally`
    still unlocks the session)."""
    pending = [t for t in tasks if not t.done()]
    if not pending:
        return
    _, late = await asyncio.wait(pending, timeout=timeout_s)
    for t in late:
        t.cancel()
    if late:
        log.warning("shutdown: %d stream turn(s) cancelled after %.1f s", len(late), timeout_s)
        await asyncio.gather(*late, return_exceptions=True)
