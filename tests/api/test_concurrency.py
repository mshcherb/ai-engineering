"""HW4 A6: requests are not serialized on the event loop (the model call is awaited, not blocking)."""
import asyncio
import time

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)

pytestmark = pytest.mark.anyio


async def ask_many(client, auth, n):
    return await asyncio.gather(*[client.post("/v1/ask", json={"question": f"Питання {i}?"}, headers=auth)
                                  for i in range(n)])


async def test_parallel_requests_not_serialized(settings, redis_fake, auth):
    llm = EndlessLLM(delay=0.3)
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        t0 = time.perf_counter()
        rs = await ask_many(client, auth, 10)
        elapsed = time.perf_counter() - t0
    assert [r.status_code for r in rs] == [200] * 10, [r.text for r in rs if r.status_code != 200]
    assert len(llm.calls) == 10
    assert elapsed < 1.2, f"10 requests x 0.3 s took {elapsed:.2f} s: serialized"


async def test_20_concurrent_clients_ok(settings, redis_fake, auth):
    llm = EndlessLLM(delay=0.05)
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        rs = await ask_many(client, auth, 20)
    codes = [r.status_code for r in rs]
    assert 500 not in codes
    assert codes == [200] * 20, [r.text for r in rs if r.status_code != 200]
    assert len({r.json()["trace_id"] for r in rs}) == 20
    assert len({r.json()["session_id"] for r in rs}) == 20
