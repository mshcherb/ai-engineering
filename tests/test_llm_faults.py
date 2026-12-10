"""HW4 B8 (plan §2.7, D6): LLM_FAULTS, fault injection into the model call path.

    LLM_FAULTS=kind[xN][:primary|backup][,...]   kind in 503 | 429 | timeout | conn; off when empty / unset

Seams (agent/faults.py, agent/llm.py, api/settings.py):
- agent.faults.parse_llm(spec) -> [LlmFault(kind, times, target)]; a bad entry raises ValueError
- agent.faults.LlmFaults(spec): fire(role) raises the injected provider error when one is due (counters per
  entry and role); fresh() = the same entries with zeroed counters; falsy without entries
- agent.llm.LLM(run, cfg, client=..., faults=LlmFaults|None, role="primary"|"backup"): the fault fires at the
  start of EVERY attempt (inside the retry loop: a 503x2 shows retry -> success), before the request is sent
- api.settings.Settings.load reads LLM_FAULTS from env and validates it (a typo stops the start-up)
No network: the AsyncOpenAI client runs over httpx.MockTransport (tests/test_llm_async.py helpers)."""
import openai
import pytest

from agent import faults
from agent.llm import LLM
from conftest import llm_cfg
from extractor.client import RETRYABLE
from test_llm_async import MSGS, Server, completion, make_llm, sleeps  # noqa: F401  (sleeps: fixture)

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------- parsing

@pytest.mark.parametrize("spec, want", [
    ("503", [("503", None, None)]),
    ("429x2:primary", [("429", 2, "primary")]),
    ("timeout:backup, conn", [("timeout", None, "backup"), ("conn", None, None)]),
    ("503x1:primary,503:backup", [("503", 1, "primary"), ("503", None, "backup")]),
])
def test_parse_llm_faults(spec, want):
    got = faults.parse_llm(spec)
    assert [(f.kind, f.times, f.target) for f in got] == want
    assert ",".join(str(f) for f in got) == spec.replace(" ", "")


@pytest.mark.parametrize("spec", [None, "", " , "])
def test_parse_llm_faults_off(spec):
    assert faults.parse_llm(spec) == []
    assert not faults.LlmFaults(spec)


@pytest.mark.parametrize("bad", ["500", "503:search_docs", "schema", "503x:primary", "503:Primary", "x2", "503 x2"])
def test_parse_llm_faults_rejects_typos(bad):
    with pytest.raises(ValueError, match="LLM_FAULTS"):
        faults.parse_llm(bad)


# ---------------------------------------------------------------- the injected errors

@pytest.mark.parametrize("kind, cls, status", [
    ("503", openai.InternalServerError, 503),
    ("429", openai.RateLimitError, 429),
    ("timeout", openai.APITimeoutError, None),
    ("conn", openai.APIConnectionError, None),
])
def test_injected_error_is_a_real_provider_error(kind, cls, status):
    """The fault raises what the SDK raises for that failure: retried by LLM.achat, a fallback trigger."""
    f = faults.LlmFaults(kind)
    with pytest.raises(cls) as ei:
        f.fire("primary")
    assert isinstance(ei.value, RETRYABLE)
    if status is not None:
        assert ei.value.status_code == status


def test_counters_per_entry_and_role():
    f = faults.LlmFaults("503x2,conn:backup")
    for _ in range(2):
        with pytest.raises(openai.InternalServerError):
            f.fire("primary")
    f.fire("primary")                                   # x2 used up for the primary
    with pytest.raises(openai.InternalServerError):     # the backup has its own count of the untargeted entry
        f.fire("backup")
    with pytest.raises(openai.InternalServerError):
        f.fire("backup")
    with pytest.raises(openai.APIConnectionError):      # then the backup-only entry (no xN: every call)
        f.fire("backup")
    g = f.fresh()                                       # same entries, counters zeroed (one per request)
    with pytest.raises(openai.InternalServerError):
        g.fire("primary")
    assert [str(x) for x in g.entries] == [str(x) for x in f.entries]


def test_target_does_not_touch_the_other_role():
    f = faults.LlmFaults("503:backup")
    f.fire("primary")
    with pytest.raises(openai.InternalServerError):
        f.fire("backup")


# ---------------------------------------------------------------- injection into the LLM call path

async def test_off_by_default_request_goes_out(sleeps):
    server = Server((200, completion("ok")))
    r = await make_llm(server).achat(MSGS)
    assert r.content == "ok" and len(server.requests) == 1


async def test_fault_fires_per_attempt_then_retry_succeeds(sleeps):
    """503x2 on a run with 3 retries: two injected failures (never sent), backoff, the third attempt is real."""
    server = Server((200, completion("after the faults")))
    llm = make_llm(server)
    llm.faults, llm.role = faults.LlmFaults("503x2:primary"), "primary"
    r = await llm.achat(MSGS)
    assert r.content == "after the faults"
    assert len(server.requests) == 1                    # the injected failures never reached the provider
    assert sleeps == [2.0, 4.0]                         # the run's own retries with backoff


async def test_fault_every_call_exhausts_retries(sleeps):
    server = Server()
    client_llm = make_llm(server, retries=2)
    llm = LLM("r", llm_cfg(retries=2), client=client_llm.client, faults=faults.LlmFaults("429"), role="primary")
    with pytest.raises(openai.RateLimitError):
        await llm.achat(MSGS)
    assert server.requests == []
    assert len(sleeps) == 2


async def test_fault_for_backup_ignored_by_primary(sleeps):
    server = Server((200, completion("primary ok")))
    base = make_llm(server)
    llm = LLM("r", llm_cfg(), client=base.client, faults=faults.LlmFaults("conn:backup"), role="primary")
    assert (await llm.achat(MSGS)).content == "primary ok"


async def test_fault_fires_before_a_stream_starts(sleeps):
    """SSE: the fault comes before the first token (no on_delta call), so a fallback is still possible."""
    server = Server()
    base = make_llm(server, retries=0)
    llm = LLM("r", llm_cfg(retries=0), client=base.client, faults=faults.LlmFaults("timeout"), role="primary")
    pieces = []
    with pytest.raises(openai.APITimeoutError):
        await llm.achat(MSGS, on_delta=pieces.append)
    assert pieces == [] and server.requests == []


# ---------------------------------------------------------------- settings: env, validation

def test_settings_read_llm_faults_from_env(monkeypatch):
    from api.settings import Settings
    monkeypatch.setenv("LLM_FAULTS", "503:primary")
    assert Settings.load().llm_faults == "503:primary"
    monkeypatch.setenv("LLM_FAULTS", "")
    assert Settings.load().llm_faults is None
    monkeypatch.delenv("LLM_FAULTS")
    assert Settings.load().llm_faults is None


def test_settings_reject_bad_llm_faults(monkeypatch):
    from api.settings import Settings
    monkeypatch.setenv("LLM_FAULTS", "500:primary")
    with pytest.raises(ValueError, match="LLM_FAULTS"):
        Settings.load()
