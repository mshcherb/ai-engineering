"""HW4 A6: /healthz (liveness: 200 always) and /readyz (200 when ready, 503 + Retry-After when Redis fails)."""
import pytest
import redis.exceptions

from apifix import *  # noqa: F401,F403  (fixtures and helpers)

pytestmark = pytest.mark.anyio


class BrokenRedis:
    """Every command fails as if the Redis server were gone."""

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise redis.exceptions.ConnectionError("Redis is down (test)")
        return fail


async def test_healthz_200(client):
    r = await client.get("/healthz")
    assert r.status_code == 200


async def test_readyz_200_when_ready(client):
    r = await client.get("/readyz")
    assert r.status_code == 200, r.text


async def test_readyz_503_when_redis_down(settings, llm):
    async with running(make_app(settings, redis=BrokenRedis(), llm=llm)) as client:
        ready = await client.get("/readyz")
        health = await client.get("/healthz")
    assert ready.status_code == 503, ready.text
    assert "Retry-After" in ready.headers
    assert health.status_code == 200                     # liveness does not depend on Redis


async def test_ops_need_no_key(client):
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code == 200
