"""agent.watchlist idempotency: the key (session, turn, tool, ticker - no free text), already_done /
already_exists, UNIQUE(user_id, ticker), one transaction, concurrent writers, drop_after_write via FAULTS."""
import json
import sqlite3
import threading

import pytest

from agent.guard import Guard
from agent.loop import run_turn
from agent.session import Session
from agent.tools import build_registry
from agent.watchlist import WatchlistArgs, add_to_watchlist, connect, idempotency_key, rows
from conftest import FakeLLM, call, text_reply, tool_reply

FAST = {"max_attempts": 3, "backoff_base_s": 0.01, "backoff_max_s": 0.05}
LIMITS = {"max_steps": 6, "max_tokens": 100000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}


def args(ticker="NVDA", reason="revenue grew", sources=("S1",)):
    return WatchlistArgs(ticker=ticker, reason=reason, source_ids=list(sources))


@pytest.fixture
def db(tmp_path):
    return tmp_path / "watchlist.sqlite"


def session(turn=1, **kw):
    s = Session(**kw)
    for _ in range(turn):
        s.start_turn("Добавь NVDA")
    return s


# ---------------------------------------------------------------- the key

def test_key_ignores_free_text_but_not_turn_session_ticker():
    s = session()
    k = idempotency_key(s, "add_to_watchlist", {"ticker": "NVDA", "reason": "a", "source_ids": ["S1"]})
    assert k == idempotency_key(s, "add_to_watchlist", {"ticker": "NVDA", "reason": "b", "source_ids": ["S2"]})
    assert k != idempotency_key(s, "add_to_watchlist", {"ticker": "TSLA", "reason": "a"})
    assert k != idempotency_key(s, "other_tool", {"ticker": "NVDA"})
    s2 = Session(session_id=s.session_id, user_turn_id=s.user_turn_id + 1)
    assert k != idempotency_key(s2, "add_to_watchlist", {"ticker": "NVDA"})
    assert k != idempotency_key(Session(user_turn_id=1), "add_to_watchlist", {"ticker": "NVDA"})


def test_model_cannot_pass_a_key():
    with pytest.raises(Exception):
        WatchlistArgs(ticker="NVDA", reason="abc", source_ids=["S1"], idempotency_key="x")
    assert "idempotency_key" not in WatchlistArgs.model_json_schema()["properties"]


def test_ticker_normalized_and_whitelisted():
    assert args("nvda ").ticker == "NVDA"
    with pytest.raises(Exception):
        args("AAPL")                         # not in the corpus
    with pytest.raises(Exception):
        args(sources=())                     # source_ids must not be empty
    with pytest.raises(Exception):
        args(sources=("http://x",))
    assert args(sources=("[S1]", "P:t012", "S1")).source_ids == ["S1", "P:t012"]


# ---------------------------------------------------------------- statuses

def test_same_key_already_done_same_id(db):
    s = session()
    first = add_to_watchlist(args(), s, db)
    again = add_to_watchlist(args(reason="other words"), s, db)
    assert first["status"] == "added" and again["status"] == "already_done" and again["id"] == first["id"]
    assert len(rows(db)) == 1


def test_new_turn_already_exists_previous_id(db):
    s = session()
    first = add_to_watchlist(args(), s, db)
    s.start_turn("Добавь NVDA ещё раз")
    again = add_to_watchlist(args(reason="new reason"), s, db)
    assert again["status"] == "already_exists" and again["id"] == first["id"]
    assert again["reason"] == "revenue grew"                 # the stored row, unchanged
    s.start_turn("И ещё")
    assert add_to_watchlist(args(), s, db)["status"] == "already_exists"
    assert len(rows(db)) == 1


def test_other_session_same_user_already_exists(db):
    first = add_to_watchlist(args(), session(user_id="u1"), db)
    again = add_to_watchlist(args(), session(user_id="u1"), db)
    assert (again["status"], again["id"]) == ("already_exists", first["id"])


def test_other_user_gets_own_row(db):
    a = add_to_watchlist(args(), session(user_id="u1"), db)
    b = add_to_watchlist(args(), session(user_id="u2"), db)
    assert (a["status"], b["status"]) == ("added", "added") and a["id"] != b["id"]
    assert len(rows(db)) == 2 and len(rows(db, "u1")) == 1


def test_unique_constraint(db):
    add_to_watchlist(args(), session(user_id="u1"), db)
    con = connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO watchlist (user_id, ticker, reason, source_ids, session_id, user_turn_id, created_at)"
                    " VALUES ('u1', 'NVDA', 'r', '[]', 's', 1, 'now')")
    con.close()


def test_one_transaction_rolls_back_the_row(db):
    """If storing the idempotency result fails, the watchlist row must not stay without its key."""
    con = connect(db)
    con.execute("CREATE TRIGGER boom BEFORE INSERT ON idempotency BEGIN SELECT RAISE(ABORT, 'boom'); END")
    con.close()
    with pytest.raises(sqlite3.IntegrityError):
        add_to_watchlist(args(), session(), db)
    assert rows(db) == []


@pytest.mark.parametrize("same_session", [True, False])
def test_concurrent_writers_one_row(db, same_session):
    shared = session(user_id="u1")
    connect(db).close()
    results, errors = [], []

    def worker():
        try:
            results.append(add_to_watchlist(args(), shared if same_session else session(user_id="u1"), db))
        except Exception as e:              # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(rows(db)) == 1
    statuses = sorted(r["status"] for r in results)
    repeat = "already_done" if same_session else "already_exists"
    assert statuses == sorted(["added"] + [repeat] * 7)
    assert len({r["id"] for r in results}) == 1


# ---------------------------------------------------------------- drop_after_write through the loop

def run(db, monkeypatch, faults, script, confirm):
    monkeypatch.setenv("FAULTS", faults)
    s = Session(user_id="u1")
    s.label("NVDA_10K#0")
    registry = build_registry(s, watchlist_db=db)
    guard = Guard(s, registry, "confirm", confirm)
    return run_turn(s, FakeLLM(script), "Добавь NVDA в watchlist", registry, [{"type": "function"}], "system",
                    LIMITS, guard=guard, retry=FAST)


ADD = call("add_to_watchlist", json.dumps({"ticker": "NVDA", "reason": "revenue grew", "source_ids": ["S1"]}))


def test_drop_after_write_retry_sees_already_done(db, monkeypatch):
    asked = []
    t = run(db, monkeypatch, "drop_after_writex1:add_to_watchlist", [tool_reply(ADD), text_reply("Добавил.")],
            lambda n, a: asked.append(a) or True)
    rec = t["tool_calls"][0]
    assert len(asked) == 1                                       # the retry did not ask the person again
    assert len(rows(db)) == 1
    assert rec["status"] == "ok" and len(rec["attempts"]) == 2 and "ConnectionError" in rec["attempts"][0]["error"]
    out = json.loads(rec["result"])
    assert out["status"] == "already_done" and out["id"] == rows(db)[0]["id"]
    assert [a["outcome"] for a in t["side_effect_attempts"]] == ["confirmed"]


def test_drop_after_every_write_still_one_row(db, monkeypatch):
    t = run(db, monkeypatch, "drop_after_write:add_to_watchlist", [tool_reply(ADD), text_reply("Не знаю.")],
            lambda n, a: True)
    rec = t["tool_calls"][0]
    assert rec["error_kind"] == "unavailable" and len(rec["attempts"]) == 3
    assert "may or may not have been applied" in rec["result"]
    assert len(rows(db)) == 1
