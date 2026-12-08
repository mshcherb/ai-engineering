"""The response cache of POST /v1/ask (HW4 A9, plan §2.2, §2.3).

    ae:cache:v1:{sha256(canonical_json(parts))}   JSON {response, session_snapshot}, SET EX api.cache.ttl_s
    ae:stale:v1:{same hash}                       the same value, SET EX api.cache.stale_ttl_s; read only for
                                                  degradation (D6, 3b), never as a normal hit

The key is not only the text (E6): cache_parts() adds the run / model / sampling, the prompt, tool descriptions
and partial-answer prompt (versions + file digests), the limits, the agent's date, the MCP access group, the
autonomy, the corpus digest, the guardrails version and CACHE_SCHEMA. The digests are computed once per process
(api.runtime.AgentRuntime.cache_digests); only `q` and `today` change per request.

Values are JSON (never pickle). What is not cached and why: api.service (cacheable / bypass_reason).
A malformed value (not JSON, not {response, session_snapshot} of two objects) is a miss: logged, the key
deleted, never a 500.
"""
import hashlib
import json
import logging
import re
import unicodedata

from guardrails import pii

CACHE_SCHEMA = 1
FRESH_PREFIX = f"ae:cache:v{CACHE_SCHEMA}:"
STALE_PREFIX = f"ae:stale:v{CACHE_SCHEMA}:"
PART_FIELDS = ("q", "run", "model", "temperature", "top_p", "prompt", "tools", "final_call", "limits", "today",
               "mcp_group", "autonomy", "corpus", "guardrails", "schema")
_SPACES = re.compile(r"\s+")
log = logging.getLogger("api.cache")


def canonical_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_question(q: str) -> str:
    """NFKC -> whitespace runs to one space -> strip -> casefold."""
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", q)).strip().casefold()


def contains_pii(text: str) -> bool:
    """True -> the cache is neither read nor written: raw PII or its <PII:...> masks in the text (guardrails.pii;
    the question arrives masked from AgentService.admit, the masks still mark it)."""
    return pii.contains_pii(text)


def cache_parts(runtime, question: str) -> dict:
    """Every part of the key (exactly PART_FIELDS): the normalized question, today (read per call) and the
    runtime's per-process digests."""
    parts = {**runtime.cache_digests, "q": normalize_question(question), "today": runtime.today(),
             "schema": CACHE_SCHEMA}
    missing = set(PART_FIELDS) ^ set(parts)
    if missing:
        raise ValueError(f"cache parts do not match PART_FIELDS: {sorted(missing)}")
    return parts


def _hash(parts: dict) -> str:
    return sha256_text(canonical_json(parts))


def cache_key(parts: dict) -> str:
    return FRESH_PREFIX + _hash(parts)


def stale_key(parts: dict) -> str:
    return STALE_PREFIX + _hash(parts)


class ResponseCache:
    """Fresh and stale copies of a cacheable answer over a redis.asyncio client (decode_responses=True)."""

    def __init__(self, redis, ttl_s: int, stale_ttl_s: int):
        if ttl_s <= 0 or stale_ttl_s <= 0:
            raise ValueError("ttl_s and stale_ttl_s must be positive")
        self.redis, self.ttl_s, self.stale_ttl_s = redis, int(ttl_s), int(stale_ttl_s)

    async def _get(self, key: str) -> dict | None:
        raw = await self.redis.get(key)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = None
        if not (isinstance(value, dict) and set(value) == {"response", "session_snapshot"}
                and all(isinstance(v, dict) for v in value.values())):
            await self.drop_key(key, "not {response, session_snapshot}")
            return None
        return value

    async def drop_key(self, key: str, why: str) -> None:
        """A malformed value: logged (the key's hash prefix, never the value) and deleted -> the next turn rewrites it."""
        log.error("malformed response cache value at %s...: %s; deleted (a miss)", key[:len(FRESH_PREFIX) + 12], why)
        await self.redis.delete(key)

    async def drop(self, parts: dict, why: str) -> None:
        """Delete the fresh copy of `parts` whose value turned out unusable (e.g. a snapshot that does not validate)."""
        await self.drop_key(cache_key(parts), why)

    async def get(self, parts: dict) -> dict | None:
        """The fresh value {response, session_snapshot}, None = miss."""
        return await self._get(cache_key(parts))

    async def get_stale(self, parts: dict) -> dict | None:
        """The stale copy (degradation only)."""
        return await self._get(stale_key(parts))

    async def set(self, parts: dict, value: dict) -> None:
        """SET the fresh copy EX ttl_s and the stale one EX stale_ttl_s, in one transactional pipeline."""
        data = canonical_json(value)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(cache_key(parts), data, ex=self.ttl_s)
            pipe.set(stale_key(parts), data, ex=self.stale_ttl_s)
            await pipe.execute()
