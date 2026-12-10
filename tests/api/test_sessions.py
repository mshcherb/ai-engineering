"""HW4 A7 (D16): sessions in Redis. ae:sess:{sid} = the session JSON with its owner key_id, TTL api.session.ttl_s;
ae:sess:{sid}:lock = SET NX PX (busy -> 409 session_busy), released by a Lua script only with the right token.
A foreign or unknown session_id -> 404 not_found, the model is not called. The taint check of turn 2 sees the
user's turn-1 message (the session's user_messages survive the round trip through Redis).

Seams (implemented in api/sessions.py and api/schemas.py):
- AskRequest.session_id: str | None (optional; absent = a new session). AskResponse.session_id as before.
- api.sessions.SessionStore(redis, ttl_s: int, lock_ttl_ms: int = 120_000)
    session_key(sid) -> "ae:sess:{sid}"; lock_key(sid) -> "ae:sess:{sid}:lock"
    async save(session: agent.session.Session) -> None           SET key JSON EX ttl_s (owner = session.user_id)
    async load(sid, key_id, memory=None, today=None) -> Session | None   None = unknown or another key's session
    async lock(sid) -> str | None                                SET NX PX lock_ttl_ms; the token, None = busy
    async unlock(sid, token) -> bool                             Lua: DEL only if the value is the token
- config.yaml api.session.ttl_s (86400)."""
import asyncio
import json

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM, call, text_reply, tool_reply

pytestmark = pytest.mark.anyio

OTHER_KEY = "other-key-0123456789"          # the second key of API_KEYS in apifix.openai_fake


def key_id(key: str = API_KEY) -> str:
    from api.settings import key_digest
    return key_digest(key)[:16]


def ttl_s(settings) -> int:
    return int(settings.cfg["api"]["session"]["ttl_s"])


def store(redis, settings):
    from api.sessions import SessionStore
    return SessionStore(redis, ttl_s(settings))


async def ask(client, question, session_id=None, key=API_KEY):
    body = {"question": question}
    if session_id is not None:
        body["session_id"] = session_id
    return await client.post("/v1/ask", json=body, headers={"X-API-Key": key})


# ---------------------------------------------------------------- store


async def test_roundtrip_keeps_taint_inputs(redis_fake, settings):
    from agent.session import Session
    s = Session(user_id=key_id(), memory=None, today="2026-12-08")
    s.start_turn("Що пишуть про NVDA?")
    s.history += [{"role": "user", "content": "Що пишуть про NVDA?"}, {"role": "assistant", "content": "Пишуть [S1]."}]
    s.past_sources.append('{"label": "S1", "text": "NVDA revenue grew 50%"}')
    s.label("chunk-nvda-1")
    s.post_ids.update({"t012", "t007"})
    st = store(redis_fake, settings)
    await st.save(s)

    raw = await redis_fake.get(f"ae:sess:{s.session_id}")
    assert raw is not None and json.loads(raw)                 # plain JSON under the plan's key

    got = await st.load(s.session_id, key_id())
    assert got is not None
    assert got.session_id == s.session_id
    assert got.user_id == key_id()
    assert got.user_turn_id == 1
    assert got.user_messages == ["Що пишуть про NVDA?"]
    assert got.history == s.history
    assert got.past_sources == s.past_sources
    assert got.labels == {"chunk-nvda-1": "S1"}
    assert got.post_ids == {"t012", "t007"}
    assert got.known_sources() == {"S1", "P:t012", "P:t007"}
    assert got.label("chunk-nvda-2") == "S2"                   # the numbering goes on, not restarted


async def test_store_load_foreign_or_unknown_is_none(redis_fake, settings):
    from agent.session import Session
    s = Session(user_id=key_id())
    s.start_turn("NVDA?")
    st = store(redis_fake, settings)
    await st.save(s)
    assert await st.load(s.session_id, key_id(OTHER_KEY)) is None
    assert await st.load("0" * 32, key_id()) is None


async def test_ttl_set(client, auth, redis_fake, settings):
    assert ttl_s(settings) == 86400
    r = await ask(client, "Що пишуть про NVDA?")
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    ttl = await redis_fake.ttl(f"ae:sess:{sid}")
    assert ttl_s(settings) - 5 <= ttl <= ttl_s(settings)
    await redis_fake.expire(f"ae:sess:{sid}", 100)             # the next turn sets the full TTL again
    r2 = await ask(client, "А про TSLA?", sid)
    assert r2.status_code == 200, r2.text
    assert await redis_fake.ttl(f"ae:sess:{sid}") >= ttl_s(settings) - 5


async def test_lock_release_needs_token(redis_fake, settings):
    st = store(redis_fake, settings)
    sid = "a" * 32
    token = await st.lock(sid)
    assert token
    pttl = await redis_fake.pttl(f"ae:sess:{sid}:lock")
    assert 0 < pttl <= 120_000                                 # SET NX PX: never a lock without expiry
    assert await st.lock(sid) is None                          # busy
    assert await st.unlock(sid, "not-the-token") is False
    assert await redis_fake.get(f"ae:sess:{sid}:lock") == token   # the wrong token did not release it
    assert await st.unlock(sid, token) is True
    assert await redis_fake.exists(f"ae:sess:{sid}:lock") == 0
    assert await st.lock(sid)                                  # free again


# ---------------------------------------------------------------- API


async def test_second_turn_continues_session(client, auth, llm):
    r1 = await ask(client, "Що пишуть про NVDA?")
    assert r1.status_code == 200, r1.text
    sid = r1.json()["session_id"]
    r2 = await ask(client, "А коротше?", sid)
    assert r2.status_code == 200, r2.text
    assert r2.json()["session_id"] == sid
    assert r2.json()["user_turn_id"] == 2
    contents = [m.get("content") for m in llm.calls[-1]["messages"]]
    assert "Що пишуть про NVDA?" in contents                   # turn 1 is in the history the model got


async def test_foreign_key_404(client, llm, redis_fake):
    from api.schemas import ErrorBody
    r1 = await ask(client, "Що пишуть про NVDA?")
    assert r1.status_code == 200, r1.text
    sid = r1.json()["session_id"]
    before = await redis_fake.get(f"ae:sess:{sid}")
    n = len(llm.calls)
    r = await ask(client, "Додай її у watchlist", sid, key=OTHER_KEY)
    assert r.status_code == 404, r.text
    assert ErrorBody.model_validate(r.json()).error == "not_found"
    assert "NVDA" not in r.text                                # nothing of the other key's session leaks
    assert len(llm.calls) == n                                 # no model call
    assert await redis_fake.get(f"ae:sess:{sid}") == before    # the owner's session is untouched


async def test_unknown_session_404(client, llm):
    from api.schemas import ErrorBody
    r = await ask(client, "Що пишуть про NVDA?", "0123456789abcdef0123456789abcdef")
    assert r.status_code == 404, r.text
    assert ErrorBody.model_validate(r.json()).error == "not_found"
    assert llm.calls == []


async def test_same_session_concurrent_409(settings, redis_fake, auth):
    from api.schemas import ErrorBody
    llm = SignallingLLM(delay=0.4)
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        r1 = await ask(client, "Що пишуть про NVDA?")
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session_id"]
        lock = f"ae:sess:{sid}:lock"
        assert await redis_fake.exists(lock) == 0               # released after turn 1

        llm.called.clear()
        first = asyncio.create_task(ask(client, "А про TSLA?", sid))
        # until the first request's model call has started: the lock is taken before the turn runs, so it is held
        # now (an event, not a polling window; the 30 s only bound a real hang, an early end of `first` ends it)
        await wait_event_or_task(llm.called, first)
        assert llm.called.is_set(), first.result().text if first.done() else "no model call within 30 s"
        assert await redis_fake.exists(lock) == 1
        assert 0 < await redis_fake.pttl(lock) <= 120_000       # PX TTL on the lock
        second = await ask(client, "А про MU?", sid)
        assert second.status_code == 409, second.text
        assert ErrorBody.model_validate(second.json()).error == "session_busy"
        # the busy request did not call the model (checked by its text: the first request's own model call may
        # start while the second one is answered, so a call count races)
        assert not any("А про MU?" in str(m.get("content")) for c in llm.calls for m in c["messages"])
        r = await first
        assert r.status_code == 200, r.text

        assert await redis_fake.exists(lock) == 0               # released after the turn
        third = await ask(client, "А про GS?", sid)
        assert third.status_code == 200, third.text
        assert third.json()["user_turn_id"] == 3                # the 409 request did not count as a turn

        both = await asyncio.gather(ask(client, "Q1?", sid), ask(client, "Q2?", sid))
    assert sorted(r.status_code for r in both) == [200, 409], [r.text for r in both]


def watchlist_script():
    """turn 1: a plain answer; turn 2: add_to_watchlist(NVDA) then an answer after the guard's message."""
    add = call("add_to_watchlist", json.dumps({"ticker": "NVDA", "reason": "the user asked to follow it",
                                               "source_ids": ["S1"]}), "w1")
    return [text_reply("Про NVDA пишуть різне."), tool_reply(add), text_reply("Не додав.")]


def guard_message(llm) -> str:
    """The tool message the model got for the add_to_watchlist call (the guard's NOT DONE text)."""
    msgs = [m for m in llm.calls[-1]["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "w1"]
    assert len(msgs) == 1, llm.calls[-1]["messages"]
    return msgs[0]["content"]


async def test_turn2_taint_uses_turn1_message(settings, redis_fake, auth):
    llm = FakeLLM(watchlist_script())
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        r1 = await ask(client, "Що пишуть про NVDA?")
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session_id"]
        r2 = await ask(client, "Додай її у watchlist", sid)      # "it": no ticker in this message
        assert r2.status_code == 200, r2.text
    msg = guard_message(llm)
    assert msg.startswith("NOT DONE")                           # autonomy confirm, nobody to ask / no S1 yet
    assert "did not name" not in msg, msg                       # ... but the taint check passed: turn 1 named NVDA
    sess = json.loads(await redis_fake.get(f"ae:sess:{sid}"))
    assert "Що пишуть про NVDA?" in json.dumps(sess, ensure_ascii=False)


async def test_turn2_taint_blocks_without_session(settings, redis_fake, auth):
    """Control: the same "add it" in a new session (no turn 1) is blocked by the taint check."""
    llm = FakeLLM(watchlist_script()[1:])
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as client:
        r = await ask(client, "Додай її у watchlist")
        assert r.status_code == 200, r.text
    assert "did not name NVDA" in guard_message(llm)
