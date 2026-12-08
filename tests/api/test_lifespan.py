"""HW4 A6: one AsyncOpenAI per process, built in the lifespan and kept in app.state.llm_client
(the app's own get_llm, no override; the client is a counting fake: no network)."""
import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)

pytestmark = pytest.mark.anyio


async def test_one_llm_client_per_process(settings, redis_fake, openai_fake, auth):
    app = make_app(settings, redis=redis_fake)          # no get_llm override
    async with running(app) as client:
        assert len(openai_fake.instances) <= 1
        for i in range(5):
            r = await client.post("/v1/ask", json={"question": f"Питання {i}?"}, headers=auth)
            assert r.status_code == 200, r.text
            assert r.json()["answer"] == ANSWER
        assert len(openai_fake.instances) == 1
        assert app.state.llm_client is openai_fake.instances[0]
        assert openai_fake.instances[0].creates == 5
