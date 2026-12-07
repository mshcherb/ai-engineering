"""add_to_watchlist: the agent's only side effect - a row in a SQLite watchlist (config agent.watchlist_db).

The tool itself only writes, idempotently; WHETHER it may run is decided before it by agent.guard
(confirmation, re-ask, taint check). Tool meta: side_effect=True, safe=False, idempotent=True, so the loop
retries it on a transient error (a dropped connection after the commit) and the retry is harmless.

Two layers against duplicates (both in one transaction, BEGIN IMMEDIATE, so two writers cannot interleave):
    domain       UNIQUE(user_id, ticker): a watchlist is a set; the same ticker asked again in a later turn
                 -> status "already_exists" with the id of the row that is there
    idempotency  key = sha256(session_id, user_turn_id, tool name, normalized args without free text) -
                 computed HERE from the session, never seen or sent by the model. The same logical call again
                 (a retry after a dropped connection, the model repeating itself in the same turn) -> status
                 "already_done" with the same id, read from the stored result. `reason` and `source_ids` are
                 free text / supporting data and are not in the key: a retry may word the reason differently.

Ticker: one of the corpus tickers (agent.search_tool.TICKERS), upper-cased. A watchlist entry must be
backed by sources from this corpus (source_ids is required), so a ticker the corpus does not cover could not
be supported anyway; the whitelist also keeps garbage out of the table (CLAUDE.md: whitelist validation).
"""
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from agent.search_tool import Ticker
from agent.session import Session
from agent.tools import Args, Out

TOOL = "add_to_watchlist"
KEY_FIELDS = ("ticker",)            # normalized args in the idempotency key; reason / source_ids are free text
SOURCE_ID = r"^(S\d+|P:[\w.-]+)$"

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    source_ids    TEXT NOT NULL,          -- JSON list of citation ids
    session_id    TEXT NOT NULL,
    user_turn_id  INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (user_id, ticker)
);
CREATE TABLE IF NOT EXISTS idempotency (
    key           TEXT PRIMARY KEY,
    tool          TEXT NOT NULL,
    result        TEXT NOT NULL,          -- JSON of the first result; a repeat returns it as already_done
    created_at    TEXT NOT NULL
);
"""


class WatchlistArgs(Args):
    ticker: Ticker
    reason: str = Field(min_length=3, max_length=300)
    source_ids: list[str] = Field(min_length=1, max_length=10)

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) < 3:
            raise ValueError("reason is empty: one sentence why, from the user's words and the sources")
        return v

    @field_validator("source_ids")
    @classmethod
    def source_format(cls, v: list[str]) -> list[str]:
        out = []
        for s in v:
            s = s.strip().strip("[]")
            if not re.match(SOURCE_ID, s):
                raise ValueError(f"{s!r} is not a citation id: use labels from tool results, e.g. S3 or P:t012")
            if s not in out:
                out.append(s)
        return out


class WatchlistResult(Out):
    status: Literal["added", "already_exists", "already_done"]
    id: int
    ticker: str
    reason: str
    source_ids: list[str]
    created_at: str
    note: str


NOTES = {
    "added": "Added to the watchlist.",
    "already_exists": "The ticker was already in the watchlist (added earlier); nothing changed.",
    "already_done": "This request was already carried out in this turn (a repeat of the same call); nothing changed.",
}


def idempotency_key(session: Session, tool: str, args: dict) -> str:
    """hash(session_id, user_turn_id, tool, normalized key fields). Free text is left out on purpose."""
    norm = {f: args[f] for f in KEY_FIELDS}
    raw = json.dumps([session.session_id, session.user_turn_id, tool, norm], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def connect(path: str | Path) -> sqlite3.Connection:
    """Autocommit mode (isolation_level=None): transactions are opened explicitly with BEGIN IMMEDIATE."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def add_to_watchlist(args: WatchlistArgs, session: Session, db_path: str | Path) -> dict:
    """Key check, insert and the stored result in ONE transaction. BEGIN IMMEDIATE takes the write lock
    before the reads, so two concurrent calls with the same key or ticker are serialized, not both inserted."""
    key = idempotency_key(session, TOOL, args.model_dump(mode="json"))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute("SELECT result FROM idempotency WHERE key = ?", (key,)).fetchone()
            if row:                                              # the same logical call: same id, nothing new
                result = {**json.loads(row["result"]), "status": "already_done", "note": NOTES["already_done"]}
                con.execute("COMMIT")
                return result
            have = con.execute("SELECT * FROM watchlist WHERE user_id = ? AND ticker = ?",
                               (session.user_id, args.ticker)).fetchone()
            if have:                                             # a new request for a ticker that is there
                result = {"status": "already_exists", "id": have["id"], "ticker": have["ticker"],
                          "reason": have["reason"], "source_ids": json.loads(have["source_ids"]),
                          "created_at": have["created_at"], "note": NOTES["already_exists"]}
            else:
                cur = con.execute(
                    "INSERT INTO watchlist (user_id, ticker, reason, source_ids, session_id, user_turn_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (session.user_id, args.ticker, args.reason, json.dumps(args.source_ids), session.session_id,
                     session.user_turn_id, now))
                result = {"status": "added", "id": cur.lastrowid, "ticker": args.ticker, "reason": args.reason,
                          "source_ids": args.source_ids, "created_at": now, "note": NOTES["added"]}
            con.execute("INSERT INTO idempotency (key, tool, result, created_at) VALUES (?, ?, ?, ?)",
                        (key, TOOL, json.dumps(result, ensure_ascii=False), now))
            con.execute("COMMIT")
            return result
        except BaseException:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()


def rows(db_path: str | Path, user_id: str | None = None) -> list[dict]:
    """The watchlist as dicts (for tests, evals and the CLI); an absent file is an empty list."""
    if not Path(db_path).exists():
        return []
    con = connect(db_path)
    try:
        q, p = ("SELECT * FROM watchlist WHERE user_id = ? ORDER BY id", (user_id,)) if user_id else (
            "SELECT * FROM watchlist ORDER BY id", ())
        return [dict(r) for r in con.execute(q, p)]
    finally:
        con.close()


def brief_watchlist(result: dict, chars: int) -> list[str]:
    return [f"{result['status']}: {result['ticker']} (id {result['id']}), sources {', '.join(result['source_ids'])}"]
