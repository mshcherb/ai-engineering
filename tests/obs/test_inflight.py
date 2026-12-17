"""The in-flight entry of a request is removed whatever happened to the call that added it."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))      # apifix lives in tests/api

from apifix import *  # noqa: E402,F401,F403  (fixtures and helpers)

pytestmark = pytest.mark.anyio


async def test_entry_removed_when_the_reply_to_its_add_was_lost(settings, redis_fake, llm, auth, monkeypatch, tmp_path):
    """Redis applied the ZADD, but its answer timed out: the request must not stay in the gauge until it ages out."""
    from obs import metrics
    monkeypatch.setenv("TRACE_PATH", str(tmp_path / "trace.jsonl"))
    real, seen = metrics.inflight_add, []

    async def reply_lost(redis, trace_id, settings):
        await real(redis, trace_id, settings)
        seen.append(await redis.zcard(metrics.INFLIGHT_KEY))
        raise TimeoutError("Timeout reading from redis")
    monkeypatch.setattr(metrics, "inflight_add", reply_lost)
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask", json={"question": "NVDA?", "no_cache": True}, headers=auth)
        assert r.status_code == 200, r.text
    assert seen == [1] and await redis_fake.zcard(metrics.INFLIGHT_KEY) == 0
