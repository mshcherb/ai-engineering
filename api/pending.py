"""Pending side-effect actions in Redis (HW4 B4, plan §2.3 / §2.4, D5): the first phase of the API's two-phase
confirmation.

    ae:pending:{action_id}   JSON PendingRecord {action_id, key_id, session_id, turn, tool, args (PII masks),
                             created_at}, SET EX ttl_s (600 s)

A turn whose guard answered "pending" (agent.guard.PENDING) gets one record per distinct call (api.service); the
response names it (AskResponse.pending_action). POST /v1/actions/{id}/confirm takes it ONCE: take() reads the
value, compares the owner, then GETDELs it. GETDEL is the single point of use: of two concurrent confirms only one
gets the value, a used, expired or unknown id is None (404). The GET before it means another key's request (404)
never consumes the owner's action. put_back() returns a taken action for its remaining lifetime (SET NX), when the
confirm could not even start (the session was busy) or the tool failed transiently: the user may retry.

Args are masked (guardrails.pii.mask_obj) before they are stored; the id is uuid4 hex and checked before it
becomes part of a key.
"""
import hmac
import json
import re
import time
import uuid
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field

from guardrails.pii import mask_obj

PREFIX = "ae:pending:"
TTL_S = 600
ACTION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class PendingRecord(BaseModel):
    """What ae:pending:{id} holds."""
    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(pattern=ACTION_ID_RE.pattern)
    key_id: str
    session_id: str
    turn: int = Field(ge=1)                 # the user_turn_id of the turn that asked: the idempotency key's turn
    tool: str
    args: dict
    created_at: str                         # ISO 8601, UTC
    created_ts: float                       # time.time() at creation: the remaining lifetime for put_back()


def valid_action_id(action_id: str) -> bool:
    return isinstance(action_id, str) and bool(ACTION_ID_RE.fullmatch(action_id))


class PendingStore:
    def __init__(self, redis, ttl_s: int = TTL_S):
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self.redis, self.ttl_s = redis, int(ttl_s)

    @staticmethod
    def key(action_id: str) -> str:
        if not valid_action_id(action_id):
            raise ValueError("invalid action id")
        return f"{PREFIX}{action_id}"

    async def create(self, key_id: str, session_id: str, turn: int, tool: str, args: dict) -> dict:
        """Store a new pending action (args masked) -> its record as a dict (action_id included)."""
        now = time.time()
        rec = PendingRecord(action_id=uuid.uuid4().hex, key_id=key_id, session_id=session_id, turn=int(turn),
                            tool=tool, args=mask_obj(dict(args)),
                            created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                            created_ts=now)
        await self.redis.set(self.key(rec.action_id), rec.model_dump_json(), ex=self.ttl_s)
        return rec.model_dump()

    async def take(self, action_id: str, key_id: str) -> dict | None:
        """The action of this key, removed (GETDEL) -> its record; None = unknown, malformed, expired, already used
        or another key's (the caller cannot tell them apart: 404 for all)."""
        if not valid_action_id(action_id):
            return None
        key = self.key(action_id)
        raw = await self.redis.get(key)
        if raw is None or not self._owned(raw, key_id):
            return None                     # another key's action is left alone
        raw = await self.redis.getdel(key)  # the one point of use: a concurrent confirm gets None here
        if raw is None or not self._owned(raw, key_id):
            return None
        return PendingRecord.model_validate_json(raw).model_dump()

    async def put_back(self, record: dict) -> bool:
        """Return a taken action for the rest of its lifetime (SET NX EX). -> False when it has expired meanwhile."""
        rec = PendingRecord.model_validate(record)
        left = int(rec.created_ts + self.ttl_s - time.time())
        if left <= 0:
            return False
        return bool(await self.redis.set(self.key(rec.action_id), rec.model_dump_json(), ex=left, nx=True))

    def expires_in_s(self, record: dict) -> int:
        return max(0, int(round(record["created_ts"] + self.ttl_s - time.time())))

    @staticmethod
    def _owned(raw: str, key_id: str) -> bool:
        try:
            owner = str(json.loads(raw).get("key_id", ""))
        except (ValueError, AttributeError):
            return False
        return hmac.compare_digest(owner.encode(), str(key_id).encode())
