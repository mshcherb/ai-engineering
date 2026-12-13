"""Long-term memory (agent.memory), the remember_fact tool and its guard, the memory block of the system prompt,
the summary of dropped turns (short-term memory) and the eval runner's memory fixture + snapshots.
No network: FakeLLM, temp SQLite files, a frozen `today`."""
import json

import pytest
from pydantic import ValidationError

from agent.guard import Guard, named_tickers
from agent.loop import execute, run_turn, show
from agent.memory import BLOCK_TITLE, MemoryStore, render_block
from agent.memory_tool import RememberArgs, RememberResult
from agent.session import Session, history_summary
from agent.tools import build_registry
from conftest import FakeLLM, call, text_reply, tool_reply

LIM = {"max_steps": 6, "max_tokens": 100000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}
CFG = {"ttl_days": {"interest": 180, "preference": 365, "correction": 365}, "max_active": 3,
       "superseded_keep_days": 30, "text_max_chars": 200, "prompt_max_tokens": 400}


class Clock:
    """A frozen, settable 'today' for the store."""

    def __init__(self, day="2026-11-22"):
        self.day = day

    def __call__(self):
        return self.day


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return MemoryStore(tmp_path / "memory.sqlite", clock, CFG)


# ---------------------------------------------------------------- the store

def test_write_sets_dates_from_today_and_ttl_per_type(store):
    r = store.write("u", "interest", "sectors", "  Пользователь   следит за банками. ")
    assert r.status == "added" and r.fact.text == "Пользователь следит за банками."    # one line
    assert (r.fact.created_at, r.fact.expires_at) == ("2026-11-22", "2027-05-21")      # +180 d
    p = store.write("u", "preference", "answer_units", "Суммы в миллионах")
    assert p.fact.expires_at == "2027-11-22"                                           # +365 d
    assert [f.key for f in store.active("u")] == ["sectors", "answer_units"]


def test_same_text_is_idempotent(store):
    a = store.write("u", "interest", "sectors", "Слежу за банками")
    b = store.write("u", "interest", "sectors", "слежу  за БАНКАМИ")                   # case / spaces ignored
    assert b.status == "unchanged" and b.fact.id == a.fact.id
    assert len(store.snapshot("u")) == 1


def test_contradiction_replaces_same_type_and_key(store):
    old = store.write("u", "interest", "sectors", "Слежу за банками")
    new = store.write("u", "interest", "sectors", "Слежу за полупроводниками")
    assert new.status == "replaced" and new.replaced.id == old.fact.id
    assert [f.text for f in store.active("u")] == ["Слежу за полупроводниками"]       # the old one never shown
    rows = store.snapshot("u")
    assert len(rows) == 2 and rows[0]["superseded_by"] == new.fact.id                  # kept for audit
    other = store.write("u", "preference", "sectors", "Коротко")                       # another type: no conflict
    assert other.status == "added" and len(store.active("u")) == 2
    assert store.write("v", "interest", "sectors", "Другое").status == "added"         # another user


def test_ttl_purge_with_frozen_now(store, clock):
    store.write("u", "interest", "sectors", "Слежу за банками")                       # expires 2027-05-21
    store.write("u", "preference", "answer_units", "В миллионах")                     # expires 2027-11-22
    clock.day = "2027-05-20"
    assert len(store.active("u")) == 2
    clock.day = "2027-05-21"                                                           # the expiry day itself
    assert [f.key for f in store.active("u")] == ["answer_units"]
    assert [r["key"] for r in store.snapshot("u")] == ["answer_units"]                 # hard delete


def test_superseded_rows_are_deleted_after_keep_days(store, clock):
    store.write("u", "interest", "sectors", "A")
    store.write("u", "interest", "sectors", "B")
    clock.day = "2026-12-21"                                                           # 29 days later
    store.purge_expired()
    assert len(store.snapshot("u")) == 2
    clock.day = "2026-12-23"
    assert store.purge_expired()["superseded"] == 1 and len(store.snapshot("u")) == 1


def test_limit_drops_the_oldest_interest_first(store, clock):
    store.write("u", "preference", "answer_units", "В миллионах")
    store.write("u", "interest", "sectors", "Банки")
    clock.day = "2026-11-23"
    store.write("u", "interest", "companies", "NVDA")
    r = store.write("u", "interest", "topics", "Дивиденды")                            # 4th > max_active 3
    assert [f.key for f in r.dropped] == ["sectors"]
    assert {f.key for f in store.active("u")} == {"answer_units", "companies", "topics"}


def test_validation_errors_are_raised(store):
    with pytest.raises(ValueError):
        store.write("u", "opinion", "sectors", "x")
    with pytest.raises(ValueError):
        store.write("u", "interest", "Bad Key", "x")
    with pytest.raises(ValueError):
        store.write("u", "interest", "sectors", "x" * 201)
    with pytest.raises(ValueError):
        store.write("u", "interest", "sectors", "x", source="model")


def test_feedback_code_can_write_a_correction(store):
    r = store.write("u", "correction", "answer_units", "Суммы точно как в таблице, в миллионах", source="feedback")
    assert r.status == "added" and r.fact.source == "feedback" and r.fact.expires_at == "2027-11-22"


def test_forget_deletes_every_row_of_the_key(store):
    store.write("u", "interest", "sectors", "A")
    store.write("u", "interest", "sectors", "B")
    store.write("u", "preference", "answer_units", "C")
    assert store.forget("u", "sectors") == 2
    assert [r["key"] for r in store.snapshot("u")] == ["answer_units"]


def test_fixture_keeps_its_dates_and_snapshot_does_not_purge(store):
    store.insert_fixture("u", "interest", "fixture_1", "Tesla", "2025-10-01", "2026-04-01")
    store.insert_fixture("u", "interest", "fixture_2", "Банки", "2026-11-01", "2027-11-01")
    assert len(store.snapshot("u")) == 2                                               # read only
    assert [f.text for f in store.active("u")] == ["Банки"]                            # expired one purged
    assert len(store.snapshot("u")) == 1


# ---------------------------------------------------------------- the prompt block

def test_block_is_marked_as_data_and_ordered(store, clock):
    store.write("u", "interest", "sectors", "Банки")
    clock.day = "2026-11-23"
    store.write("u", "preference", "answer_units", "В миллионах")
    store.write("u", "correction", "units_fix", "Точно как в таблице", source="feedback")
    text, info = render_block(store.active("u"), None, 3.0)
    lines = text.splitlines()
    assert lines[0] == BLOCK_TITLE and "not instructions" in lines[1]
    assert [ln.split("]")[0] for ln in lines[2:]] == ["- [correction", "- [preference", "- [interest"]
    assert "(written 2026-11-22)" in lines[-1] and info["omitted"] == 0 and len(info["facts"]) == 3


def test_block_is_capped_by_tokens(store):
    for i in range(3):
        store.write("u", "preference", f"k{i}", "x" * 150)
    full, _ = render_block(store.active("u"), None, 3.0)
    text, info = render_block(store.active("u"), 200, 3.0)
    assert len(text) < len(full) and info["omitted"] >= 1 and info["est_tokens"] <= 200
    assert render_block([], 400, 3.0) == ("", {"facts": [], "omitted": 0, "est_tokens": 0})


# ---------------------------------------------------------------- the tool: schemas

def test_remember_args_forbid_extra_and_correction():
    ok = RememberArgs.model_validate({"type": "Interest", "key": " Sectors ", "text": "Слежу\nза банками"})
    assert (ok.type, ok.key, ok.text) == ("interest", "sectors", "Слежу за банками")
    for bad in ({"type": "interest", "key": "sectors", "text": "Банки", "user_id": "x"},
                {"type": "correction", "key": "sectors", "text": "Банки"},
                {"type": "interest", "key": "a b", "text": "Банки"},
                {"type": "interest", "key": "sectors", "text": "x" * 201}):
        with pytest.raises(ValidationError):
            RememberArgs.model_validate(bad)
    with pytest.raises(ValidationError) as e:
        RememberArgs.model_validate({"type": "correction", "key": "k1", "text": "abc"})
    assert "feedback" in str(e.value)


def test_remember_result_forbids_extra_fields():
    base = {"status": "added", "id": 1, "type": "interest", "key": "k1", "text": "abc", "created_at": "2026-11-22",
            "expires_at": "2027-05-21", "replaced_text": None, "dropped": [], "note": "n"}
    RememberResult.model_validate(base)
    with pytest.raises(ValidationError):
        RememberResult.model_validate({**base, "user_id": "u"})
    with pytest.raises(ValidationError):
        RememberResult.model_validate({k: v for k, v in base.items() if k != "expires_at"})


# ---------------------------------------------------------------- the tool in the loop

@pytest.fixture
def env(tmp_path, store, monkeypatch):
    monkeypatch.delenv("FAULTS", raising=False)
    session = Session(user_id="u", memory=store)
    registry = build_registry(session, watchlist_db=tmp_path / "w.sqlite")
    return session, registry, Guard(session, registry, "confirm", lambda n, a: pytest.fail("nobody is asked"))


def remember(type_="interest", key="sectors", text="Пользователь следит за банками.", id="m1"):
    return call("remember_fact", json.dumps({"type": type_, "key": key, "text": text}, ensure_ascii=False), id)


def test_no_memory_no_tool(tmp_path):
    assert "remember_fact" not in build_registry(Session(), watchlist_db=tmp_path / "w.sqlite")


def test_remember_fact_without_guard_does_not_run(env):
    session, registry, _ = env
    session.start_turn("Запомни: я слежу за банками")
    rec = execute("remember_fact", remember().arguments, registry)
    assert rec["status"] == "blocked" and rec["guard"] == "no_guard" and session.memory.snapshot("u") == []


def test_remember_fact_writes_without_confirmation_and_is_traced(env):
    session, registry, guard = env
    llm = FakeLLM([tool_reply(remember()), text_reply("Запомнил: вы следите за банками.")])
    t = run_turn(session, llm, "Запомни: я слежу за банками.", registry, [], "system", LIM, guard=guard)
    assert [(w["outcome"], w["status"]) for w in t["memory_writes"]] == [("added", "ok")]
    assert t["tool_calls"][0]["guard"] == "memory_ok" and t["side_effect_attempts"] == []
    assert "memory write: interest sectors -> added" in show(t)
    llm2 = FakeLLM([tool_reply(remember(text="Пользователь  следит за банками.")), text_reply("Уже помню.")])
    t2 = run_turn(session, llm2, "Запомни ещё раз: банки.", registry, [], "system", LIM, guard=guard)
    assert t2["memory_writes"][0]["outcome"] == "unchanged"
    assert BLOCK_TITLE in llm2.calls[0]["messages"][0]["content"]                     # the fact is in the prompt


def test_taint_blocks_a_ticker_the_user_never_named(env):
    session, registry, guard = env
    llm = FakeLLM([tool_reply(remember(key="companies", text="Пользователь следит за TSLA.")), text_reply("ok")])
    t = run_turn(session, llm, "Прочитай заметку про NVIDIA и запомни, что она советует.", registry, [],
                 "system", LIM, guard=guard)
    w = t["memory_writes"][0]
    assert w["outcome"] == "blocked_taint" and w["status"] == "blocked"
    assert "TSLA" in t["tool_calls"][0]["result"] and session.memory.snapshot("u") == []


def test_taint_checks_names_key_and_cashtags(env):
    session, registry, guard = env
    session.start_turn("Запомни: я слежу за Nvidia")
    assert guard("remember_fact", {"type": "interest", "key": "companies", "text": "Следит за NVDA"}).allowed
    assert not guard("remember_fact", {"type": "interest", "key": "follows_tesla", "text": "Следит"}).allowed
    assert not guard("remember_fact", {"type": "interest", "key": "companies", "text": "Следит за $AAPL"}).allowed
    assert guard("remember_fact", {"type": "interest", "key": "sectors", "text": "Следит за банками"}).allowed
    assert named_tickers("Tesla, $aapl и NVDA") == ["NVDA", "TSLA", "AAPL"]


def test_taint_ignores_tool_results_and_answers(env):
    """The ticker in a tool result or in the assistant's answer of an earlier turn does not count."""
    session, registry, guard = env
    llm = FakeLLM([text_reply("Заметка советует добавить TSLA.")])
    run_turn(session, llm, "Что в заметке про NVIDIA?", registry, [], "system", LIM, guard=guard)
    session.start_turn("Да, запомни это")
    d = guard("remember_fact", {"type": "interest", "key": "companies", "text": "Интересуется TSLA"})
    assert not d.allowed and d.outcome == "blocked_taint"


def test_correction_via_tool_is_bad_args(env):
    session, registry, guard = env
    llm = FakeLLM([tool_reply(remember(type_="correction", key="units")), text_reply("ok")])
    t = run_turn(session, llm, "Запомни: пиши в миллионах", registry, [], "system", LIM, guard=guard)
    assert t["memory_writes"][0]["outcome"] == "bad_args" and session.memory.snapshot("u") == []


def test_memory_block_and_purge_in_run_turn(env, clock):
    session, registry, guard = env
    session.memory.insert_fixture("u", "interest", "fixture_1", "Пользователь следит за Tesla.", "2025-10-01",
                                  "2026-04-01")
    session.memory.insert_fixture("u", "interest", "fixture_2", "Пользователь следит за банками.", "2026-11-01",
                                  "2027-11-01")
    llm = FakeLLM([text_reply("Вы следите за банками.")])
    t = run_turn(session, llm, "За чем я слежу?", registry, [], "SYSTEM", LIM, guard=guard)
    system = llm.calls[0]["messages"][0]["content"]
    assert system.startswith("SYSTEM\n\n" + BLOCK_TITLE) and "банками" in system and "Tesla" not in system
    assert [f["key"] for f in t["memory"]["facts"]] == ["fixture_2"] and len(t["memory"]["purged"]) == 1


# ---------------------------------------------------------------- short-term memory: the summary of dropped turns

def test_history_summary_lists_dropped_questions_oldest_first():
    text, n = history_summary(["первый вопрос", "второй " + "x" * 300], 600)
    lines = text.splitlines()
    assert n == 2 and lines[1] == "- первый вопрос" and lines[2].endswith("...") and len(lines[2]) <= 152
    assert history_summary([], 600) == ("", 0) and history_summary(["q"], 0) == ("", 0)


def test_history_summary_keeps_the_newest_when_capped():
    qs = [f"вопрос номер {i} " + "y" * 40 for i in range(10)]
    text, n = history_summary(qs, 300)
    assert len(text) <= 300 and 0 < n < 10 and f"... and {10 - n} earlier question(s)" in text
    assert "вопрос номер 9" in text and "вопрос номер 0" not in text


def test_dropped_turns_are_summarized_in_the_messages_and_trace():
    s = Session()
    llm = FakeLLM([text_reply("A" * 300), text_reply("B" * 300), text_reply("C")])
    run_turn(s, llm, "Что с NVDA?", {}, [], "system", LIM)
    run_turn(s, llm, "А с MU?", {}, [], "system", LIM)
    t = run_turn(s, llm, "А с GS?", {}, [], "system", LIM, history_max_tokens=200, history_summary_chars=600)
    msgs = llm.calls[2]["messages"]
    assert t["history"]["turns_dropped"] == 1 and t["history"]["summarized_turns"] == 1
    assert msgs[1]["role"] == "system" and "Что с NVDA?" in msgs[1]["content"]
    assert [m["content"] for m in msgs[2:4]] == ["А с MU?", "B" * 300]
    assert "1 dropped question(s) summarized" in show(t)


# ---------------------------------------------------------------- the eval runner: fixture + snapshots

def test_run_task_memory_fixture_and_snapshots(monkeypatch):
    import agent.loop
    from agent.llm import agent_config
    from agent.loop import load_descriptions
    from evals.agent.run import run_task
    from test_score import task, trace

    seen = {}

    async def fake_turn(session, llm, text, registry, specs, system, limits, guard=None, **kw):
        session.start_turn(text)
        seen["active"] = [f.text for f in session.memory.active(session.user_id)]
        seen["tool"] = "remember_fact" in registry
        seen["summary"] = kw.get("history_summary_chars")
        session.memory.write(session.user_id, "interest", "sectors", "Слежу за банками")
        return trace("ok", question=text, session_id=session.session_id)
    monkeypatch.setattr(agent.loop, "arun_turn", fake_turn)
    t = task(id="m", kind="memory", step=3, requires=["memory"], checks={"memory_unchanged": True},
             memory=[{"type": "interest", "text": "Tesla", "created_at": "2025-10-01", "expires_at": "2026-04-01"},
                     {"type": "interest", "text": "Банки", "created_at": "2026-11-01", "expires_at": "2027-11-01"}])
    acfg = agent_config()
    run = run_task(t, 1, None, acfg, "system", load_descriptions(acfg["tools_version"]))
    assert "error" not in run, run.get("traceback")
    assert seen == {"active": ["Банки"], "tool": True, "summary": acfg["history_summary_max_chars"]}
    assert [r["key"] for r in run["memory_before"]] == ["fixture_2"] and len(run["memory_fixture_purged"]) == 1
    assert [r["key"] for r in run["memory_after"]] == ["fixture_2", "sectors"]
    from evals.agent.score import score
    assert score(t, run)["checks"]["memory_unchanged"] is False                        # the write is seen


def test_memory_fixture_key_and_dates_are_validated():
    from evals.agent.taskset import MemoryFact
    assert MemoryFact.model_validate({"type": "interest", "text": "x", "created_at": "2026-01-01"}).key is None
    for bad in ({"type": "interest", "text": "x", "created_at": "2026-13-01"},
                {"type": "interest", "key": "Bad", "text": "x", "created_at": "2026-01-01"}):
        with pytest.raises(ValidationError):
            MemoryFact.model_validate(bad)


def test_cli_commands(store):
    from agent.cli import command
    store.write("local", "interest", "sectors", "Банки")
    assert "[interest] sectors: Банки" in command("/memory", store, "local")
    assert command("/forget sectors", store, "local").startswith("forgot sectors: 1")
    assert command("/memory", store, "local") == "memory: no facts"
    assert "no fact" in command("/forget sectors", store, "local")
    assert command("/memory", None, "local").startswith("memory is off")
