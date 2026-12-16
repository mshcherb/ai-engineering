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
    meta     {trace_id, session_id, cache}; ttft_event ends here (plan §2.11)
    step     one per model step / tool call, live (agent.loop hooks: names and statuses, never a tool's output)
    token    {"text": piece} of the CHECKED final answer, in small pieces (TOKEN_CHARS); joined == done.answer.
             ttft_token ends at the first one
    done     the AskResponse fields (fallback, degraded, warnings included); a stale answer adds its own warning
    error    instead of done: {error, message, retry_after}; both models down and no stale copy, or a
             non-transient model error (no switch) -> model_unavailable
Output check (B3, user decision at pause 2, variant A): nothing unchecked reaches the client. The model's pieces
(on_delta) are only counted here, never sent; the turn's answer is checked whole by guardrails.output inside
AgentService.run (before the session save and the cache write), and only then sent as token events. So
ttft_token = time to the first token of the checked text. Since the model's pieces never reach the client, a
primary stream that breaks with a transient error even after its first piece switches to the backup run (3c: the
loop drops the primary's held pieces via FallbackLLM's on_reset; guardrails.output docstring).
TTFT (plan §2.11, D17): ttft_event_ms (meta sent) and ttft_token_ms (first checked token sent), ms since the request
came in (request.state.t0), noted into the request summary when they happen (obs.trace `request` span ->
ae_ttft_seconds{kind=event|token}); also for a cache hit and a stale answer.
Order (3a deferred): the turn's session save waits until `meta` (with the session_id) was sent, or the client left,
or META_WAIT_S passed (a body never iterated): StreamedTurn.wait_meta is run()'s before_save.
The turn is started as a task before the response (StreamedTurn) and feeds an asyncio.Queue with its step events;
the after-turn work (session save, cache write, budget charge, unlock) is the service's, as for /v1/ask. When the
client goes away the turn is NOT cancelled (the tokens are spent; the budget, session and cache must stay
consistent): its events are dropped and it finishes detached, held in app.state.turn_tasks; only app shutdown
cancels it (after SHUTDOWN_TURNS_S, drain_turns).
"""
import asyncio
import json
import logging
import re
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
from obs import trace as obs_trace

router = APIRouter()
log = logging.getLogger("api")

MODEL_UNAVAILABLE = "Сервіс моделі тимчасово недоступний, спробуйте пізніше"
STORAGE_UNAVAILABLE = "storage temporarily unavailable, retry later"
SHUTDOWN_TURNS_S = 5.0         # app shutdown: how long detached stream turns may still run
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
TOKEN_CHARS = 32               # at most this many characters per token event (a longer word is split)
META_WAIT_S = 5.0              # the session save waits at most this long for `meta` to be sent
PIECE = re.compile(r"\s*\S+|\s+")


def precheck(body: AskRequest, request: Request, settings) -> None:
    """The route's own check before the service: runtime readiness (503, a generic reason only). Length, limits
    and session ownership are AgentService.admit's (one admission path for every endpoint)."""
    precheck_ready(request, settings)


def precheck_ready(request: Request, settings) -> None:
    """503 not_ready while the runtime warms up, after its start failed, or while its MCP server is down (it comes
    back in the background, so a refused request is never needed for that). A generic reason only."""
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
        events = hit_events(turn, t0)
    else:
        events = turn_events(start_turn(request.app, service, turn, llm, t0, rds), turn, settings)
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={**SSE_HEADERS, "X-Cache": turn.cache_label})


class StreamedTurn:
    """The turn of one SSE request, started as a task BEFORE the response (so it runs, and frees its session lock,
    even if the body is never iterated). Its step events feed `queue` while somebody listens; after a disconnect
    the events are dropped and the task runs on to the end (session save, cache write, budget charge, unlock: the
    tokens are spent anyway). The model's text pieces are NOT sent (B3 variant A): only counted; the checked answer
    is sent by turn_events. The task is held in app.state.turn_tasks until it is done (the lifespan waits for or
    cancels the remaining ones at shutdown)."""

    def __init__(self, t0: float):
        self.t0 = t0
        self.queue: asyncio.Queue = asyncio.Queue()
        self.timing = {"ttft_event_ms": None, "ttft_token_ms": None}
        self.model_pieces = 0                           # pieces the model streamed to the server (never sent)
        self.meta_sent = asyncio.Event()                # meta went out, or the client is gone
        self.listening = True
        self.task: asyncio.Task | None = None

    def ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def mark(self, kind: str) -> None:
        """ttft_{kind}_ms (event | token) once, into the request summary (request span, ae_ttft_seconds)."""
        mark_ttft(self.timing, kind, self.t0)

    def on_event(self, name: str, data: dict) -> None:
        if self.listening:
            self.queue.put_nowait(("step", data))

    def on_delta(self, piece: str) -> None:
        self.model_pieces += 1                          # buffered by the loop; the client gets the checked text

    async def wait_meta(self) -> None:
        """run()'s before_save: the session is saved only after `meta` (its session_id) was sent."""
        try:
            await asyncio.wait_for(self.meta_sent.wait(), META_WAIT_S)
        except TimeoutError:
            log.warning("stream: meta not sent within %.1f s; the session is saved anyway", META_WAIT_S)

    def finished(self, task: asyncio.Task) -> None:
        if self.listening:
            self.queue.put_nowait(None)
        elif not task.cancelled() and task.exception() is not None:      # detached: nobody else will see it
            e = task.exception()
            log.error("detached stream turn failed: %s: %s", type(e).__name__, e, exc_info=e)


def mark_ttft(timing: dict, kind: str, t0: float) -> None:
    key = f"ttft_{kind}_ms"
    if timing.get(key) is None:
        timing[key] = round((time.perf_counter() - t0) * 1000, 1)
        obs_trace.note(**{key: timing[key]})


def pieces(text: str, size: int = TOKEN_CHARS) -> list[str]:
    """The text in pieces of at most `size` characters, cut between words where possible; "".join == text."""
    out, cur = [], ""
    for w in PIECE.findall(text or ""):
        if cur and len(cur) + len(w) > size:
            out.append(cur)
            cur = ""
        while len(w) > size:
            out.append(w[:size])
            w = w[size:]
        cur += w
    if cur:
        out.append(cur)
    return out


async def run_detachable(service, turn, llm, st: StreamedTurn, rds) -> dict:
    """service.run, then the metrics the turn recorded after its request was already measured (a detached turn
    whose client left; obs.metrics.flush_late: a no-op while the request is still open)."""
    try:
        return await service.run(turn, llm, hooks={"on_event": st.on_event, "on_delta": st.on_delta},
                                 before_save=st.wait_meta)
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


def done(response: AskResponse, extra: list[str] | None = None) -> str:
    data = response.model_dump()
    data["warnings"] = [*data.get("warnings", []), *(extra or [])]
    return sse("done", data)


def tokens(text: str, timing: dict, t0: float):
    """The token events of a checked answer; ttft_token is marked when the first one is handed out."""
    for i, piece in enumerate(pieces(text)):
        if i == 0:
            mark_ttft(timing, "token", t0)
        yield sse("token", {"text": piece})


async def hit_events(turn, t0: float):
    """A cache hit: the cached (checked when it was written) answer as token events; the model is not called."""
    timing: dict = {}
    response = AskResponse.model_validate(turn.hit["response"])
    yield meta(turn)
    mark_ttft(timing, "event", t0)
    for event in tokens(response.answer, timing, t0):
        yield event
    yield done(response)


async def turn_events(st: StreamedTurn, turn, settings):
    """meta, then the live step events of the running turn, then the checked answer as token events and done (or
    error). If the client goes away (the generator is closed or cancelled) the turn is NOT cancelled: it is
    detached and finishes on its own."""
    try:
        yield meta(turn)
        st.mark("event")
        st.meta_sent.set()                                      # the turn may save the session now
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
        if trace.get("cache") == "stale":                      # both models down: the stale copy
            response = AskResponse.model_validate(trace["response"])
            for event in tokens(response.answer, st.timing, st.t0):
                yield event
            yield done(response, ["both models are unavailable: this is an earlier cached answer"])
            return
        if str(trace.get("stop") or "").startswith("llm_error"):   # both runs failed (backup tried), no stale copy
            yield sse("error", {"error": "model_unavailable", "message": MODEL_UNAVAILABLE,
                                "retry_after": settings.retry_after_s})
            return
        response = to_response(trace, turn.trace_id)            # the answer passed guardrails.output in run()
        for event in tokens(response.answer, st.timing, st.t0):
            yield event
        yield done(response)
    finally:
        st.listening = False                                    # client gone: drop further events, keep the turn
        st.meta_sent.set()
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
