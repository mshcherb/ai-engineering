"""HW4 B8 (plan §2.7, D6, Q1): agent.llm.FallbackLLM, the backup run's provider routing, one source of prices.

Seams (agent/llm.py):
- FallbackLLM(primary: LLM, backup: LLM | None): the same achat interface as LLM. The primary with its own retries;
  on a RETRYABLE error the backup run answers (Reply.run = the backup's run, Reply.fallback = True,
  Reply.fallback_error = the primary's error class). No switch: a non-transient error (e.g. 400), OutOfTime (the
  request deadline), no backup, or a stream that already handed out its first piece to a caller without on_reset
  (§2.7 item 4: after the first token the caller gets the error). With on_reset (3c: a buffering caller, the
  agent loop) the switch happens after the first piece too, on_reset() first. Eligibility is decided by
  FallbackLLM's own count of the pieces it relayed, not by LLM internals.
- build_llm(cfg, clients: {provider: AsyncOpenAI | None}, faults_spec) -> FallbackLLM of agent.run and
  agent.fallback_run (None when the primary's client is missing); for_request() = the same runs with fresh
  LLM_FAULTS counters.
- runs.<run>.provider_routing -> extra_body.provider of the OpenRouter request (the backup goes to another upstream).
- run_prices(cfg, run): the run's own `prices`, else agent.prices; LLM.usd and evals.agent.run.resolve_config
  both use it (one source of truth).
No network: httpx.MockTransport (tests/test_llm_async.py helpers)."""
import copy
import json

import httpx
import openai
import pytest

from agent import llm as llm_mod
from agent.faults import LlmFaults
from agent.llm import LLM, FallbackLLM, OutOfTime
from conftest import llm_cfg
from test_llm_async import MSGS, completion, sleeps  # noqa: F401  (sleeps: fixture)

pytestmark = pytest.mark.anyio

ROUTING = {"order": ["azure"], "allow_fallbacks": False}


def two_run_cfg(retries=1):
    cfg = llm_cfg(retries=retries)
    cfg["runs"]["b"] = {**cfg["runs"]["r"], "provider_routing": dict(ROUTING)}
    cfg["agent"]["fallback_run"] = "b"
    return cfg


class Upstream:
    """MockTransport handler: a request with a `provider` field is the backup's, without it the primary's.
    primary / backup: "ok" | an HTTP status to answer | "stream_ok" | "stream_break" (one chunk, then a broken
    stream)."""

    def __init__(self, primary="ok", backup="ok"):
        self.mode = {"primary": primary, "backup": backup}
        self.seen = {"primary": 0, "backup": 0}
        self.bodies = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        who = "backup" if "provider" in body else "primary"
        self.seen[who] += 1
        mode = self.mode[who]
        if isinstance(mode, int):
            return httpx.Response(mode, json={"error": {"message": f"{who} down", "code": mode}})
        if mode == "stream_ok":
            return httpx.Response(200, text=sse_chunks(f"{who} ", "answer"),
                                  headers={"content-type": "text/event-stream"})
        if mode == "stream_apierror":                         # one chunk, then an error object in the stream
            text = sse_chunks(f"{who} ", None) + 'data: {"error": {"message": "bad request", "code": 400}}\n\n'
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        if mode in ("stream_break", "stream_dead"):          # dead: drops before the first chunk
            text = sse_chunks(f"{who} ", None) if mode == "stream_break" else ""
            return httpx.Response(200, stream=BrokenStream(text), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=completion(f"{who} answer"))


def chunk(text):
    return {"id": "gen-1", "object": "chat.completion.chunk", "created": 0, "model": "fake/model",
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}


def sse_chunks(first, second):
    parts = [f"data: {json.dumps(chunk(first))}\n\n"]
    if second is not None:
        parts.append(f"data: {json.dumps(chunk(second))}\n\n")
        parts.append("data: [DONE]\n\n")
    return "".join(parts)


class BrokenStream(httpx.AsyncByteStream):
    """`text` (maybe nothing), then the read times out (httpx.ReadTimeout: RETRYABLE, a fallback trigger)."""

    def __init__(self, text):
        self.text = text

    async def __aiter__(self):
        if self.text:
            yield self.text.encode()
        raise httpx.ReadTimeout("read timed out mid-stream")


def client_over(handler):
    return openai.AsyncOpenAI(base_url="http://llm.test/v1", api_key="test", max_retries=0,
                              http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def fallback_llm(up, retries=1, faults=None):
    cfg = two_run_cfg(retries)
    client = client_over(up)
    f = LlmFaults(faults) if faults else None
    return FallbackLLM(LLM("r", cfg, client=client, faults=f, role="primary"),
                       LLM("b", cfg, client=client, faults=f, role="backup"))


# ---------------------------------------------------------------- switching

async def test_primary_ok_no_fallback(sleeps):
    up = Upstream()
    r = await fallback_llm(up).achat(MSGS)
    assert (r.content, r.run, r.fallback) == ("primary answer", "r", False)
    assert up.seen == {"primary": 1, "backup": 0}


@pytest.mark.parametrize("status", [503, 502, 429])
async def test_primary_transient_error_backup_answers(sleeps, status):
    up = Upstream(primary=status)
    r = await fallback_llm(up, retries=1).achat(MSGS)
    assert (r.content, r.run, r.fallback) == ("backup answer", "b", True)
    assert r.fallback_error
    assert up.seen == {"primary": 2, "backup": 1}       # the primary's own retries first


async def test_backup_request_routed_to_another_upstream(sleeps):
    up = Upstream(primary=503)
    await fallback_llm(up, retries=0).achat(MSGS)
    primary_body, backup_body = up.bodies
    assert "provider" not in primary_body
    assert backup_body["provider"] == ROUTING
    assert backup_body["model"] == primary_body["model"]
    assert backup_body["usage"] == {"include": True}    # the real cost still comes back


async def test_injected_primary_fault_backup_answers(sleeps):
    up = Upstream()
    r = await fallback_llm(up, retries=1, faults="503:primary").achat(MSGS)
    assert r.fallback and r.run == "b"
    assert up.seen == {"primary": 0, "backup": 1}       # the injected failures were never sent


async def test_both_down_raises_the_backup_error(sleeps):
    up = Upstream(primary=503, backup=503)
    with pytest.raises(openai.InternalServerError):
        await fallback_llm(up, retries=0).achat(MSGS)
    assert up.seen == {"primary": 1, "backup": 1}


async def test_non_transient_error_no_fallback(sleeps):
    up = Upstream(primary=400)
    with pytest.raises(openai.BadRequestError):
        await fallback_llm(up).achat(MSGS)
    assert up.seen["backup"] == 0


async def test_no_backup_configured_raises(sleeps):
    up = Upstream(primary=503)
    cfg = two_run_cfg(retries=0)
    llm = FallbackLLM(LLM("r", cfg, client=client_over(up)), None)
    with pytest.raises(openai.InternalServerError):
        await llm.achat(MSGS)


async def test_deadline_passed_no_fallback(sleeps):
    import time
    up = Upstream(primary=503)
    with pytest.raises(OutOfTime):
        await fallback_llm(up).achat(MSGS, deadline=time.perf_counter() - 1)
    assert up.seen == {"primary": 0, "backup": 0}


# ---------------------------------------------------------------- streaming: before / after the first piece

async def test_stream_fails_before_first_piece_backup_streams(sleeps):
    up = Upstream(primary=503, backup="stream_ok")
    pieces = []
    r = await fallback_llm(up, retries=0).achat(MSGS, on_delta=pieces.append)
    assert "".join(pieces) == r.content == "backup answer"
    assert r.fallback


async def test_stream_dies_before_first_chunk_backup_streams(sleeps):
    up = Upstream(primary="stream_dead", backup="stream_ok")
    pieces = []
    r = await fallback_llm(up, retries=0).achat(MSGS, on_delta=pieces.append)
    assert "".join(pieces) == r.content == "backup answer" and r.fallback


async def test_stream_fails_after_first_piece_no_fallback(sleeps):
    """§2.7 item 4, a caller WITHOUT on_reset (it may have shown the piece): after the first token the caller gets
    the error, even though the error itself (a read timeout) is one that switches before the first token."""
    up = Upstream(primary="stream_break", backup="stream_ok")
    pieces = []
    with pytest.raises((openai.APITimeoutError, httpx.ReadTimeout)):     # the SDK wraps the read timeout
        await fallback_llm(up, retries=2).achat(MSGS, on_delta=pieces.append)
    assert pieces == ["primary "]
    assert up.seen == {"primary": 1, "backup": 0}       # neither retried nor switched: the text went out


# ---------------------------------------------------------------- 3c: buffered caller (on_reset) after the first piece
# A caller that holds the streamed pieces until the call ends (agent.loop: the API's SSE sends only the checked
# text) passes on_reset; then a RETRYABLE primary failure after its first piece still switches: on_reset() is
# called (the caller drops the primary's partial pieces) and the backup answers the same call.

class Collector:
    def __init__(self):
        self.pieces, self.resets = [], 0

    def on_delta(self, piece):
        self.pieces.append(piece)

    def on_reset(self):
        self.resets += 1
        self.pieces.clear()


async def test_buffered_stream_fails_after_first_piece_backup_answers(sleeps, monkeypatch):
    seen = []
    monkeypatch.setattr(llm_mod.obs_metrics, "inc", lambda name, **labels: seen.append((name, labels)))
    up = Upstream(primary="stream_break", backup="stream_ok")
    c = Collector()
    r = await fallback_llm(up, retries=2).achat(MSGS, on_delta=c.on_delta, on_reset=c.on_reset)
    assert (r.content, r.run, r.fallback) == ("backup answer", "b", True)
    assert r.fallback_error
    assert c.resets == 1 and c.pieces == ["backup ", "answer"]      # only the backup's text is left
    assert up.seen == {"primary": 1, "backup": 1}       # the primary is not retried after a piece; the backup is
    assert ("ae_llm_fallback_total", {"from": "r", "to": "b"}) in seen


async def test_buffered_stream_both_fail_after_first_piece_raises(sleeps):
    up = Upstream(primary="stream_break", backup="stream_break")
    c = Collector()
    with pytest.raises((openai.APITimeoutError, httpx.ReadTimeout)):
        await fallback_llm(up, retries=0).achat(MSGS, on_delta=c.on_delta, on_reset=c.on_reset)
    assert up.seen == {"primary": 1, "backup": 1}
    assert c.resets == 1


async def test_buffered_stream_non_transient_after_first_piece_no_switch(sleeps):
    up = Upstream(primary="stream_apierror", backup="stream_ok")
    c = Collector()
    with pytest.raises(openai.APIError) as ei:
        await fallback_llm(up, retries=2).achat(MSGS, on_delta=c.on_delta, on_reset=c.on_reset)
    assert not isinstance(ei.value, (openai.APITimeoutError, openai.APIConnectionError))
    assert up.seen == {"primary": 1, "backup": 0}
    assert c.resets == 0


async def test_loop_hands_on_only_the_backup_pieces(sleeps, registry, limits):
    """agent.loop passes on_reset to a FallbackLLM: the pieces it hands to its on_delta hook are the backup's own
    (not the primary's partial text + the backup's, and not one merged piece)."""
    import agent.loop as loop
    up = Upstream(primary="stream_break", backup="stream_ok")
    got = []
    t = await loop.arun_agent(fallback_llm(up, retries=0), "q", registry, [], "system", limits,
                              hooks={"on_delta": got.append})
    assert (t["stop"], t["answer"]) == ("answer", "backup answer")
    assert got == ["backup ", "answer"]


# ---------------------------------------------------------------- factory, per-request faults, prices

def test_build_llm_from_config():
    cfg = two_run_cfg()
    client = object()
    llm = llm_mod.build_llm(cfg, {"openrouter": client}, "503x1:primary")
    assert isinstance(llm, FallbackLLM)
    assert (llm.primary.run, llm.backup.run) == ("r", "b")
    assert llm.primary.client is client and llm.backup.client is client
    assert llm.primary.faults is llm.backup.faults and llm.primary.faults
    assert llm.run == "r" and llm.max_output_tokens == llm.primary.max_output_tokens
    assert llm_mod.build_llm(cfg, {"openrouter": None}, None) is None          # no client: no model at all
    no_backup = copy.deepcopy(cfg)
    del no_backup["agent"]["fallback_run"]
    assert llm_mod.build_llm(no_backup, {"openrouter": client}, None).backup is None


def test_for_request_fresh_fault_counters():
    cfg = two_run_cfg()
    llm = llm_mod.build_llm(cfg, {"openrouter": object()}, "503x1:primary")
    with pytest.raises(openai.InternalServerError):
        llm.primary.faults.fire("primary")
    llm.primary.faults.fire("primary")                  # used up in this object
    again = llm.for_request()
    with pytest.raises(openai.InternalServerError):
        again.primary.faults.fire("primary")
    assert again.backup.faults is again.primary.faults


def test_provider_routing_only_for_openrouter():
    cfg = llm_cfg(provider="ollama")
    cfg["runs"]["r"]["provider_routing"] = dict(ROUTING)
    with pytest.raises(ValueError, match="provider_routing"):
        LLM("r", cfg, client=object())


def test_prices_one_source_of_truth():
    """LLM.usd and the eval runner's resolve_config agree, with and without a run's own prices."""
    from evals.agent.run import parse_args, resolve_config
    cfg = two_run_cfg()
    cfg["runs"]["b"]["prices"] = {"input": 1.0, "output": 2.0}
    for run, want in (("r", (0.15, 0.60)), ("b", (1.0, 2.0))):
        assert llm_mod.run_prices(cfg, run) == {"input": want[0], "output": want[1]}
        llm = LLM(run, cfg, client=object())
        assert llm.usd(1_000_000, 0) == pytest.approx(want[0])
        assert llm.usd(0, 1_000_000) == pytest.approx(want[1])
    from rag.rewrite import load_config
    real = load_config()
    real["runs"]["b2"] = {**real["runs"][real["agent"]["run"]], "prices": {"input": 3.0, "output": 4.0}}
    acfg = resolve_config(real, parse_args(["--run", "b2"]))
    assert acfg["prices"] == llm_mod.run_prices(real, "b2") == {"input": 3.0, "output": 4.0}
    assert LLM("b2", real, client=object()).usd(1_000_000, 1_000_000) == pytest.approx(7.0)


def test_config_backup_run_is_another_provider():
    """Q1 (the same gpt-4o-mini through another upstream) is impossible: OpenRouter's Azure endpoint of gpt-4o-mini
    has no tool support. gemini-2.5-flash-lite passed the ci_backup gate 6/9 only; the user chose gpt-4.1-mini
    pinned to the Azure upstream (not OpenAI's own API, the primary's usual one), with the same sampling."""
    from rag.rewrite import load_config
    cfg = load_config()
    acfg = cfg["agent"]
    backup = acfg["fallback_run"]
    p, b = cfg["runs"][acfg["run"]], cfg["runs"][backup]
    assert backup != acfg["run"]
    assert b["provider"] == p["provider"] == "openrouter"
    assert b["model"] != p["model"]
    assert (b["temperature"], b.get("top_p")) == (p["temperature"], p.get("top_p"))
    routing = b["provider_routing"]
    assert routing.get("allow_fallbacks") is False and (routing.get("order") or routing.get("only"))
    assert "openai" not in (routing.get("order") or routing.get("only"))       # not the primary's upstream
    assert "provider_routing" not in p
    assert b.get("prices")                                                      # its own price, not agent.prices
    assert cfg["api"]["retry_after_s"] == 30


# ---------------------------------------------------------------- the primary's budget when a backup exists
#
# config agent.fallback (build_llm applies it to the primary only when a backup run exists):
#   primary_timeout_s    wall bound of ONE primary attempt (also a hang that never times out in the SDK)
#   primary_max_retries  retries of the primary before the switch (instead of the global max_retries)
#   primary_backoff_s    backoff base of those retries (instead of backoff_base_s)
#   backup_reserve_s     time of the request deadline kept free for the backup: a primary attempt ends at
#                        min(its timeout, deadline - reserve), but gets at least half of the time left

FB = {"primary_timeout_s": 0.3, "primary_max_retries": 1, "primary_backoff_s": 0.5, "backup_reserve_s": 1.0}


class HangingClient:
    """AsyncOpenAI stand-in: the primary's create (no `provider` in extra_body) sleeps `hang_s` (asyncio, the SDK
    timeout is not enforced here: only LLM's own bound can cut it); the backup's answers at once."""

    def __init__(self, hang_s=30.0):
        self.hang_s, self.calls = hang_s, {"primary": 0, "backup": 0}
        self.chat = type("C", (), {})()
        self.chat.completions = self

    def with_options(self, **kw):
        return self

    async def create(self, **kw):
        import asyncio
        who = "backup" if "provider" in (kw.get("extra_body") or {}) else "primary"
        self.calls[who] += 1
        if who == "primary":
            await asyncio.sleep(self.hang_s)
        return openai.types.chat.ChatCompletion.model_validate(completion(f"{who} answer"))


def fb_cfg(**fb):
    cfg = two_run_cfg(retries=3)
    cfg["agent"]["fallback"] = {**FB, **fb}
    return cfg


async def test_hanging_primary_is_bounded_and_backup_answers():
    import time
    client = HangingClient()
    llm = llm_mod.build_llm(fb_cfg(primary_max_retries=0), {"openrouter": client})
    t0 = time.perf_counter()
    r = await llm.achat(MSGS, deadline=t0 + 10)
    took = time.perf_counter() - t0
    assert r.fallback and r.content == "backup answer"
    assert client.calls == {"primary": 1, "backup": 1}
    assert took < 1.5, took                              # ~ primary_timeout_s, not the 30 s hang


async def test_hanging_primary_without_deadline_is_bounded_too():
    import time
    client = HangingClient()
    llm = llm_mod.build_llm(fb_cfg(primary_max_retries=0), {"openrouter": client})
    t0 = time.perf_counter()
    r = await llm.achat(MSGS)
    assert r.fallback and time.perf_counter() - t0 < 1.5


async def test_primary_leaves_reserve_for_backup_within_deadline():
    """primary_timeout_s alone (10 s) would eat the whole deadline (1.6 s): the attempt ends at deadline - reserve."""
    import time
    client = HangingClient()
    llm = llm_mod.build_llm(fb_cfg(primary_timeout_s=10, primary_max_retries=0, backup_reserve_s=1.0),
                            {"openrouter": client})
    t0 = time.perf_counter()
    r = await llm.achat(MSGS, deadline=t0 + 1.6)
    took = time.perf_counter() - t0
    assert r.fallback and took < 1.6, took
    assert 0.4 < took, took                              # the primary did get its window (~0.8 s)


async def test_short_deadline_primary_gets_half_of_what_is_left():
    import time
    client = HangingClient()
    llm = llm_mod.build_llm(fb_cfg(primary_timeout_s=10, primary_max_retries=0, backup_reserve_s=5.0),
                            {"openrouter": client})
    t0 = time.perf_counter()
    r = await llm.achat(MSGS, deadline=t0 + 1.0)         # less than the reserve left: half for the primary
    took = time.perf_counter() - t0
    assert r.fallback and 0.4 < took < 1.0, took


def test_primary_retry_policy_only_with_a_backup():
    cfg = fb_cfg(primary_timeout_s=20)
    llm = llm_mod.build_llm(cfg, {"openrouter": object()})
    p, b = llm.primary, llm.backup
    assert (p.max_retries, p.backoff_base_s, p.timeout_s) == (1, 0.5, 20)
    assert (b.max_retries, b.backoff_base_s, b.timeout_s) == (3, 2.0, 60)     # the backup: the global policy
    alone = copy.deepcopy(cfg)
    del alone["agent"]["fallback_run"]
    p = llm_mod.build_llm(alone, {"openrouter": object()}).primary
    assert (p.max_retries, p.backoff_base_s, p.timeout_s) == (3, 2.0, 60)     # no backup: the old policy


async def test_primary_one_short_retry_before_switch(sleeps):
    up = Upstream(primary=503)
    cfg = fb_cfg()
    client = client_over(up)
    r = await llm_mod.build_llm(cfg, {"openrouter": client}).achat(MSGS)
    assert r.fallback
    assert up.seen == {"primary": 2, "backup": 1}
    assert sleeps == [0.5]                               # not 2 + 4 + 8 s


def test_config_fallback_policy():
    from rag.rewrite import load_config
    fb = load_config()["agent"]["fallback"]
    assert fb["primary_max_retries"] <= 1 and fb["primary_backoff_s"] <= 1
    assert fb["primary_timeout_s"] + fb["backup_reserve_s"] <= load_config()["agent"]["limits"]["max_seconds"]
