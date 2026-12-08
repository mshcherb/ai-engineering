"""HW4 A8 (plan §2.3, §2.7): per-key rate limit and daily budget in Redis, checked after auth and schema and
before the model (order: auth -> schema -> [guardrails, 3b] -> rate -> budget -> [cache, A9] -> session).

    ae:rl:{key_id}:{epoch_min}       int; MULTI INCR + EXPIRE 120 EXEC in ONE redis pipeline(transaction=True);
                                     count > api.rate_limit.per_minute -> 429 rate_limited,
                                     Retry-After = 60 - int(now) % 60
    ae:budget:{key_id}:{YYYYMMDD}    hash {usd_micro, tokens}; the date is today in api.timezone (Europe/Kyiv).
                                     Before the turn HMGET: refused (429 budget_exhausted, Retry-After = whole seconds
                                     to the next midnight in api.timezone) when
                                       usd_micro + reserve > daily_usd * 1e6, reserve = agent.limits.max_usd in micro-$
                                       (the most one turn may spend), or tokens >= api.budget.daily_tokens.
                                     After the turn MULTI HINCRBY usd_micro, HINCRBY tokens, EXPIRE 172800 EXEC:
                                       usd_micro += round(1e6 * (usage.usd_real if not None else usage.usd)),
                                       tokens += tokens_in + tokens_out.
Redis unreachable -> 503 + Retry-After before the model is called (fail closed).

Seams (to implement):
- api/limits.py:
    now() -> float                   epoch seconds (time.time()); the ONE clock of the module: every rate / budget
                                     computation calls it through the module global at call time, so tests freeze
                                     it with monkeypatch.setattr(api.limits, "now", lambda: T)
    rate_key(key_id, epoch_min) -> "ae:rl:{key_id}:{epoch_min}"
    budget_key(key_id, day: "YYYYMMDD") -> "ae:budget:{key_id}:{day}"
    (classes / functions doing the checks are free; the route uses the redis client from api.deps.get_redis)
- api.settings.Settings (config.yaml api:, extra="forbid"):
    rate_limit.per_minute: int > 0            config api.rate_limit.per_minute
    budget.daily_usd: float > 0               config api.budget.daily_usd
    budget.daily_tokens: int > 0              config api.budget.daily_tokens
  Settings.load(rate_limit={"per_minute": N}, budget={"daily_usd": X, "daily_tokens": Y}) overrides them.
- ErrorBody.error codes: "rate_limited", "budget_exhausted"; both 429 with an integer Retry-After header."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from conftest import FakeLLM, text_reply

pytestmark = pytest.mark.anyio

OTHER_KEY = "other-key-0123456789"          # the second key of API_KEYS in apifix.openai_fake
# 2026-12-07 22:30:15 UTC = 2026-12-08 00:30:15 Europe/Kyiv (EET, UTC+2): the UTC date and the Kyiv date differ
T = 1796682615.0
KYIV_DAY = "20261208"
RATE_RETRY = 45                             # 60 - 15
MIDNIGHT_RETRY = 86400 - (30 * 60 + 15)     # to 2026-12-09 00:00 Kyiv = 84585
BUDGET_TTL = 172800


def key_id(key: str = API_KEY) -> str:
    from api.settings import key_digest
    return key_digest(key)[:16]


def rl_key(kid: str) -> str:
    return f"ae:rl:{kid}:{int(T) // 60}"


def budget_key(kid: str) -> str:
    return f"ae:budget:{kid}:{KYIV_DAY}"


@pytest.fixture
def frozen(monkeypatch):
    import api.limits
    monkeypatch.setattr(api.limits, "now", lambda: T)
    return T


def limit_settings(tmp_path, per_minute=100, daily_usd=10.0, daily_tokens=10_000_000):
    from api.settings import Settings
    return Settings.load(start_mcp=False, warm_index=False,
                         watchlist_db=str(tmp_path / "watchlist.sqlite"), memory_db=str(tmp_path / "memory.sqlite"),
                         rate_limit={"per_minute": per_minute},
                         budget={"daily_usd": daily_usd, "daily_tokens": daily_tokens})


async def ask(client, question="Що пишуть про NVDA?", key=API_KEY, **extra):
    return await client.post("/v1/ask", json={"question": question, **extra}, headers={"X-API-Key": key})


def error_of(r) -> str:
    from api.schemas import ErrorBody
    return ErrorBody.model_validate(r.json()).error


def test_clock_and_settings_seams(tmp_path, openai_fake):
    """The frozen instant is what the constants above say; the settings fields exist and load from config.yaml."""
    kyiv = datetime.fromtimestamp(T, ZoneInfo("Europe/Kyiv"))
    assert (kyiv.strftime("%Y%m%d"), kyiv.hour, kyiv.minute, kyiv.second) == (KYIV_DAY, 0, 30, 15)
    s = limit_settings(tmp_path, per_minute=7, daily_usd=0.5, daily_tokens=1234)
    assert (s.rate_limit.per_minute, s.budget.daily_usd, s.budget.daily_tokens) == (7, 0.5, 1234)
    from api.settings import Settings
    base = Settings.load()
    assert base.rate_limit.per_minute > 0 and base.budget.daily_usd > 0 and base.budget.daily_tokens > 0
    import api.limits
    assert api.limits.rate_key("k1", 5) == "ae:rl:k1:5"
    assert api.limits.budget_key("k1", KYIV_DAY) == f"ae:budget:k1:{KYIV_DAY}"


# ---------------------------------------------------------------- rate limit


async def test_rate_limit_429_retry_after(tmp_path, openai_fake, redis_fake, llm, frozen):
    s = limit_settings(tmp_path, per_minute=2)
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        for _ in range(2):
            r = await ask(client, no_cache=True)
            assert r.status_code == 200, r.text
        assert len(llm.calls) == 2

        r = await ask(client, no_cache=True)
        assert r.status_code == 429, r.text
        assert error_of(r) == "rate_limited"
        assert r.headers["Retry-After"] == str(RATE_RETRY)
        assert r.headers.get("X-Trace-Id")
        assert len(llm.calls) == 2                      # the model is not called on 429

        r = await ask(client, key=OTHER_KEY, no_cache=True)            # the limit is per key_id
        assert r.status_code == 200, r.text
        assert len(llm.calls) == 3


async def test_repeat_loop_hits_429(tmp_path, openai_fake, redis_fake, llm, frozen):
    """One client repeating the same request (A9 cache in place): the first is a miss, the next ones are cache hits
    (the model is called once), and a hit still counts toward the rate limit (rate runs before the cache), so the
    request over per_minute is 429 rate_limited."""
    s = limit_settings(tmp_path, per_minute=3)
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        seen = []
        for _ in range(3):
            r = await ask(client)
            assert r.status_code == 200, r.text
            seen.append(r.headers.get("X-Cache"))
        assert seen == ["miss", "hit", "hit"]
        assert len(llm.calls) == 1
        r = await ask(client)
        assert r.status_code == 429, r.text
        assert error_of(r) == "rate_limited"
        assert r.headers["Retry-After"] == str(RATE_RETRY)
        assert r.headers.get("X-Cache") != "hit"
        assert len(llm.calls) == 1
    assert await redis_fake.get(rl_key(key_id())) == "4"

async def test_incr_expire_in_one_multi(tmp_path, openai_fake, redis_fake, llm, frozen):
    """INCR and EXPIRE 120 of the ae:rl key go out in ONE transactional pipeline execute (never INCR alone, which
    would leave a key without expiry if the process died between the two)."""
    pipes = []                                          # (transaction kwarg, commands at each execute)
    real_pipeline = redis_fake.pipeline

    def spy_pipeline(*args, **kwargs):
        pipe = real_pipeline(*args, **kwargs)
        rec = {"transaction": kwargs.get("transaction", args[0] if args else True), "executes": []}
        pipes.append(rec)
        real_execute = pipe.execute

        async def execute(*a, **kw):
            rec["executes"].append([tuple(c[0]) for c in pipe.command_stack])
            return await real_execute(*a, **kw)
        pipe.execute = execute
        return pipe

    direct = []                                         # INCR / EXPIRE sent outside any pipeline

    def spy_direct(name):
        real = getattr(redis_fake, name)

        async def call(*a, **kw):
            direct.append((name, a))
            return await real(*a, **kw)
        return call

    redis_fake.pipeline = spy_pipeline
    for name in ("incr", "incrby", "expire", "set"):
        setattr(redis_fake, name, spy_direct(name))

    s = limit_settings(tmp_path, per_minute=5)
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        r = await ask(client)
        assert r.status_code == 200, r.text

    key = rl_key(key_id())

    def is_incr(c):
        return c[0].upper() in ("INCR", "INCRBY") and c[1] == key and (len(c) == 2 or int(c[2]) == 1)

    def is_expire(c):
        return c[0].upper() == "EXPIRE" and c[1] == key and int(c[2]) == 120

    hits = [(p, cmds) for p in pipes for cmds in p["executes"] if any(is_incr(c) for c in cmds)]
    assert len(hits) == 1, pipes                        # one INCR of this minute's key per request
    p, cmds = hits[0]
    assert p["transaction"] is True                     # MULTI ... EXEC
    assert any(is_expire(c) for c in cmds), cmds        # EXPIRE 120 in the same execute
    assert not [d for d in direct if d[1] and str(d[1][0]).startswith("ae:rl:")], direct
    assert await redis_fake.get(key) == "1"
    assert 110 < await redis_fake.ttl(key) <= 120


# ---------------------------------------------------------------- daily budget


def reserve_micro(settings) -> int:
    return round(float(settings.cfg["agent"]["limits"]["max_usd"]) * 1_000_000)


async def test_budget_exhausted_refuses_before_llm(tmp_path, openai_fake, redis_fake, llm, frozen):
    s = limit_settings(tmp_path, daily_usd=0.05)
    daily_micro = 50_000
    used = daily_micro - reserve_micro(s) + 1           # below the cap, but the next turn's reserve does not fit
    assert 0 < used < daily_micro
    await redis_fake.hset(budget_key(key_id()), mapping={"usd_micro": used, "tokens": 100})
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        r = await ask(client)
        assert r.status_code == 429, r.text
        assert error_of(r) == "budget_exhausted"
        assert r.headers["Retry-After"] == str(MIDNIGHT_RETRY)     # to midnight in Europe/Kyiv
        assert llm.calls == []                                     # refused before the model
        assert await redis_fake.hgetall(budget_key(key_id())) == {"usd_micro": str(used), "tokens": "100"}

        r = await ask(client, key=OTHER_KEY)                       # the budget is per key_id
        assert r.status_code == 200, r.text
        assert len(llm.calls) == 1


async def test_tokens_budget(tmp_path, openai_fake, redis_fake, llm, frozen):
    s = limit_settings(tmp_path, daily_usd=10.0, daily_tokens=5000)
    await redis_fake.hset(budget_key(key_id()), mapping={"usd_micro": 10, "tokens": 5000})
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        r = await ask(client)
        assert r.status_code == 429, r.text
        assert error_of(r) == "budget_exhausted"
        assert r.headers["Retry-After"] == str(MIDNIGHT_RETRY)
        assert llm.calls == []


class CostLLM(FakeLLM):
    """Every achat answers without tools with fixed usage: tokens_in/out, config-price usd, provider usd_real."""

    def __init__(self, tin, tout, usd, usd_real):
        super().__init__([])
        self.reply = dict(tin=tin, tout=tout, usd=usd, usd_real=usd_real)

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": [dict(m) for m in messages]})
        reply = text_reply(ANSWER, **self.reply)

        async def step(messages, specs, max_tokens):
            return reply
        return step


@pytest.mark.parametrize("usd_real, charged_micro", [(0.002345, 2345), (None, 777)], ids=["usd_real", "config_usd"])
async def test_budget_charged_from_real_usage(tmp_path, openai_fake, redis_fake, frozen, usd_real, charged_micro):
    llm = CostLLM(tin=1234, tout=56, usd=0.000777, usd_real=usd_real)
    s = limit_settings(tmp_path, daily_usd=10.0)
    key = budget_key(key_id())
    await redis_fake.hset(key, mapping={"usd_micro": 1000, "tokens": 500})     # earlier turns of the day
    async with running(make_app(s, redis=redis_fake, llm=llm)) as client:
        r = await ask(client)
        assert r.status_code == 200, r.text
        usage = r.json()["usage"]
        assert (usage["tokens_in"], usage["tokens_out"], usage["usd_real"]) == (1234, 56, usd_real)
    assert len(llm.calls) == 1
    assert await redis_fake.hgetall(key) == {"usd_micro": str(1000 + charged_micro), "tokens": str(500 + 1234 + 56)}
    assert BUDGET_TTL - 10 < await redis_fake.ttl(key) <= BUDGET_TTL
    assert await redis_fake.exists(budget_key(key_id(OTHER_KEY))) == 0       # nothing charged to another key


# ---------------------------------------------------------------- Redis down


class BrokenRedis:
    """A redis.asyncio stand-in whose every command fails as an unreachable server does: awaited calls, pipeline
    execute and registered scripts raise redis.exceptions.ConnectionError (building a pipeline or registering a
    script does no I/O, as in redis-py)."""

    def __init__(self):
        self.calls = 0

    def _fail(self):
        self.calls += 1
        raise RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")

    def __getattr__(self, name):
        async def command(*args, **kwargs):
            self._fail()
        return command

    def register_script(self, script):
        async def run(*args, **kwargs):
            self._fail()
        return run

    def pipeline(self, *args, **kwargs):
        return BrokenPipeline(self)


class BrokenPipeline:
    def __init__(self, owner):
        self.owner = owner

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            return self
        return queue

    async def execute(self, *args, **kwargs):
        self.owner._fail()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def test_redis_down_503(tmp_path, openai_fake, llm, frozen):
    broken = BrokenRedis()
    s = limit_settings(tmp_path)
    async with running(make_app(s, redis=broken, llm=llm)) as client:
        r = await ask(client)
    assert r.status_code == 503, r.text
    assert error_of(r) == "unavailable"
    assert int(r.headers["Retry-After"]) > 0
    assert broken.calls >= 1                            # Redis was tried (the rate limit) ...
    assert llm.calls == []                              # ... and the model was never called (fail closed)
