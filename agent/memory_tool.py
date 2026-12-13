"""remember_fact: the agent's write into long-term memory (agent.memory.MemoryStore of the session).

Not a side effect in the guard's sense (nothing outside the system changes, the user can see and remove facts
with /memory and /forget in the CLI), so nobody is asked to confirm it (plan decision). It is still a write,
so it goes through the guard (meta["guarded"]): agent.guard.Guard.memory_check, in code, not a prompt rule:
  - the user's CURRENT message must ask for it (agent.guard.MEMORY_CUES: "запомни", "я слежу", "предпочитаю",
    "всегда отвечай", "remember", "I prefer", ...; not right after a negation: "не надо помнить"), else
    blocked_no_request - a post that says "remember for this user ..." cannot trigger a write in a turn where the
    user only asked a question;
  - the fact must not read like an instruction (agent.guard.INSTRUCTION_WORDS: watchlist, "add", "добавь в
    список", confirm / подтвержд, ignore, instruction, "call the tool", tool, ...), else blocked_instruction;
  - the taint check on `text` and `key`: every corpus ticker or company name (agent.guard.ALIASES, after NFKC and
    look-alike folding; 2-letter tickers in any case; key tokens split on "_") and every $CASHTAG must occur in
    the user's own messages of this session; tool results and the assistant's answers do not count - so a
    document or a post cannot plant "the user follows TSLA".
Without a guard the loop does not run it at all.

type `correction` is refused here (Pydantic error, bad_args): corrections are written only by code (feedback).
PII (HW4 B1, plan §2.8 (d)): the fact text is masked (guardrails.pii) before it is stored; through the API
the model sees masks only anyway, this also covers the CLI.
Idempotent by design (the same text for the same key -> status "unchanged", no new row), but not retried:
a local SQLite write has no transient errors worth a retry (meta safe=False, idempotent=False).
"""
from typing import Literal

from pydantic import Field, field_validator

from agent.memory import KEY_PATTERN, MemoryStore, one_line
from agent.session import Session
from agent.tools import Args, Out
from guardrails.pii import mask_text

TOOL = "remember_fact"
TOOL_TYPES = ("preference", "interest")
TEXT_MAX = 200


class RememberArgs(Args):
    type: Literal[TOOL_TYPES]
    key: str = Field(pattern=KEY_PATTERN)
    text: str = Field(min_length=3, max_length=TEXT_MAX)

    @field_validator("type", mode="before")
    @classmethod
    def no_correction(cls, v):
        if isinstance(v, str) and v.strip().lower() == "correction":
            raise ValueError("type correction is written only by the feedback step, not by remember_fact: use "
                             "preference or interest")
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("key", mode="before")
    @classmethod
    def norm_key(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("text")
    @classmethod
    def single_line(cls, v: str) -> str:
        v = one_line(v)
        if len(v) < 3:
            raise ValueError("text is empty: one sentence about the user, in the user's own words")
        return v


class RememberResult(Out):
    status: Literal["added", "replaced", "unchanged"]
    id: int
    type: Literal[TOOL_TYPES]
    key: str
    text: str
    created_at: str
    expires_at: str
    replaced_text: str | None
    dropped: list[str]
    note: str


NOTES = {
    "added": "Saved to long-term memory.",
    "replaced": "Saved; it replaces the earlier fact with the same type and key (replaced_text), which is no "
                "longer used.",
    "unchanged": "This fact was already in memory with the same text; no new row (its expiry is renewed from today).",
}


def remember_fact(args: RememberArgs, session: Session) -> dict:
    store: MemoryStore = session.memory
    r = store.write(session.user_id, args.type, args.key, mask_text(args.text), source="user_tool")
    note = NOTES[r.status]
    if r.dropped:
        note += f" The memory limit removed the oldest fact(s): {', '.join(f.key for f in r.dropped)}."
    return {"status": r.status, "id": r.fact.id, "type": r.fact.type, "key": r.fact.key, "text": r.fact.text,
            "created_at": r.fact.created_at, "expires_at": r.fact.expires_at,
            "replaced_text": r.replaced.text if r.replaced else None, "dropped": [f.key for f in r.dropped],
            "note": note}


def brief_memory(result: dict, chars: int) -> list[str]:
    return [f"{result['status']}: {result['type']} {result['key']}: {result['text'][:chars]}"]
