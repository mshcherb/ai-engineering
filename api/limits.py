"""Per-key rate limit and daily budget in Redis (HW4 A8, plan §2.3, §2.7).

    ae:rl:{key_id}:{epoch_min}      int, TTL 120 s: INCR + EXPIRE 120 in ONE transactional pipeline (MULTI/EXEC),
                                    so a key never lives without expiry; count > api.rate_limit.per_minute ->
                                    429 rate_limited, Retry-After = seconds to the next minute
    ae:budget:{key_id}:{YYYYMMDD}   hash {usd_micro, tokens}, TTL 172800 s; the day is today in api.timezone.
                                    Before the turn HMGET: refused (429 budget_exhausted, Retry-After = seconds to
                                    the next midnight in api.timezone) when usd_micro + reserve > daily_usd in
                                    micro-$ (reserve = agent.limits.max_usd, the most one turn may spend) or
                                    tokens >= api.budget.daily_tokens. After the turn MULTI HINCRBY usd_micro,
                                    HINCRBY tokens, EXPIRE EXEC: the provider's usd_real when known, else the
                                    config-price usd.
Redis errors propagate (the app answers 503 + Retry-After); the checks run before the model is called.
"""
import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from api.deps import ApiError

RATE_TTL_S = 120
BUDGET_TTL_S = 172800
MICRO = 1_000_000


def now() -> float:
    """Epoch seconds: the one clock of this module (tests replace it through the module global)."""
    return time.time()


def rate_key(key_id: str, epoch_min: int) -> str:
    return f"ae:rl:{key_id}:{epoch_min}"


def budget_key(key_id: str, day: str) -> str:
    return f"ae:budget:{key_id}:{day}"


def turn_spend(trace: dict) -> tuple[int, int]:
    """(usd_micro, tokens) one turn consumed: usd_real (provider usage.cost) when known, else the config-price usd."""
    real = trace.get("usd_real")
    usd = real if real is not None else (trace.get("usd") or 0.0)
    tokens = int(trace.get("tokens_in") or 0) + int(trace.get("tokens_out") or 0)
    return round(MICRO * float(usd)), tokens


class Limiter:
    """Rate limit and daily budget of one API key over a redis.asyncio client (one per request, cheap)."""

    def __init__(self, redis, settings):
        self.redis = redis
        self.per_minute = settings.rate_limit.per_minute
        self.daily_micro = round(settings.budget.daily_usd * MICRO)
        self.daily_tokens = settings.budget.daily_tokens
        self.reserve_micro = round(float(settings.cfg["agent"]["limits"]["max_usd"]) * MICRO)
        self.tz = ZoneInfo(settings.timezone)

    def _day(self, t: float) -> tuple[str, int]:
        """(YYYYMMDD in the API's time zone, whole seconds to its next midnight) at epoch t."""
        local = datetime.fromtimestamp(t, self.tz)
        midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=self.tz)
        return local.strftime("%Y%m%d"), max(1, math.ceil(midnight.timestamp() - t))

    async def check_rate(self, key_id: str) -> None:
        t = now()
        key = rate_key(key_id, int(t) // 60)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, RATE_TTL_S)
            count, _ = await pipe.execute()
        if int(count) > self.per_minute:
            raise ApiError(429, "rate_limited", f"at most {self.per_minute} requests per minute; retry later",
                           {"Retry-After": str(60 - int(t) % 60)})

    async def check_budget(self, key_id: str) -> None:
        day, to_midnight = self._day(now())
        usd_micro, tokens = await self.redis.hmget(budget_key(key_id, day), "usd_micro", "tokens")
        usd_micro, tokens = int(usd_micro or 0), int(tokens or 0)
        if usd_micro + self.reserve_micro > self.daily_micro or tokens >= self.daily_tokens:
            raise ApiError(429, "budget_exhausted", "the daily budget of this API key is spent; retry after midnight",
                           {"Retry-After": str(to_midnight)})

    async def check(self, key_id: str) -> None:
        """Rate first, then budget (plan §1.2); raises ApiError 429 or a RedisError."""
        await self.check_rate(key_id)
        await self.check_budget(key_id)

    async def charge(self, key_id: str, trace: dict) -> None:
        """Add what the turn consumed to today's budget (also a failed turn that used tokens); nothing spent ->
        nothing written."""
        usd_micro, tokens = turn_spend(trace)
        if usd_micro <= 0 and tokens <= 0:
            return
        key = budget_key(key_id, self._day(now())[0])
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(key, "usd_micro", usd_micro)
            pipe.hincrby(key, "tokens", tokens)
            pipe.expire(key, BUDGET_TTL_S)
            await pipe.execute()
