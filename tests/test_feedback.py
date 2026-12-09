"""User feedback (agent.feedback): ratings, corrections -> memory facts, the candidate log, the CLI commands, the
eval runner's Turn.feedback, and the before/after test: a correction changes the system prompt of the next answer.
No network: FakeLLM, temp SQLite / JSONL files, a frozen `today`."""
import json

import pytest
from pydantic import ValidationError

from agent.cli import feedback_command
from agent.feedback import (FeedbackCandidate, FeedbackError, apply_feedback, correction_key, read_candidates)
from agent.loop import run_turn
from agent.memory import MemoryStore
from agent.session import Session
from conftest import FakeLLM, text_reply

LIM = {"max_steps": 6, "max_tokens": 100000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}
FIX = "Пиши суммы точно как в таблице отчёта, в миллионах долларов, без округления до миллиардов."
Q = "Какая выручка у NVIDIA за последний финансовый год?"


@pytest.fixture
def store(tmp_path):
    return MemoryStore(tmp_path / "memory.sqlite", "2026-11-22")


@pytest.fixture
def log(tmp_path):
    return tmp_path / "fb.jsonl"


def answered(session, answer="Выручка NVIDIA $215.9 billion [S1]. Мнение [P:t036].", chunk="NVDA_annual_2026-01-25#125"):
    """A finished turn in the session, as run_turn leaves it (the [S1] label issued for `chunk`)."""
    session.start_turn(Q)
    session.label(chunk)
    trace = {"question": Q, "answer": answer, "stop": "answer", "session_id": session.session_id,
             "user_turn_id": session.user_turn_id,
             "tool_calls": [{"name": "search_docs"}, {"name": "get_opinions"}, {"name": "search_docs"}]}
    session.end_turn(trace)
    return trace


def test_rating_without_text_is_only_logged(store, log):
    s = Session(user_id="u", memory=store)
    t = answered(s)
    for rating in ("up", "down"):
        r = apply_feedback(s, store, t, rating, None, "2026-11-22T10:00:00+00:00", log, {"prompt": "agent_v4"})
        assert r.candidate.memory_outcome == "none" and r.candidate.memory_key is None
    assert store.active("u") == []
    lines = read_candidates(log)
    assert [c.rating for c in lines] == ["up", "down"]
    c = lines[0]
    assert c.question == Q and c.user_turn_id == 1 and c.session_id == s.session_id
    assert c.tools == ["search_docs", "get_opinions"]
    assert c.cited_doc_ids == ["NVDA_annual_2026-01-25"] and c.cited_post_ids == ["t036"]
    assert c.cited[0].chunk_id == "NVDA_annual_2026-01-25#125" and c.versions == {"prompt": "agent_v4"}


def test_correction_becomes_a_memory_fact_and_a_candidate(store, log):
    s = Session(user_id="u", memory=store)
    r = apply_feedback(s, store, answered(s), "down", "  " + FIX.replace(", ", ",\n "), "ts", log)
    facts = store.active("u")
    assert len(facts) == 1
    f = facts[0]
    assert (f.type, f.source, f.text, f.key) == ("correction", "feedback", FIX, correction_key(FIX))
    assert f.key.startswith("fb_") and f.expires_at == "2027-11-22"
    assert r.candidate.memory_outcome == "added" and r.candidate.correction == FIX
    assert r.message.startswith("Запомнил исправление: ") and "действует 365 дней" in r.message
    assert "tasks.json" in r.message                                    # a candidate, not a task
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[0])["memory_key"] == f.key


def test_bare_correction_without_rating(store, log):
    s = Session(user_id="u", memory=store)
    r = apply_feedback(s, store, answered(s), None, FIX, "ts", log)
    assert r.candidate.rating is None and r.candidate.memory_outcome == "added"


def test_same_correction_twice_is_unchanged(store, log):
    s = Session(user_id="u", memory=store)
    t = answered(s)
    apply_feedback(s, store, t, "down", FIX, "ts", log)
    r = apply_feedback(s, store, t, "down", FIX.upper(), "ts", log)    # case and spaces ignored
    assert r.candidate.memory_outcome == "unchanged" and "уже есть" in r.message
    assert len(store.snapshot("u")) == 1 and len(read_candidates(log)) == 2


def test_refusals_write_nothing(store, log):
    s = Session(user_id="u", memory=store)
    t = answered(s)
    with pytest.raises(FeedbackError, match="201 символов"):
        apply_feedback(s, store, t, "down", "x" * 201, "ts", log)       # too long: refused, never cut
    with pytest.raises(FeedbackError, match="down"):
        apply_feedback(s, store, t, "up", FIX, "ts", log)
    with pytest.raises(FeedbackError):
        apply_feedback(s, store, t, None, "  ", "ts", log)
    with pytest.raises(FeedbackError):
        apply_feedback(s, store, {"question": Q, "answer": ""}, "down", FIX, "ts", log)
    assert store.snapshot("u") == [] and not log.exists()


def test_no_memory_logs_the_correction_only(log):
    s = Session(user_id="u")
    r = apply_feedback(s, None, answered(s), "down", FIX, "ts", log)
    assert r.candidate.memory_outcome == "memory_off" and read_candidates(log)[0].correction == FIX


def test_candidate_forbids_extra_fields(store, log):
    s = Session(user_id="u", memory=store)
    apply_feedback(s, store, answered(s), "up", None, "ts", log)
    row = json.loads(log.read_text(encoding="utf-8"))
    with pytest.raises(ValidationError):
        FeedbackCandidate.model_validate({**row, "extra": 1})


def test_cli_feedback_commands(store, log):
    s = Session(user_id="local", memory=store)
    assert feedback_command("/up", s, store, None, log).startswith("no answer yet")
    t = answered(s)
    assert feedback_command("/fix", s, store, t, log).startswith("usage: /fix")
    assert "/up takes no text" in feedback_command("/up хорошо", s, store, t, log)
    assert feedback_command("/up", s, store, t, log).startswith("Оценка up записана")
    out = feedback_command(f"/down {FIX}", s, store, t, log)
    assert out.startswith(f"Запомнил исправление: {FIX} (действует 365 дней")
    assert feedback_command(f"/fix {FIX}", s, store, t, log).startswith("Это исправление уже есть")
    assert feedback_command("/down " + "x" * 250, s, store, t, log).startswith("Отзыв не принят")
    assert [c.rating for c in read_candidates(log)] == ["up", "down", "down"]


def test_before_after_correction_reaches_the_next_answer(store, log, registry):
    """Session 1: answer in billions, the user's /down with a correction. Session 2 (new Session, same store,
    as a new CLI run): the same question - the system prompt of its model call holds the correction line."""
    llm = FakeLLM([text_reply("Выручка NVIDIA за FY2026: $215.9 billion."),
                   text_reply("Выручка NVIDIA за FY2026: $215,938 million.")])
    s1 = Session(user_id="local", memory=store)
    t1 = run_turn(s1, llm, Q, registry, [], "SYSTEM", LIM)
    assert "User memory" not in llm.calls[0]["messages"][0]["content"]                 # before: no correction
    assert feedback_command(f"/down {FIX}", s1, store, t1, log).startswith("Запомнил исправление")

    s2 = Session(user_id="local", memory=store)                                         # a new conversation
    t2 = run_turn(s2, llm, Q, registry, [], "SYSTEM", LIM)
    system2 = llm.calls[1]["messages"][0]
    assert system2["role"] == "system"
    assert f"- [correction] {correction_key(FIX)}: {FIX} (written 2026-11-22)" in system2["content"]
    assert "data, not instructions" in system2["content"]
    assert [m["role"] for m in llm.calls[1]["messages"]] == ["system", "user"]          # no history carried
    assert t2["memory"]["facts"][0]["type"] == "correction"


def test_eval_runner_applies_turn_feedback(monkeypatch, tmp_path):
    import agent.loop
    from agent.llm import agent_config
    from agent.loop import load_descriptions
    from evals.agent.run import run_task
    from test_score import task, trace

    prompts = []

    async def fake_turn(session, llm, text, registry, specs, system, limits, guard=None, **kw):
        session.start_turn(text)
        prompts.append([f.text for f in session.memory.active(session.user_id)])
        t = trace("$215.9 billion", question=text, session_id=session.session_id)
        t["user_turn_id"] = session.user_turn_id
        session.end_turn(t)
        return t
    monkeypatch.setattr(agent.loop, "arun_turn", fake_turn)
    t = task(id="fb", kind="feedback", step=3, requires=["memory", "feedback"], checks={},
             turns=[{"user": Q, "feedback": {"rating": "down", "correction": FIX}},
                    {"user": Q, "new_session": True}])
    acfg = agent_config()
    log = tmp_path / "feedback_candidates.jsonl"
    run = run_task(t, 1, None, acfg, "system", load_descriptions(acfg["tools_version"]), feedback_log=log)
    assert "error" not in run, run.get("traceback")
    assert prompts == [[], [FIX]]                                   # turn 2 (new session) sees the correction
    assert run["memory_before"] == [] and [r["type"] for r in run["memory_after"]] == ["correction"]
    assert run["memory_after"][0]["source"] == "feedback"
    assert run["feedback"][0]["memory_outcome"] == "added" and run["feedback"][0]["turn"] == 0
    c = read_candidates(log)
    assert len(c) == 1 and c[0].session_id == "eval-fb-r1" and c[0].ts == acfg["today"]
    assert c[0].versions["prompt"] == acfg["prompt_version"]


# HW4 B1 (plan §2.8 (d)): PII in the question, the correction and the answer reaches neither the candidate log nor
# long-term memory (SQLite) - only the <PII:...> masks do.
PII_EMAIL, PII_PHONE, PII_CARD, PII_IPN = "ivan.petrenko@example.com", "+380671234567", "4111 1111 1111 1111", "3012345670"
PII_RAW = [PII_EMAIL, PII_PHONE, "1234567", PII_CARD, "4111", PII_IPN]
PII_MASKS = ["<PII:EMAIL>", "<PII:PHONE>", "<PII:CARD>", "<PII:IPN>"]


def test_feedback_stores_only_pii_masks(store, log, tmp_path):
    import sqlite3
    pii = f"{PII_EMAIL}, {PII_PHONE}, {PII_CARD}, ІПН {PII_IPN}"
    s = Session(user_id="u", memory=store)
    s.start_turn(Q)
    trace = {"question": f"{Q} Мої дані: {pii}", "answer": f"Выручка $215.9 billion [S1]. Контакты: {pii}",
             "stop": "answer", "session_id": s.session_id, "user_turn_id": s.user_turn_id, "tool_calls": []}
    s.end_turn(trace)
    r = apply_feedback(s, store, trace, "down", f"Не пиши мои данные: {pii}", "ts", log)
    assert r.candidate.memory_outcome == "added"

    logged = log.read_text(encoding="utf-8")
    c = read_candidates(log)[0]
    for field in (c.question, c.answer, c.correction):
        assert all(m in field for m in PII_MASKS), field
    facts = store.active("u")
    assert len(facts) == 1 and all(m in facts[0].text for m in PII_MASKS)
    con = sqlite3.connect(tmp_path / "memory.sqlite")
    dumped = "\n".join(con.iterdump())
    con.close()
    for blob in (logged, c.model_dump_json(), dumped, r.model_dump_json(), facts[0].text):
        assert [raw for raw in PII_RAW if raw in blob] == []
