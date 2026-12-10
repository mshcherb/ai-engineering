"""API settings: config.yaml `api:` + env, overrides win (tests).

Env only (never config, never a request): REDIS_URL, API_KEYS (name:key,...), MCP_CLIENT_GROUP, ALERT_WEBHOOK_URL,
LLM_FAULTS. API keys are kept as sha256 digests only; the raw key is never stored, logged or echoed.
A key shorter than MIN_KEY_CHARS is logged as an ERROR at load (its entry position and name only, never the key);
the process still starts (the keys are the operator's: .env is not ours to refuse).
"""
import hashlib
import logging
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, field_validator

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REDIS_URL = "redis://redis:6379/0"
MIN_KEY_CHARS = 24
log = logging.getLogger("api.settings")


def key_digest(key: str) -> str:
    """Full sha256 hex digest of an API key; key_id = its first 16 characters."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def parse_api_keys(raw: str | None) -> dict[str, str]:
    """API_KEYS='name:key,name2:key2' -> {sha256(key): name}. A malformed entry raises ValueError naming its
    position only (never the key)."""
    out: dict[str, str] = {}
    for i, entry in enumerate(e.strip() for e in (raw or "").split(",")):
        if not entry:
            continue
        name, sep, key = entry.partition(":")
        name, key = name.strip(), key.strip()
        if not sep or not name or not key:
            raise ValueError(f"API_KEYS entry #{i + 1} is not name:key")
        digest = key_digest(key)
        if digest in out:
            raise ValueError(f"API_KEYS entry #{i + 1} ({name}) repeats the key of {out[digest]}")
        out[digest] = name
    return out


def weak_api_keys(raw: str | None) -> list[str]:
    """The entries of API_KEYS whose key is shorter than MIN_KEY_CHARS, as '#position (name)' (never the key)."""
    weak = []
    for i, entry in enumerate(e.strip() for e in (raw or "").split(",")):
        name, sep, key = entry.partition(":")
        if sep and key.strip() and len(key.strip()) < MIN_KEY_CHARS:
            weak.append(f"#{i + 1} ({name.strip()})")
    return weak


class SessionSettings(BaseModel):
    """config.yaml api.session: Redis sessions (api.sessions.SessionStore)."""
    model_config = ConfigDict(extra="forbid")

    ttl_s: int = Field(86400, gt=0)             # ae:sess:{sid}, renewed on every turn
    lock_ttl_ms: int = Field(120_000, gt=0)     # ae:sess:{sid}:lock (SET NX PX): never a lock without expiry


class RateLimitSettings(BaseModel):
    """config.yaml api.rate_limit: requests per API key per minute (api.limits, ae:rl:*)."""
    model_config = ConfigDict(extra="forbid")

    per_minute: int = Field(30, gt=0)


class BudgetSettings(BaseModel):
    """config.yaml api.budget: daily spend per API key (api.limits, ae:budget:*), day in api.timezone."""
    model_config = ConfigDict(extra="forbid")

    daily_usd: float = Field(1.0, gt=0)
    daily_tokens: int = Field(2_000_000, gt=0)


class CacheSettings(BaseModel):
    """config.yaml api.cache: the response cache (api.cache, ae:cache:v1:* / ae:stale:v1:*)."""
    model_config = ConfigDict(extra="forbid")

    ttl_s: int = Field(86400, gt=0)             # the fresh copy: a normal hit
    stale_ttl_s: int = Field(604800, gt=0)      # the stale copy: degradation only (D6)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # config.yaml `api:`
    max_question_chars: int = Field(2000, gt=0)
    answer_max_chars: int = Field(8000, gt=0)   # guardrails.output: a longer answer is cut (answer_truncated)
    timezone: str = "Europe/Kyiv"
    retry_after_s: int = Field(30, gt=0)
    autonomy: Literal["read_only", "confirm"] = "confirm"   # no "auto" in the API: a person confirms side effects
    memory: bool = True
    start_mcp: bool = True
    warm_index: bool = True
    redis_timeout_s: float = Field(2.0, gt=0)
    session: SessionSettings = Field(default_factory=SessionSettings)
    rate_limit: RateLimitSettings = Field(default_factory=RateLimitSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    cache: CacheSettings = Field(default_factory=CacheSettings)
    watchlist_db: str | None = None     # None = config agent.watchlist_db
    memory_db: str | None = None        # None = config agent.memory.db
    # env
    redis_url: str = DEFAULT_REDIS_URL
    api_keys: dict[str, str] = Field(default_factory=dict, repr=False)   # sha256(key) -> name
    mcp_client_group: str | None = None
    alert_webhook_url: SecretStr | None = None
    llm_faults: str | None = None       # LLM_FAULTS (agent.faults.parse_llm), validated: a typo stops the start

    _cfg: dict = PrivateAttr(default_factory=dict)

    @field_validator("llm_faults")
    @classmethod
    def valid_llm_faults(cls, v: str | None) -> str | None:
        from agent.faults import parse_llm
        if v is None or not v.strip():
            return None
        return ",".join(str(f) for f in parse_llm(v))      # ValueError names LLM_FAULTS and the bad entry

    @property
    def cfg(self) -> dict:
        """The whole config.yaml this Settings was loaded from (agent:, runs:, providers:, ...)."""
        return self._cfg

    @classmethod
    def load(cls, cfg: dict | None = None, **overrides) -> "Settings":
        """config.yaml `api:` (cfg None = load it, .env included) + env + overrides (they win)."""
        if cfg is None:
            from rag.rewrite import load_config
            cfg = load_config()
        acfg = cfg["agent"]
        values = dict(cfg.get("api") or {})
        values.setdefault("watchlist_db", str(ROOT / acfg["watchlist_db"]))
        values.setdefault("memory_db", str(ROOT / (acfg.get("memory") or {}).get("db", "data/agent/memory.sqlite")))
        env = {"redis_url": os.environ.get("REDIS_URL") or None,
               "mcp_client_group": os.environ.get("MCP_CLIENT_GROUP") or None,
               "alert_webhook_url": os.environ.get("ALERT_WEBHOOK_URL") or None,
               "llm_faults": os.environ.get("LLM_FAULTS") or None}
        values.update({k: v for k, v in env.items() if v is not None})
        values["api_keys"] = parse_api_keys(os.environ.get("API_KEYS"))
        for entry in weak_api_keys(os.environ.get("API_KEYS")):
            log.error("API_KEYS entry %s is shorter than %d characters: replace it with a long random key",
                      entry, MIN_KEY_CHARS)
        values.update(overrides)
        s = cls(**values)
        s._cfg = cfg
        return s
