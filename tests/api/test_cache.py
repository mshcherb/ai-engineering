"""HW4 A9 (plan §1.2, §2.2, §2.3; items 4-5, E6): the response cache of POST /v1/ask.

Order in the request: auth -> schema -> [guardrails, 3b] -> rate -> budget -> CACHE -> session -> turn. A hit answers
from Redis without calling the model and creates a NEW session from the cached snapshot (so follow-ups and the taint
check work); the rate limit still counts a hit (it runs before the cache).

    ae:cache:v1:{sha256(canonical_json(parts))}   JSON {response, session_snapshot}, SET EX api.cache.ttl_s (86400)
    ae:stale:v1:{same hash}                       the same value, SET EX api.cache.stale_ttl_s (7 days); read only
                                                  for degradation (D6, 3b), never as a normal hit
The key is NOT only the text (E6): parts = q (NFKC -> collapsed spaces -> strip -> casefold), run, model,
temperature, top_p, prompt (version + file sha), tools (versions + descriptions sha), final_call, limits, today
(agent date in api.timezone), mcp_group, autonomy, corpus (digest, computed once per process), guardrails
(version), schema (CACHE_SCHEMA = 1).

Not cached (neither written; rows 1, 5, 6, 7 also not read): a turn of an existing session (session_id given),
a turn with memory_writes, with side_effect_attempts, an error / partial answer (llm_error, partial, stop != answer,
a tool record with error_kind timeout | unavailable | schema | exception), a question with PII, active FAULTS or
LLM_FAULTS, a request with no_cache: true.

Seams (to implement):
- api/cache.py:
    CACHE_SCHEMA = 1
    PART_FIELDS: the field names above (a frozenset / tuple of str)
    normalize_question(q: str) -> str                NFKC, whitespace runs -> one space, strip, casefold
    cache_parts(runtime, question: str) -> dict      exactly PART_FIELDS; q = normalize_question(question),
                                                     today = runtime.today() (read per call), the rest from the
                                                     runtime's digests (AgentRuntime computes the prompt / tools /
                                                     corpus digests once, e.g. runtime.cache_digests, at start)
    cache_key(parts: dict) -> str                    "ae:cache:v1:" + sha256 hex of the canonical JSON of parts
                                                     (sorted keys: dict order does not matter)
    stale_key(parts: dict) -> str                    "ae:stale:v1:" + the same hash
    contains_pii(text: str) -> bool                  PII check (3b B1: guardrails.pii.contains_pii): raw PII or
                                                     its <PII:...> masks in the text; the question is masked on
                                                     admission, so a masked question still says True -> the cache
                                                     is neither read nor written. A turn whose answer held PII
                                                     (trace["pii_output_types"]) is not written either; PII only
                                                     in tool results (masked before the model) does not stop it.
    class ResponseCache(redis, ttl_s: int, stale_ttl_s: int)
        async get(parts) -> dict | None              the fresh value {response, session_snapshot}
        async set(parts, value: dict) -> None        SET fresh EX ttl_s and stale EX stale_ttl_s
        async get_stale(parts) -> dict | None
- api.settings.Settings.cache: ttl_s (config api.cache.ttl_s = 86400), stale_ttl_s (api.cache.stale_ttl_s = 604800);
  Settings.load(cache={"ttl_s": N}) overrides.
- AskRequest.no_cache: bool = False.
- Response header X-Cache on every 200 of /v1/ask: "hit", "miss" (looked up, not found) or "bypass" (not looked up:
  session turn, PII, faults, no_cache); a bypassed request may also say "miss", never "hit".
- api.service.AgentService still calls the turn through the module global api.service.arun_turn and decides
  cacheability from the trace it returns (the error tests wrap it to inject trace fields).
- The cache does not depend on Settings.start_mcp: mcp_group = Settings.mcp_client_group or config agent.mcp.group.
"""
import copy
import json
import re

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM, call, text_reply, tool_reply

pytestmark = pytest.mark.anyio

Q = "Що пишуть про NVDA?"
FRESH = "ae:cache:v1:*"
STALE = "ae:stale:v1:*"
STALE_TTL = 7 * 86400
NOT_HIT = ("miss", "bypass")                # X-Cache of a request that did not come from the cache
EXPECTED_FIELDS = {"q", "run", "model", "temperature", "top_p", "prompt", "tools", "final_call", "limits", "today",
                   "mcp_group", "autonomy", "corpus", "guardrails", "schema"}


def key_id(key: str = API_KEY) -> str:
    from api.settings import key_digest
    return key_digest(key)[:16]


async def ask(client, question=Q, session_id=None, key=API_KEY, **extra):
    body = {"question": question, **extra}
    if session_id is not None:
        body["session_id"] = session_id
    return await client.post("/v1/ask", json=body, headers={"X-API-Key": key})


def xcache(r) -> str | None:
    return r.headers.get("X-Cache")


async def fresh_keys(redis) -> list[str]:
    return sorted(await redis.keys(FRESH))


async def stale_keys(redis) -> list[str]:
    return sorted(await redis.keys(STALE))


def settings_with(tmp_path, patch_cfg=None, **overrides):
    """Settings over a copy of config.yaml changed by patch_cfg(cfg), test defaults (no MCP, no warm-up)."""
    from api.settings import Settings
    from rag.rewrite import load_config
    cfg = copy.deepcopy(load_config())
    if patch_cfg is not None:
        patch_cfg(cfg)
    values = dict(start_mcp=False, warm_index=False, watchlist_db=str(tmp_path / "watchlist.sqlite"),
                  memory_db=str(tmp_path / "memory.sqlite"))
    values.update(overrides)
    return Settings.load(cfg=cfg, **values)


def patch_turn(monkeypatch, mutate):
    """The real turn, then mutate(trace): the service decides cacheability from what arun_turn returned."""
    import api.service
    real = api.service.arun_turn

    async def wrapped(*args, **kwargs):
        trace = await real(*args, **kwargs)
        mutate(trace)
        return trace
    monkeypatch.setattr(api.service, "arun_turn", wrapped)


async def assert_not_cached(client, llm, redis, question=Q, **extra):
    """Two identical requests: both reach the model, nothing is written under ae:cache / ae:stale."""
    r1 = await ask(client, question, **extra)
    r2 = await ask(client, question, **extra)
    for r in (r1, r2):
        if r.status_code == 200:                                # an error answer (llm_error -> 503) has no X-Cache
            assert xcache(r) in NOT_HIT, (r.status_code, r.headers, r.text)
    assert len(llm.calls) == 2, len(llm.calls)
    assert await fresh_keys(redis) == []
    assert await stale_keys(redis) == []
    return r1, r2


# ---------------------------------------------------------------- hit / miss


async def test_hit_second_identical_request(client, llm, redis_fake):
    r1 = await ask(client)
    assert r1.status_code == 200, r1.text
    assert xcache(r1) == "miss"
    assert len(llm.calls) == 1
    assert len(await fresh_keys(redis_fake)) == 1

    r2 = await ask(client)
    assert r2.status_code == 200, r2.text
    assert xcache(r2) == "hit"
    assert len(llm.calls) == 1                                  # the model is not called again
    assert r2.json()["answer"] == r1.json()["answer"] == ANSWER
    assert r2.json()["trace_id"] != r1.json()["trace_id"]       # a new request, its own trace_id

    # normalization: spaces and case do not change the key
    r3 = await ask(client, "  що   ПИШУТЬ  про nvda?  ")
    assert r3.status_code == 200, r3.text
    assert xcache(r3) == "hit"
    assert len(llm.calls) == 1
    assert len(await fresh_keys(redis_fake)) == 1

    r4 = await ask(client, "Що пишуть про TSLA?")               # another question: a miss
    assert xcache(r4) == "miss"
    assert len(llm.calls) == 2


async def two_deployments(sa, sb, redis):
    """Deployment A answers Q twice (miss, hit); then B (one part of the key differs) over the same Redis."""
    llm = EndlessLLM()
    async with running(make_app(sa, redis=redis, llm=llm)) as c:
        r1, r2 = await ask(c), await ask(c)
    async with running(make_app(sb, redis=redis, llm=llm)) as c:
        r3, r4 = await ask(c), await ask(c)
    for r in (r1, r2, r3, r4):
        assert r.status_code == 200, r.text
    assert [xcache(r) for r in (r1, r2, r3, r4)] == ["miss", "hit", "miss", "hit"]
    assert len(llm.calls) == 2
    assert len(await fresh_keys(redis)) == 2


async def test_prompt_version_change_misses(tmp_path, openai_fake, redis_fake):
    a = settings_with(tmp_path)
    assert a.cfg["agent"]["prompt_version"] != "agent_v6"

    def older_prompt(cfg):
        cfg["agent"]["prompt_version"] = "agent_v6"
    await two_deployments(a, settings_with(tmp_path, older_prompt), redis_fake)


async def test_model_change_misses(tmp_path, openai_fake, redis_fake):
    a = settings_with(tmp_path)
    assert a.cfg["runs"][a.cfg["agent"]["run"]]["model"] != a.cfg["runs"]["haiku55_t0"]["model"]

    def other_model(cfg):
        cfg["agent"]["run"] = "haiku55_t0"
    await two_deployments(a, settings_with(tmp_path, other_model), redis_fake)


async def test_mcp_group_change_misses(tmp_path, openai_fake, redis_fake):
    await two_deployments(settings_with(tmp_path, mcp_client_group="basic"),
                          settings_with(tmp_path, mcp_client_group="premium"), redis_fake)


async def test_today_change_misses(client, llm, redis_fake, monkeypatch):
    import api.runtime
    monkeypatch.setattr(api.runtime.AgentRuntime, "today", lambda self: "2026-12-08")
    r1, r2 = await ask(client), await ask(client)
    assert [xcache(r1), xcache(r2)] == ["miss", "hit"]
    monkeypatch.setattr(api.runtime.AgentRuntime, "today", lambda self: "2026-12-09")   # midnight in api.timezone
    r3, r4 = await ask(client), await ask(client)
    assert [xcache(r3), xcache(r4)] == ["miss", "hit"]
    assert len(llm.calls) == 2
    assert len(await fresh_keys(redis_fake)) == 2


# ---------------------------------------------------------------- the key (E6)


BASE_PARTS = {"q": "що пишуть про nvda?", "run": "gpt4o_mini_t0", "model": "openai/gpt-4o-mini",
              "temperature": 0.0, "top_p": 1.0, "prompt": "agent_v7:" + "a" * 64, "tools": "v6+v2:" + "b" * 64,
              "final_call": "agent_partial_v2", "limits": {"max_steps": 6, "max_usd": 0.01},
              "today": "2026-12-08", "mcp_group": "basic", "autonomy": "confirm", "corpus": "c" * 64,
              "guardrails": "g1", "schema": 1}
CHANGES = {"run": "gpt4o_mini_t07", "model": "anthropic/claude-haiku-5.5", "temperature": 0.7, "top_p": 0.9,
           "prompt": "agent_v6:" + "a" * 64, "tools": "v6+v2:" + "d" * 64, "final_call": "agent_partial_v1",
           "limits": {"max_steps": 7, "max_usd": 0.01}, "today": "2026-12-09", "mcp_group": "premium",
           "autonomy": "read_only", "corpus": "e" * 64, "guardrails": "g2", "schema": 2}


def test_base_parts_cover_every_field():
    assert set(BASE_PARTS) == set(CHANGES) | {"q"} == EXPECTED_FIELDS


@pytest.mark.parametrize("field", sorted(CHANGES))
def test_key_not_only_text(field):
    from api.cache import cache_key, stale_key
    base = cache_key(dict(BASE_PARTS))
    assert re.fullmatch(r"ae:cache:v1:[0-9a-f]{64}", base), base
    assert cache_key(dict(reversed(list(BASE_PARTS.items())))) == base     # canonical: key order does not matter
    assert stale_key(dict(BASE_PARTS)) == "ae:stale:v1:" + base.rsplit(":", 1)[1]
    changed = {**BASE_PARTS, field: CHANGES[field]}
    assert cache_key(changed) != base, field                               # same text, another key


async def test_cache_parts_from_runtime(client, app, settings):
    """cache_parts takes every non-text part from the runtime / settings; q is normalized; today per call."""
    from api.cache import CACHE_SCHEMA, PART_FIELDS, cache_parts, normalize_question
    assert CACHE_SCHEMA == 1 and set(PART_FIELDS) == EXPECTED_FIELDS
    assert normalize_question("  Що\tПИШУТЬ \n про  NVDA?  ") == "що пишуть про nvda?"
    assert normalize_question("ＮＶＤＡ") == "nvda"                         # NFKC (full-width letters)
    rt = app.state.runtime
    parts = cache_parts(rt, "  Що   пишуть про NVDA? ")
    assert set(parts) == EXPECTED_FIELDS
    cfg = settings.cfg
    run = cfg["agent"]["run"]
    assert parts["q"] == "що пишуть про nvda?"
    assert parts["run"] == run and parts["model"] == cfg["runs"][run]["model"]
    assert parts["temperature"] == cfg["runs"][run]["temperature"] and parts["top_p"] == cfg["runs"][run]["top_p"]
    assert cfg["agent"]["prompt_version"] in json.dumps(parts["prompt"])
    assert cfg["agent"]["tools_version"] in json.dumps(parts["tools"])
    assert parts["today"] == rt.today()
    assert parts["mcp_group"] == (settings.mcp_client_group or cfg["agent"]["mcp"]["group"])
    assert parts["autonomy"] == settings.autonomy
    assert parts["corpus"] and parts["schema"] == CACHE_SCHEMA
    assert cache_parts(rt, "що пишуть про nvda?") == parts


# ---------------------------------------------------------------- TTL and value


async def test_ttl_set(tmp_path, openai_fake, redis_fake, llm):
    s = settings_with(tmp_path)
    assert s.cache.ttl_s == 86400 and s.cache.stale_ttl_s == STALE_TTL
    async with running(make_app(s, redis=redis_fake, llm=llm)) as c:
        r = await ask(c)
        assert r.status_code == 200, r.text
    [fresh], [stale] = await fresh_keys(redis_fake), await stale_keys(redis_fake)
    assert fresh.rsplit(":", 1)[1] == stale.rsplit(":", 1)[1]                # one hash, two prefixes
    assert 86400 - 10 < await redis_fake.ttl(fresh) <= 86400
    assert STALE_TTL - 10 < await redis_fake.ttl(stale) <= STALE_TTL
    value = json.loads(await redis_fake.get(fresh))
    assert set(value) == {"response", "session_snapshot"}
    assert value["response"]["answer"] == ANSWER

    # the fresh TTL follows the setting; ResponseCache directly
    from api.cache import ResponseCache
    rc = ResponseCache(redis_fake, ttl_s=1234, stale_ttl_s=STALE_TTL)
    parts = {**BASE_PARTS, "q": "інше питання"}
    assert await rc.get(parts) is None and await rc.get_stale(parts) is None
    await rc.set(parts, {"response": {"answer": "x"}, "session_snapshot": {}})
    assert (await rc.get(parts))["response"]["answer"] == "x"
    assert (await rc.get_stale(parts))["response"]["answer"] == "x"
    from api.cache import cache_key, stale_key
    assert 1234 - 10 < await redis_fake.ttl(cache_key(parts)) <= 1234
    assert STALE_TTL - 10 < await redis_fake.ttl(stale_key(parts)) <= STALE_TTL
    await redis_fake.delete(cache_key(parts))                                 # fresh gone: get misses, stale stays
    assert await rc.get(parts) is None
    assert (await rc.get_stale(parts))["response"]["answer"] == "x"


async def test_stale_is_not_a_normal_hit(client, llm, redis_fake):
    """ae:stale:v1 is only for degradation (D6): with the fresh copy expired, a healthy model answers again."""
    r1 = await ask(client)
    [fresh] = await fresh_keys(redis_fake)
    await redis_fake.delete(fresh)
    r2 = await ask(client)
    assert [xcache(r1), xcache(r2)] == ["miss", "miss"]
    assert len(llm.calls) == 2


# ---------------------------------------------------------------- what is not cached


def set_llm_error(t):
    t["stop"], t["partial"], t["answer_source"] = "llm_error: APIConnectionError: down", True, "code"


def set_partial(t):
    t["stop"], t["partial"], t["answer_source"] = "max_steps: 6 model calls", True, "final_call"


def set_stop_not_answer(t):
    t["stop"] = "max_usd: 0.0100 used + ~0.0010 for the next call > 0.01"


def tool_failed(kind):
    def mutate(t):
        t["tool_calls"].append({"step": 1, "id": "x1", "name": "search_docs", "args": "{}", "args_norm": "{}",
                                "result": f"ERROR: {kind}: ...", "status": "error", "error_kind": kind,
                                "error_detail": None, "attempts": [], "ms": 1, "mcp": False})
    return mutate


@pytest.mark.parametrize("mutate", [set_llm_error, set_partial, set_stop_not_answer, tool_failed("timeout"),
                                    tool_failed("unavailable"), tool_failed("schema"), tool_failed("exception")],
                         ids=["llm_error", "partial", "stop_not_answer", "tool_timeout", "tool_unavailable",
                              "tool_schema", "tool_exception"])
async def test_error_not_cached(client, llm, redis_fake, monkeypatch, mutate):
    patch_turn(monkeypatch, mutate)
    await assert_not_cached(client, llm, redis_fake)


async def test_ok_tool_call_is_cached(client, llm, redis_fake, monkeypatch):
    """Control for test_error_not_cached: the same wrapper with a successful tool record still caches."""
    def ok_tool(t):
        tool_failed("none")(t)
        t["tool_calls"][-1].update(status="ok", result="{}")
    patch_turn(monkeypatch, ok_tool)
    r1, r2 = await ask(client), await ask(client)
    assert [xcache(r1), xcache(r2)] == ["miss", "hit"]
    assert len(llm.calls) == 1


async def test_session_turn2_not_cached(client, llm, redis_fake):
    r1 = await ask(client)
    assert xcache(r1) == "miss"
    sid = r1.json()["session_id"]
    assert len(await fresh_keys(redis_fake)) == 1

    r2 = await ask(client, "А що про TSLA?", sid)              # turn 2: not written
    assert r2.status_code == 200, r2.text
    assert xcache(r2) in NOT_HIT, r2.headers
    assert len(await fresh_keys(redis_fake)) == 1

    r3 = await ask(client, Q, sid)                              # turn 3 = the cached text: not read either
    assert r3.status_code == 200, r3.text
    assert xcache(r3) in NOT_HIT, r3.headers
    assert r3.json()["session_id"] == sid and r3.json()["user_turn_id"] == 3
    assert len(llm.calls) == 3
    assert len(await fresh_keys(redis_fake)) == 1


async def test_pii_request_not_cached(client, llm, redis_fake):
    """3b B1: the real detector (guardrails.pii). A question with PII is neither read from nor written to the
    cache (it is masked on admission; the masks still mark it); a question without PII is (control)."""
    import api.cache
    pii_q = "Мій email ivan.petrenko@example.com. Що пишуть про NVDA?"
    assert api.cache.contains_pii(pii_q) and api.cache.contains_pii("Мій email <PII:EMAIL>. Що пишуть про NVDA?")
    assert not api.cache.contains_pii(Q)
    await assert_not_cached(client, llm, redis_fake, pii_q)

    r1, r2 = await ask(client), await ask(client)
    assert [xcache(r1), xcache(r2)] == ["miss", "hit"]
    assert len(llm.calls) == 3


def contact_app(settings, redis_fake, monkeypatch, script):
    """An app whose only tool `contact` returns a text with an e-mail (PII in a tool result)."""
    import api.runtime
    from agent.tools import Args, Out, make_tool

    class NoArgs(Args):
        pass

    class Note(Out):
        label: str
        text: str

    contact = make_tool(NoArgs, Note, lambda a: {"label": "S9", "text": "Пишіть на ivan.petrenko@example.com"})
    monkeypatch.setattr(api.runtime.AgentRuntime, "registry", lambda self, session: {"contact": contact})
    monkeypatch.setattr(api.runtime.AgentRuntime, "specs", lambda self, registry: [])
    llm = FakeLLM(script)
    return make_app(settings, redis=redis_fake, llm=llm), llm


async def test_pii_answer_not_cached(settings, redis_fake, monkeypatch):
    """3b B1: a question without PII whose answer holds PII is answered masked and not cached."""
    script = [text_reply("Пишіть на ivan.petrenko@example.com")] * 2
    app, llm = contact_app(settings, redis_fake, monkeypatch, script)
    async with running(app) as c:
        for _ in range(2):
            r = await ask(c, Q)
            assert r.status_code == 200, r.text
            assert xcache(r) in NOT_HIT, r.headers
            assert "ivan.petrenko@example.com" not in r.text
    assert len(llm.calls) == len(script)
    assert await fresh_keys(redis_fake) == [] and await stale_keys(redis_fake) == []


async def test_pii_only_in_tool_result_is_cached(settings, redis_fake, monkeypatch):
    """Changed in 3b (smoke step 4): PII only in a tool result is masked before the model sees it (Q7), so it
    cannot reach the answer; plan §2.2 row 5 means requests with PII. Such a turn is cached; pii_types still
    counts the tool-result mask."""
    from api.service import uncacheable_reason
    script = [tool_reply(call("contact")), text_reply("Контакт є в нотатці.")]
    app, llm = contact_app(settings, redis_fake, monkeypatch, script)
    async with running(app) as c:
        r1, r2 = await ask(c, Q), await ask(c, Q)
    assert [r1.status_code, r2.status_code] == [200, 200], r1.text
    assert [xcache(r1), xcache(r2)] == ["miss", "hit"]
    assert "ivan.petrenko@example.com" not in r1.text + r2.text
    assert len(llm.calls) == len(script) and len(await fresh_keys(redis_fake)) == 1
    assert uncacheable_reason({"stop": "answer", "pii_types": ["EMAIL"]}) is None           # tool result only
    assert uncacheable_reason({"stop": "answer", "pii_types": ["EMAIL"], "pii_input_types": ["EMAIL"]}) == "pii"
    assert uncacheable_reason({"stop": "answer", "pii_types": ["CARD"], "pii_output_types": ["CARD"]}) == "pii"


def watchlist_turn():
    add = call("add_to_watchlist", json.dumps({"ticker": "NVDA", "reason": "the user asked to follow it",
                                               "source_ids": ["S1"]}), "w1")
    return [tool_reply(add), text_reply("Не додав.")]


async def test_side_effect_not_cached(settings, redis_fake):
    llm = FakeLLM(watchlist_turn() * 2)
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        for _ in range(2):
            r = await ask(c, "Додай NVDA у watchlist")
            assert r.status_code == 200, r.text
            assert xcache(r) in NOT_HIT, r.headers
    assert len(llm.calls) == 4                                  # both turns reached the model (and the guard)
    assert await fresh_keys(redis_fake) == [] and await stale_keys(redis_fake) == []


def remember_turn():
    fact = call("remember_fact", json.dumps({"type": "interest", "key": "banks",
                                             "text": "Користувач стежить за банками"}), "m1")
    return [tool_reply(fact), text_reply("Запам'ятав.")]


async def test_remember_fact_turn_not_cached(settings, redis_fake):
    assert settings.memory
    llm = FakeLLM(remember_turn() * 2)
    q = "Запам'ятай: Користувач стежить за банками"
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        for _ in range(2):
            r = await ask(c, q)
            assert r.status_code == 200, r.text
            assert xcache(r) in NOT_HIT, r.headers
    assert len(llm.calls) == 4
    assert await fresh_keys(redis_fake) == [] and await stale_keys(redis_fake) == []


async def test_hit_restores_session_snapshot(client, llm, redis_fake):
    from api.sessions import SessionStore
    r1 = await ask(client)
    sid1 = r1.json()["session_id"]
    r2 = await ask(client)
    assert xcache(r2) == "hit"
    body = r2.json()
    sid2 = body["session_id"]
    assert sid2 != sid1                                         # a NEW session, not the first one
    assert body["user_turn_id"] == 1

    st = SessionStore(redis_fake, 86400)
    s2 = await st.load(sid2, key_id())
    assert s2 is not None, "the hit did not store a session"
    assert s2.user_id == key_id()
    assert s2.user_messages == [Q]
    assert any(m.get("role") == "assistant" and ANSWER in (m.get("content") or "") for m in s2.history), s2.history
    s1 = await st.load(sid1, key_id())
    assert s1.user_messages == [Q]                              # the original session is untouched

    r3 = await ask(client, "А що про TSLA?", sid2)              # follow-up on the restored session
    assert r3.status_code == 200, r3.text
    assert r3.json()["session_id"] == sid2 and r3.json()["user_turn_id"] == 2
    assert len(llm.calls) == 2
    sent = llm.calls[-1]["messages"]
    assert any(m.get("role") == "user" and m.get("content") == Q for m in sent), sent      # history of turn 1
    s2 = await st.load(sid2, key_id())
    assert s2.user_messages == [Q, "А що про TSLA?"]           # the taint check of turn 2 sees turn 1


async def test_no_cache_flag(client, llm, redis_fake):
    r1 = await ask(client, no_cache=True)                       # not written
    assert r1.status_code == 200, r1.text
    assert xcache(r1) in NOT_HIT, r1.headers
    assert await fresh_keys(redis_fake) == []
    r2 = await ask(client)                                      # a normal request: miss, written
    assert xcache(r2) == "miss"
    assert len(await fresh_keys(redis_fake)) == 1
    r3 = await ask(client, no_cache=True)                       # not read
    assert r3.status_code == 200, r3.text
    assert xcache(r3) in NOT_HIT, r3.headers
    assert len(llm.calls) == 3


@pytest.mark.parametrize("which", ["FAULTS", "LLM_FAULTS"])
async def test_faults_active_not_cached(tmp_path, openai_fake, redis_fake, monkeypatch, which):
    if which == "FAULTS":
        monkeypatch.setenv("FAULTS", "503")                     # every tool fails (EndlessLLM calls none)
        s = settings_with(tmp_path)
    else:
        s = settings_with(tmp_path, llm_faults="503:backup")
    llm = EndlessLLM()
    async with running(make_app(s, redis=redis_fake, llm=llm)) as c:
        await assert_not_cached(c, llm, redis_fake)
