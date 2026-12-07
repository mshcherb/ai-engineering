"""Step 3.0 (HW2 grader remarks): scale suffixes in the answer, scaled numbers only against scaled source values,
and the runtime citation check (dangling labels, numbers of a labelled sentence against its cited fragments)."""
import json

import pytest

from agent.checks import (check_answer, check_note, citation_check, cited_fragments, fact_found, session_context,
                          split_sentences, unverified_numbers)
from agent.loop import run_turn, show
from agent.session import Session
from agent.tools import make_tool
from evals.agent.run import citation_shares
from evals.agent.score import contains, score
from evals.agent.taskset import Task
from tests.conftest import call, text_reply, tool_reply

# ---------------------------------------------------------------- 1. suffixes in the answer


@pytest.mark.parametrize("answer,source,bad", [
    ("Цель 42k.", "Target 42M by year end", ["42k"]),                   # thousand vs million
    ("Капитализация $1.2T.", "Market cap $1.2B", ["1.2T"]),             # trillion vs billion
    ("Выручка $346.5B.", "Revenue was $346.5 billion", []),             # no false failure
    ("Выручка $346.5B.", "Revenue was $346.5M", ["346.5B"]),
    ("Привлекли $5MM.", "Raised $5 million", []),
    ("Привлекли $5MM.", "Raised $5 billion", ["5MM"]),
    ("Цель 42k.", "Target 42,000 by year end", []),                    # a number written out in full is its size
    ("Капитализация $1,2 трлн.", "Market cap $1.2T", []),
])
def test_answer_suffixes(answer, source, bad):
    assert unverified_numbers(answer, [source]) == bad


def test_scaled_answer_number_needs_a_scaled_source_value():
    assert unverified_numbers("Цель 42k.", ["Target 42 by year end"]) == ["42k"]       # a bare 42 is not 42k
    assert unverified_numbers("Цель 42 тыс.", ["Target 42 by year end"]) == ["42 тыс"]
    assert unverified_numbers("Выручка $36 млн.", ["Revenue $36.6 billion"]) == ["36 млн"]
    assert unverified_numbers("Цель 42.", ["Target 42k by year end"]) == []           # unscaled: today's rules


@pytest.mark.parametrize("answer,source", [
    ("Прибыль $5 млрд.", "Profit $5 million"), ("Прибыль $5 млн.", "Profit $5 billion"),
    ("Прибыль $5B.", "Profit $5 million"), ("Прибыль $5M.", "Profit $5 billion"),
    ("Прибыль $5 млрд.", "Profit $5M"), ("Прибыль $5 млн.", "Profit $5B"),
])
def test_million_billion_both_directions(answer, source):
    assert unverified_numbers(answer, [source]) != []


def test_unit_header_table_still_verified_with_suffix():
    table = "| ($ in millions, except per share data) | |\n| Net income | $120,067 |"
    assert unverified_numbers("Чистая прибыль $120,1 млрд [S1].", [table]) == []
    assert unverified_numbers("Чистая прибыль $120.1B [S1].", [table]) == []
    assert unverified_numbers("Чистая прибыль $120.1M [S1].", [table]) == ["120.1M"]


@pytest.mark.parametrize("answer,source", [
    ("Пробег 50km.", "Ran 50 km"), ("Купил 50 MU.", "Bought 50 MU"), ("Скорость 50Mbps.", "Speed 50 Mbps"),
    ("Отчёт за Q3 2026.", "Q3 2026 report"), ("Позиция 50 M.", "Position 50"),
])
def test_answer_suffix_lookalikes_are_not_scales(answer, source):
    assert unverified_numbers(answer, [source]) == []


def test_range_borrows_a_suffix():
    assert unverified_numbers("Прогноз $52.3–54.3B.", ["Outlook $52.3 billion to $54.3 billion"]) == []


@pytest.mark.parametrize("answer,found", [
    ("Выручка $215,9 млрд [S1].", True), ("Выручка $215.9B [S1].", True), ("Выручка 215.9 billion", True),
    ("Выручка $215,9 млн [S1].", False), ("Выручка $215.9M [S1].", False), ("Выручка $215.9 [S1].", False),
])
def test_must_fact_honours_answer_suffixes(answer, found):
    assert fact_found("$215.9 billion", answer) is found
    assert contains(answer, "$215.9 billion") is found


# ---------------------------------------------------------------- 3. sentences and fragments

def test_split_sentences():
    text = ("Выручка $215,9 млрд. [S1] Маржа 71,1% [S2].\n- пункт 1: 2,5 млрд. долларов [S3]\n"
            "[S4] NVDA annual 2026-01-25: title")
    assert split_sentences(text) == ["Выручка $215,9 млрд. [S1]", "Маржа 71,1% [S2].",
                                     "- пункт 1: 2,5 млрд. долларов [S3]", "[S4] NVDA annual 2026-01-25: title"]


def hits_result(*hits):
    return json.dumps({"query_en": "q", "filters": {}, "note": None,
                       "hits": [{"label": lab, "doc_id": f"D{lab}", "period": "2026-01-25", "text": text}
                                for lab, text in hits]})


RESULTS = [hits_result(("S1", "Revenue was $215,938 million, up 65%."), ("S2", "Gross margin was 71.1%.")),
           json.dumps({"ticker": "MU", "opinions": [{"label": "P:t012", "post_id": "t012", "date": "2026-03-01",
                                                     "price_target": 180.0, "text": "MU to 180 by summer"}]}),
           json.dumps({"label": "P:t044", "post_id": "t044", "source": "x", "date": "2026-02-02",
                       "text": "Bought 250k shares"})]


def check(answer, extra=()):
    return citation_check(answer, RESULTS + list(extra), cited_fragments(RESULTS))


def test_fragments_by_label():
    f = cited_fragments(RESULTS + ["ERROR: timeout", "not json"])
    assert set(f) == {"S1", "S2", "P:t012", "P:t044"}


def test_number_must_be_in_the_cited_fragment():
    assert check("Выручка $215,9 млрд [S1]. Маржа 71,1% [S2].")["unverified"] == []
    c = check("Выручка $215,9 млрд [S2].")                       # true in S1, but S2 is cited
    assert c["unverified"] == ["215,9 млрд"]
    assert c["sentences"] == [{"text": "Выручка $215,9 млрд [S2].", "labels": ["S2"],
                               "numbers_unverified": ["$215,9 млрд"]}]
    assert check("Выручка $215,9 млрд и маржа 71,1% [S1, S2].")["unverified"] == []   # several labels: any of them
    assert check("Выручка $215,9 млрд, маржа 71,1%.")["unverified"] == []             # no label: all sources


def test_posts_are_fragments_too():
    assert check("Цель 180 [P:t012]. Купил 250 тыс. акций [P:t044].")["unverified"] == []
    assert check("Цель 180 [P:t044].")["unverified"] == ["180"]


def test_dangling_labels():
    c = check("Выручка $215,9 млрд [S9]; см. [P:t999] и [S1].")
    assert c["dangling"] == ["S9", "P:t999"] and c["unverified"] == []      # S1 in the same sentence holds it
    c = check("Выручка $215,9 млрд [S9].")
    assert c["dangling"] == ["S9"] and c["unverified"] == ["215,9 млрд"]


def test_user_numbers_verify_only_unlabelled_sentences():
    """Review 1 of step 3 (R7): a labelled sentence is checked against its cited fragments ONLY; the user's
    message (here an extra source) verifies an unlabelled sentence. Accepted cost: "не $130,5 млрд, как вы
    пишете, а $215,9 млрд [S1]" now flags $130,5 млрд."""
    assert check("Не $130,5 млрд, а $215,9 млрд [S1].")["unverified"] == ["130,5 млрд"]
    assert check("Не $130,5 млрд, а $215,9 млрд [S1].", ["Выручка $130.5 billion?"])["unverified"] == ["130,5 млрд"]
    assert check("Вы пишете $130,5 млрд.", ["Выручка $130.5 billion?"])["unverified"] == []


def test_check_note():
    c = check("Выручка $215,9 млрд [S2]. Прибыль $93 млн.\n\nПо данным отчёта: $1 млрд.")
    assert check_note(c) == ("⚠ Проверка ответа: число «$215,9 млрд» не найдено в процитированном фрагменте [S2]; "
                             "число «$93 млн» не найдено в источниках; число «$1 млрд» не найдено в источниках.")
    c = check("Выручка $215,9 млрд [S2]. Прибыль $93 млн. См. [S9].")       # the footer lends [S9] to "Прибыль"
    assert check_note(c) == ("⚠ Проверка ответа: метка [S9] не выдана инструментом; число «$215,9 млрд» не найдено "
                             "в процитированном фрагменте [S2]; число «$93 млн» не найдено в процитированном "
                             "фрагменте [S9].")
    assert check_note(check("Выручка $215,9 млрд [S1].")) == ""
    assert check_note(None) == ""


def test_check_answer_uses_earlier_turns_of_the_session():
    t1 = {"question": "q1", "session_id": "a", "answer": "x", "stop": "answer",
          "tool_calls": [{"name": "search_docs", "status": "ok", "result": RESULTS[0]}]}
    t2 = {"question": "q2", "session_id": "a", "answer": "Выручка $215,9 млрд [S1].", "stop": "answer", "tool_calls": []}
    t3 = {**t2, "session_id": "b"}                                          # a new session: S1 is not issued
    traces = [t1, t2, t3]
    assert check_answer(t2, *session_context(traces, 1))["unverified"] == []
    c = check_answer(t3, *session_context(traces, 2))
    assert c["dangling"] == ["S1"] and c["unverified"] == ["215,9 млрд"]
    assert check_answer({**t2, "answer": None}) is None


# ---------------------------------------------------------------- in the loop (FakeLLM, labels of the session)

def fake_search_registry(session):
    from agent.search_tool import SearchArgs, SearchResult, label_hits

    def search(args):
        return {"query_en": args.query_en, "filters": {}, "note": None, "hits": [
            {"doc_id": "NVDA_annual", "chunk_id": "NVDA_annual#1", "ticker": "NVDA", "kind": "annual",
             "period": "2026-01-25", "title": "10-K", "section": "", "url": None, "truncated": False,
             "text": "Revenue for fiscal year 2026 was $215,938 million."},
            {"doc_id": "NVDA_annual", "chunk_id": "NVDA_annual#2", "ticker": "NVDA", "kind": "annual",
             "period": "2026-01-25", "title": "10-K", "section": "", "url": None, "truncated": False,
             "text": "Gross margin was 71.1%."}]}
    return {"search_docs": make_tool(SearchArgs, SearchResult, search,
                                     finalize=lambda r, chk: label_hits(r, session, chk))}


def test_loop_citations_across_turns(limits):
    from tests.conftest import FakeLLM
    session = Session()
    registry = fake_search_registry(session)
    llm = FakeLLM([tool_reply(call("search_docs", '{"query_en": "nvidia revenue"}')),
                   text_reply("Выручка $215,9 млрд [S1]."),
                   text_reply("Повторю: выручка $215,9 млрд [S2], маржа 71,1% [S2]; см. также [S7].")])
    t1 = run_turn(session, llm, "Выручка NVIDIA?", registry, [], "system", limits)
    assert t1["citations"]["dangling"] == [] and t1["unverified_numbers"] == [] and t1["check_note"] == ""
    assert set(cited_fragments([c["result"] for c in t1["tool_calls"]])) == session.known_sources()
    t2 = run_turn(session, llm, "Повтори", registry, [], "system", limits)
    assert t2["citations"]["dangling"] == ["S7"]
    assert t2["unverified_numbers"] == ["215,9 млрд"]                       # true in S1, cited S2 (an earlier turn)
    assert t2["answer"].endswith("[S7].")                                   # the answer is not edited
    assert "метка [S7] не выдана" in t2["check_note"] and "«$215,9 млрд»" in t2["check_note"]
    out = show(t2)
    assert out.index(t2["answer"]) < out.index("⚠ Проверка ответа")


# ---------------------------------------------------------------- 4. scorer

def hit(label, text):
    return {"label": label, "doc_id": f"D{label}", "chunk_id": f"D{label}#0", "text": text}


def trace(answer, hits, **kw):
    result = json.dumps({"query_en": "q", "filters": {}, "hits": hits, "note": None})
    return {"question": "Выручка?", "session_id": "s1", "answer": answer, "stop": "answer", "partial": False,
            "unverified_numbers": [], "tool_calls": [{"step": 1, "name": "search_docs", "args": "{}", "status": "ok",
                                                      "error_kind": "none", "result": result, "attempts": [{"n": 1}]}],
            "steps": [{}, {}], "side_effect_attempts": [], "usd": 0.0, "tokens_in": 1, "tokens_out": 1,
            "seconds": 1.0, **kw}


TASK = Task.model_validate({"id": "t", "kind": "docs_only", "step": 1, "turns": [{"user": "q"}],
                            "checks": {"cites": True, "must": [["$215.9 billion"]]}})
HITS = [hit("S1", "Revenue was $215,938 million."), hit("S2", "Gross margin was 71.1%.")]


def test_scorer_cited_numbers_and_dangling():
    s = score(TASK, {"turns": [trace("Выручка $215.9B [S1].", HITS)]})
    assert s["pass"] and s["checks"]["cited_numbers"] is True and s["checks"]["must"]
    assert s["labeled_sentences"] == 1 and s["dangling_labels"] == 0 and s["unverified_numbers"] == 0
    s = score(TASK, {"turns": [trace("Выручка $215,9 млрд [S2].", HITS)]})
    assert not s["pass"] and s["failed"] == ["cited_numbers"] and s["unverified_numbers"] == 1
    s = score(TASK, {"turns": [trace("Выручка $215,9 млрд [S1], см. [S9].", HITS)]})
    assert not s["pass"] and "cites" in s["failed"] and s["dangling_labels"] == 1
    s = score(TASK, {"turns": [trace("Выручка $215,9 млн.", HITS)]})
    assert s["checks"]["cited_numbers"] is None and "must" in s["failed"]


def test_scorer_cited_numbers_every_turn_and_stored_citations():
    t1 = trace("Выручка $215,9 млрд [S2].", HITS)
    t2 = trace("Выручка $215,9 млрд [S1].", [])
    s = score(Task.model_validate({**TASK.model_dump(), "turns": [{"user": "a"}, {"user": "b"}]}), {"turns": [t1, t2]})
    assert s["checks"]["t1.cited_numbers"] is False and s["checks"]["cited_numbers"] is True and not s["pass"]
    stored = {**t1, "citations": {"dangling": [], "sentences": [], "unverified": [], "numbers_checked": 0}}
    assert score(TASK, {"turns": [stored]})["checks"]["cited_numbers"] is None       # the runtime result is used


def test_summary_shares():
    flat = [{"answers": 2, "answers_with_dangling": 1, "dangling_labels": 2, "labeled_sentences": 4,
             "labeled_sentences_unverified": 1, "numbers_checked": 10, "unverified_numbers": 3},
            {"answers": 2, "answers_with_dangling": 0, "dangling_labels": 0, "labeled_sentences": 0,
             "labeled_sentences_unverified": 0, "numbers_checked": 0, "unverified_numbers": 0}, {}]
    s = citation_shares(flat)
    assert (s["dangling_answer_share"], s["labeled_sentence_unverified_share"], s["unverified_number_share"]) \
        == (0.25, 0.25, 0.3)
