"""POST /v1/ask (JSON), HW4 A6: response schema, X-Trace-Id, 422 on a bad body, 401 without a valid key,
the model taken from the get_llm dependency (app.dependency_overrides)."""
import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)

pytestmark = pytest.mark.anyio


async def test_ask_json_ok(client, auth, llm):
    from api.schemas import AskResponse
    r = await client.post("/v1/ask", json={"question": "Що пишуть про NVDA?"}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    resp = AskResponse.model_validate(body)              # extra="forbid": no unknown fields either
    assert resp.answer == ANSWER
    assert resp.session_id and resp.trace_id
    assert resp.stop is None                             # answered within the limits
    assert r.headers["X-Trace-Id"] == resp.trace_id
    assert len(llm.calls) == 1


BAD_BODIES = {
    "empty_question": lambda n: {"question": ""},
    "extra_field": lambda n: {"question": "Що пишуть про NVDA?", "debug": True},
    "too_long": lambda n: {"question": "x" * (n + 1)},
    "wrong_type": lambda n: {"question": 123},
    "missing_question": lambda n: {},
}


@pytest.mark.parametrize("case", sorted(BAD_BODIES))
async def test_invalid_body_422(client, auth, llm, settings, case):
    from api.schemas import ErrorBody
    r = await client.post("/v1/ask", json=BAD_BODIES[case](settings.max_question_chars), headers=auth)
    assert r.status_code == 422, r.text
    err = ErrorBody.model_validate(r.json())
    assert err.error == "invalid_request"
    assert llm.calls == []                               # the model is not called


async def test_question_at_max_length_is_accepted(client, auth, settings):
    r = await client.post("/v1/ask", json={"question": "x" * settings.max_question_chars}, headers=auth)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong-key"}, {"X-API-Key": ""}],
                         ids=["missing", "wrong", "empty"])
async def test_no_key_401(client, llm, headers):
    from api.schemas import ErrorBody
    r = await client.post("/v1/ask", json={"question": "Що пишуть про NVDA?"}, headers=headers)
    assert r.status_code == 401, r.text
    err = ErrorBody.model_validate(r.json())
    assert err.error == "unauthorized"
    assert API_KEY not in r.text
    assert llm.calls == []


async def test_model_overridden_via_dependency_overrides(client, auth, llm, openai_fake):
    r = await client.post("/v1/ask", json={"question": "Що пишуть про NVDA?"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == ANSWER
    assert len(llm.calls) == 1                           # the override answered
    assert sum(c.creates for c in openai_fake.instances) == 0   # the real client was never asked
    assert len(openai_fake.instances) <= 1               # at most the lifespan's one client, none per request
