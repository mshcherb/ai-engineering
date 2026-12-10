"""Sessions in Redis (D16): one conversation of one API key across requests.

    ae:sess:{sid}        the session as JSON (SessionRecord), owner = key_id; SET EX api.session.ttl_s on every
                         save, so each turn gives the session its full TTL again
    ae:sess:{sid}:lock   SET NX PX api.session.lock_ttl_ms with a random token: one turn at a time per session
                         (busy -> 409 session_busy); released by a Lua script that deletes the key only when it
                         still holds this request's token (an expired and re-taken lock is never released by the
                         old holder)

Fencing: a turn saves its LOADED (locked) session with save(session, token=lock token): a Lua script SETs the
session only while the lock still holds that token (SAVE_LUA). A turn that outlived its lock (lock_ttl_ms passed
and another request took the session) is refused (save -> False) instead of overwriting the newer turn. A NEW
session (nobody else knows its id yet) is saved without a token.

JSON only (never pickle): a record is validated with Pydantic (extra="forbid") on load, so a malformed value raises
instead of turning into an empty session. The session id is checked against SESSION_ID_RE before it becomes part of
a key (the ids agent.session.Session generates: uuid4 hex). load() answers None both for an unknown id and for
another key's session, so the caller cannot tell them apart (404 not_found either way).

Masking (3b B1): `mask` is applied to the record before it is written (plan §2.4: the session is stored after
mask_obj); the default is guardrails.pii.mask_obj (ids are hex and never masked).
"""
import hmac
import re
import secrets
from typing import Callable

from pydantic import BaseModel, ConfigDict

from agent.session import Session
from guardrails.pii import mask_obj

PREFIX = "ae:sess:"
SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")       # uuid.uuid4().hex, as agent.session.Session makes them
RECORD_VERSION = 1

# KEYS[1] = the lock key, ARGV[1] = the token of the holder: DEL only when the value is that token
UNLOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


# KEYS[1] = the lock key, KEYS[2] = the session key, ARGV = token, JSON, ttl_s: SET only while we hold the lock
SAVE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""


def valid_session_id(sid: str) -> bool:
    return isinstance(sid, str) and bool(SESSION_ID_RE.fullmatch(sid))


class SessionRecord(BaseModel):
    """What Redis holds of a Session (plan §2.4). memory and today are not stored: load() reconnects them."""
    model_config = ConfigDict(extra="forbid")

    v: int = RECORD_VERSION
    session_id: str
    key_id: str                         # the owner (= Session.user_id)
    user_turn_id: int
    user_messages: list[str]
    history: list[dict]
    past_sources: list[str]
    labels: dict[str, str]
    post_ids: list[str]

    @classmethod
    def of(cls, s: Session) -> "SessionRecord":
        return cls(session_id=s.session_id, key_id=s.user_id, user_turn_id=s.user_turn_id,
                   user_messages=list(s.user_messages), history=[dict(m) for m in s.history],
                   past_sources=list(s.past_sources), labels=dict(s.labels), post_ids=sorted(s.post_ids))

    def session(self, memory=None, today=None) -> Session:
        return Session(session_id=self.session_id, user_id=self.key_id, user_turn_id=self.user_turn_id,
                       user_messages=list(self.user_messages), history=[dict(m) for m in self.history],
                       past_sources=list(self.past_sources), labels=dict(self.labels), post_ids=set(self.post_ids),
                       memory=memory, today=today)


class SessionStore:
    def __init__(self, redis, ttl_s: int, lock_ttl_ms: int = 120_000, mask: Callable[[dict], dict] | None = None):
        if ttl_s <= 0 or lock_ttl_ms <= 0:
            raise ValueError("ttl_s and lock_ttl_ms must be positive")
        self.redis, self.ttl_s, self.lock_ttl_ms = redis, int(ttl_s), int(lock_ttl_ms)
        self.mask = mask or mask_obj                 # PII masks before anything is stored
        self._unlock = redis.register_script(UNLOCK_LUA)
        self._save_fenced = redis.register_script(SAVE_LUA)

    @staticmethod
    def _check(sid: str) -> str:
        if not valid_session_id(sid):
            raise ValueError("invalid session id")
        return sid

    @staticmethod
    def session_key(sid: str) -> str:
        return f"{PREFIX}{SessionStore._check(sid)}"

    @staticmethod
    def lock_key(sid: str) -> str:
        return f"{PREFIX}{SessionStore._check(sid)}:lock"

    async def save(self, session: Session, token: str | None = None) -> bool:
        """SET the session JSON with the full TTL (the owner is session.user_id). token: the lock token of the
        turn that loaded the session -> written only while the lock still holds it (atomic, Lua); None = a new
        session, written as is. -> True = written, False = refused (the lock is gone or another holder's)."""
        record = self.mask(SessionRecord.of(session).model_dump())
        data = SessionRecord.model_validate(record).model_dump_json()
        sid = session.session_id
        if token is None:
            await self.redis.set(self.session_key(sid), data, ex=self.ttl_s)
            return True
        return bool(await self._save_fenced(keys=[self.lock_key(sid), self.session_key(sid)],
                                            args=[token, data, self.ttl_s]))

    async def load(self, sid: str, key_id: str, memory=None, today=None) -> Session | None:
        """The session of this key, with memory and today reconnected; None = unknown id or another key's."""
        if not valid_session_id(sid):
            return None
        raw = await self.redis.get(self.session_key(sid))
        if raw is None:
            return None
        record = SessionRecord.model_validate_json(raw)
        if not hmac.compare_digest(record.key_id.encode(), str(key_id).encode()) or record.session_id != sid:
            return None
        return record.session(memory=memory, today=today)

    async def lock(self, sid: str) -> str | None:
        """SET NX PX: the token of this holder, None = the session is busy."""
        token = secrets.token_hex(16)
        ok = await self.redis.set(self.lock_key(sid), token, nx=True, px=self.lock_ttl_ms)
        return token if ok else None

    async def unlock(self, sid: str, token: str) -> bool:
        """Release the lock only if it still holds `token` (Lua, atomic). -> whether it was released."""
        return bool(await self._unlock(keys=[self.lock_key(sid)], args=[token]))
