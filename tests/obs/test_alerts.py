"""HW4 B7 (plan §2.6, Q9): one actionable alert, `llm_provider_degraded`.

Rule: in the last 5 minutes, on the PRIMARY run (config agent.run), failed model calls (5xx, 429, 401, 402, 403,
timeout, conn) >= 20 % with >= 10 calls. At most once per 15 minutes (ae:alert:{rule}:fired, SET NX EX 900). Channel: one
`level=ALERT` JSON line in ALERTS_PATH (logs/alerts.jsonl by default; tmp_path here) and a line on stderr, masked;
plus a POST to ALERT_WEBHOOK_URL when it is set (httpx.AsyncClient, mocked here: no network). The webhook URL is
a secret (never logged); a failing webhook never breaks anything. The window is fed by obs.metrics (one model call
attempt = one call), evaluated after each request / job.
"""
import json
import logging

import fakeredis
import pytest
from pydantic import SecretStr

pytestmark = pytest.mark.anyio

RUN = "gpt4o_mini_t0"
WEBHOOK = "https://hooks.example.test/services/T000/B000/SECRETTOKEN123"


@pytest.fixture
def rds():
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def alerts_file(tmp_path, monkeypatch):
    path = tmp_path / "alerts.jsonl"
    monkeypatch.setenv("ALERTS_PATH", str(path))
    return path


async def feed(rds, ok: int, failed: int, run: str = RUN, status: str = "5xx"):
    """Record model calls of `run` through obs.metrics (as agent.llm does) and flush them to Redis."""
    from obs import metrics
    rec = metrics.Recorder()
    with metrics.bind(rec):
        for _ in range(ok):
            metrics.llm_call(run, "ok")
        for _ in range(failed):
            metrics.llm_call(run, status)
    await rec.flush(rds)


def lines(path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []


async def test_fires_when_threshold_crossed(rds, alerts_file, capsys):
    from obs import alerts
    await feed(rds, ok=8, failed=2)                         # 10 calls, 20 % failed: the threshold itself
    alert = await alerts.evaluate(rds, RUN)
    assert alert is not None and alert["rule"] == "llm_provider_degraded"
    assert alert["calls"] == 10 and alert["failed"] == 2 and alert["ratio"] == pytest.approx(0.2)
    [line] = lines(alerts_file)
    assert line["level"] == "ALERT" and line["rule"] == "llm_provider_degraded" and line["run"] == RUN
    assert line["window_s"] == 300 and line["min_calls"] == 10 and line["threshold"] == pytest.approx(0.2)
    assert "README" in line["runbook"]
    err = capsys.readouterr().err
    assert "level=ALERT" in err and "rule=llm_provider_degraded" in err and "calls=10" in err


async def test_counts_only_failures_of_the_primary_run(rds, alerts_file):
    from obs import alerts
    await feed(rds, ok=10, failed=0)
    await feed(rds, ok=0, failed=20, run="gpt41_mini_t0_azure")       # the backup run's failures do not count
    await feed(rds, ok=0, failed=3, status="error")                   # a 400 is not a provider failure
    assert await alerts.evaluate(rds, RUN) is None
    await feed(rds, ok=0, failed=1, status="429")
    await feed(rds, ok=0, failed=1, status="timeout")
    await feed(rds, ok=0, failed=1, status="conn")
    alert = await alerts.evaluate(rds, RUN)             # 3 failed of 16: < 20 %
    assert alert is None
    await feed(rds, ok=0, failed=1, status="5xx")       # 4 of 17 = 23.5 %
    assert (await alerts.evaluate(rds, RUN))["failed"] == 4


def provider_error(code: int):
    """The exception the real openai client raises for an HTTP error answer of the provider."""
    import httpx
    import openai
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    response = httpx.Response(code, request=request, json={"error": {"message": "refused", "code": code}})
    client = openai.AsyncOpenAI(api_key="test-dummy", base_url="https://openrouter.ai/api/v1")
    return client._make_status_error_from_response(response)


@pytest.mark.parametrize("code, cls, status", [
    (400, "BadRequestError", "error"), (401, "AuthenticationError", "401"), (402, "APIStatusError", "402"),
    (403, "PermissionDeniedError", "403"), (404, "NotFoundError", "error"), (422, "UnprocessableEntityError", "error"),
    (429, "RateLimitError", "429"), (500, "InternalServerError", "5xx"), (503, "InternalServerError", "5xx")])
def test_call_status_of_http_errors(code, cls, status):
    from agent.llm import call_status
    from obs import metrics
    e = provider_error(code)
    assert type(e).__name__ == cls and e.status_code == code
    assert call_status(e) == status
    assert (status in metrics.FAILED_STATUSES) == (status != "error")


async def refused_calls(rds, code: int, n: int) -> int:
    """n model calls through agent.llm.FallbackLLM whose provider answers `code`; -> requests really sent."""
    from types import SimpleNamespace

    from agent.llm import LLM, FallbackLLM
    from conftest import llm_cfg
    from obs import metrics

    class Refusing:
        sent = 0

        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **kwargs):
            return self

        async def create(self, **kwargs):
            type(self).sent += 1
            raise provider_error(code)
    cfg = llm_cfg()
    cfg["runs"] = {RUN: cfg["runs"]["r"], "backup": cfg["runs"]["r"]}
    llm = FallbackLLM(LLM(RUN, cfg, client=Refusing()), LLM("backup", cfg, client=Refusing()))
    rec = metrics.Recorder()
    with metrics.bind(rec):
        for _ in range(n):
            with pytest.raises(type(provider_error(code))):
                await llm.achat([{"role": "user", "content": "hi"}])
    await rec.flush(rds)
    return Refusing.sent


@pytest.mark.parametrize("code", [401, 402, 403])
async def test_fires_when_the_provider_refuses_the_key(rds, alerts_file, code):
    """Invalid key, no credits, no access: every answer fails until a person acts, so somebody must be told. Such an
    error is still neither retried nor sent to the backup run (the same key): one request per call."""
    from obs import alerts
    assert await refused_calls(rds, code, 10) == 10
    alert = await alerts.evaluate(rds, RUN)
    assert alert is not None and alert["failed"] == alert["calls"] == 10
    assert all(word in alert["runbook"] for word in ("401", "402", "403", "credits"))
    assert len(lines(alerts_file)) == 1


def test_runbook_says_how_to_apply_a_new_key_and_what_a_403_can_be():
    """`docker compose restart` keeps the old environment: a new key in .env needs new containers."""
    from obs.alerts import RUNBOOK
    assert "docker compose up -d --force-recreate api worker" in RUNBOOK
    assert "moderation" in RUNBOOK
    assert "key or top up, then restart" not in RUNBOOK


async def test_not_fired_on_bad_requests(rds, alerts_file):
    """A 400 is our own request: no provider failure, whatever the count."""
    from obs import alerts
    assert await refused_calls(rds, 400, 20) == 20
    assert await alerts.window(rds, RUN) == (20, 0)
    assert await alerts.evaluate(rds, RUN) is None
    assert lines(alerts_file) == []


async def test_not_fired_below_min_calls(rds, alerts_file):
    from obs import alerts
    await feed(rds, ok=0, failed=9)                     # 100 % failed, but only 9 calls
    assert await alerts.evaluate(rds, RUN) is None
    assert lines(alerts_file) == []
    assert not await rds.exists("ae:alert:llm_provider_degraded:fired")


async def test_not_fired_when_failures_below_ratio(rds, alerts_file):
    from obs import alerts
    await feed(rds, ok=41, failed=9)                    # 18 %
    assert await alerts.evaluate(rds, RUN) is None
    assert lines(alerts_file) == []


async def test_window_is_five_minutes(rds, alerts_file, monkeypatch):
    """Calls older than 5 minutes do not count (the window keys of the older minutes are not read)."""
    from obs import alerts, metrics
    t = 1_700_000_000.0
    monkeypatch.setattr(metrics, "now", lambda: t)
    await feed(rds, ok=0, failed=10)
    monkeypatch.setattr(metrics, "now", lambda: t + 5 * 60)
    assert await alerts.evaluate(rds, RUN) is None
    monkeypatch.setattr(metrics, "now", lambda: t + 4 * 60)
    assert await alerts.evaluate(rds, RUN) is not None


async def test_deduplicated_15min(rds, alerts_file, monkeypatch):
    from obs import alerts
    await feed(rds, ok=0, failed=12)
    assert await alerts.evaluate(rds, RUN) is not None
    assert await alerts.evaluate(rds, RUN) is None              # the same condition, within 15 minutes
    assert len(lines(alerts_file)) == 1
    ttl = await rds.ttl("ae:alert:llm_provider_degraded:fired")
    assert 840 < ttl <= 900
    await rds.delete("ae:alert:llm_provider_degraded:fired")    # 15 minutes later (the key expired)
    assert await alerts.evaluate(rds, RUN) is not None
    assert len(lines(alerts_file)) == 2


class FakeClient:
    """httpx.AsyncClient stand-in: records the POSTs (no network); fail=True raises a transport error."""
    posts: list = []
    fail = False

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, **kwargs):
        import httpx
        type(self).posts.append({"url": url, "json": json})
        if type(self).fail:
            raise httpx.ConnectError(f"cannot connect to {url}")
        return httpx.Response(200, request=httpx.Request("POST", url))


async def test_webhook_called_when_configured(rds, alerts_file, monkeypatch, caplog, capsys):
    from obs import alerts
    caplog.set_level(logging.DEBUG)
    FakeClient.posts, FakeClient.fail = [], False
    monkeypatch.setattr(alerts.httpx, "AsyncClient", FakeClient)
    await feed(rds, ok=0, failed=10)
    alert = await alerts.evaluate(rds, RUN, webhook_url=SecretStr(WEBHOOK))
    assert alert is not None
    [post] = FakeClient.posts
    assert post["url"] == WEBHOOK and post["json"]["rule"] == "llm_provider_degraded"
    assert post["json"]["level"] == "ALERT" and post["json"]["calls"] == 10

    # a failing webhook: the alert is still written, nothing raises, the URL is never logged
    FakeClient.posts, FakeClient.fail = [], True
    await rds.delete("ae:alert:llm_provider_degraded:fired")
    alert = await alerts.evaluate(rds, RUN, webhook_url=SecretStr(WEBHOOK))
    assert alert is not None and len(FakeClient.posts) == 1
    assert len(lines(alerts_file)) == 2
    out = capsys.readouterr()
    logged = caplog.text + out.out + out.err + alerts_file.read_text(encoding="utf-8")
    assert "SECRETTOKEN123" not in logged and "hooks.example.test" not in logged
    assert any("webhook" in r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


async def test_no_webhook_without_url(rds, alerts_file, monkeypatch):
    from obs import alerts
    FakeClient.posts, FakeClient.fail = [], False
    monkeypatch.setattr(alerts.httpx, "AsyncClient", FakeClient)
    await feed(rds, ok=0, failed=10)
    assert await alerts.evaluate(rds, RUN) is not None
    assert FakeClient.posts == []


async def test_alert_after_request_in_the_app(tmp_path, monkeypatch, alerts_file):
    """Wired in the API: both runs down (LLM_FAULTS=503) -> 503 model_unavailable; once the primary's window holds
    >= 10 failed calls the request that ends then writes the ALERT line (evaluated after each request)."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
    import agent.llm
    from apifix import API_KEY, KEY_NAME, counting_openai, make_app, running
    from api.settings import Settings
    monkeypatch.setattr(agent.llm, "AsyncOpenAI", counting_openai())
    monkeypatch.setenv("API_KEYS", f"{KEY_NAME}:{API_KEY}")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-dummy-openrouter-key")
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("TRACE_PATH", str(tmp_path / "trace.jsonl"))
    monkeypatch.setenv("TRACE_STDOUT", "0")
    s = Settings.load(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "w.sqlite"),
                      memory_db=str(tmp_path / "m.sqlite"), llm_faults="503")
    s.cfg["agent"]["fallback"] = {**s.cfg["agent"]["fallback"], "primary_backoff_s": 0.0}
    s.cfg["backoff_base_s"] = 0.0                       # no backoff sleeps in the test
    rds = fakeredis.aioredis.FakeRedis(decode_responses=True)
    async with running(make_app(s, redis=rds)) as c:
        codes = []
        for _ in range(6):
            r = await c.post("/v1/ask", json={"question": "What about NVDA?", "no_cache": True},
                             headers={"X-API-Key": API_KEY})
            codes.append(r.status_code)
    assert set(codes) == {503}
    [line] = lines(alerts_file)                         # fired once (5th request: 10 primary calls), deduplicated
    assert line["rule"] == "llm_provider_degraded" and line["failed"] == line["calls"] >= 10
    assert agent.llm.AsyncOpenAI.instances and all(i.creates == 0 for i in agent.llm.AsyncOpenAI.instances)
