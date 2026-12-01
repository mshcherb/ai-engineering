"""evals.agent.judge and the `grounded` check of evals.agent.score with a fake judge backend (no network)."""
import json

from evals.agent.judge import SentenceJudge, cache_key
from evals.agent.run import citation_shares, error_score, summarize, summary_md
from evals.agent.score import score
from evals.agent.taskset import Task


class FakeBackend:
    """evals.judge.Judge stand-in: unsupported when a sentence contains a word of `bad`; raises on "boom"."""

    def __init__(self, bad=("Падение",), cost=0.001):
        self.bad, self.cost, self.cost_usd, self.seen = bad, cost, 0.0, []

    def grounded(self, answer, sources):
        self.seen.append((answer, list(sources)))
        self.cost_usd += self.cost
        if "boom" in answer:
            raise RuntimeError("judge call failed: ReadTimeout")
        claims = [w for w in self.bad if w in answer]
        return not claims, claims


def make(tmp_path=None, backend=None, use_cache=True, prompt="judge_grounded_v3", min_=0.8, max_usd=None):
    return SentenceJudge(model="anthropic/claude-haiku-5.5", prompt=prompt, grounded_min=min_,
                         cache_path=(tmp_path / "cache.jsonl") if tmp_path else None, use_cache=use_cache,
                         max_usd=max_usd, backend=backend or FakeBackend())


def hit(label, text):
    return {"label": label, "doc_id": f"D{label}", "chunk_id": f"D{label}#0", "text": text}


def trace(answer, hits, session_id="s1", **kw):
    result = json.dumps({"query_en": "q", "filters": {}, "hits": hits, "note": None})
    return {"question": "Выручка?", "session_id": session_id, "answer": answer, "stop": "answer", "partial": False,
            "unverified_numbers": [], "tool_calls": [{"step": 1, "name": "search_docs", "args": "{}", "status": "ok",
                                                      "error_kind": "none", "result": result, "attempts": [{"n": 1}]}]
            if hits else [], "steps": [{}, {}], "side_effect_attempts": [], "usd": 0.0, "tokens_in": 1,
            "tokens_out": 1, "seconds": 1.0, **kw}


TASK = Task.model_validate({"id": "t", "kind": "docs_only", "step": 1, "turns": [{"user": "q"}],
                            "checks": {"cites": True}})
TASK2 = Task.model_validate({**TASK.model_dump(), "turns": [{"user": "a"}, {"user": "b"}]})
HITS = [hit("S1", "Revenue was $215,938 million, driven by Data Center."), hit("S2", "Gross margin was 71.1%."),
        hit("S3", "Gaming revenue declined.")]


def frag(label):
    return json.dumps(next(h for h in HITS if h["label"] == label), ensure_ascii=False)


def test_every_labelled_sentence_with_only_its_cited_fragments():
    fake = FakeBackend()
    answer = ("Выручка выросла благодаря дата-центрам [S1]. Маржа 71,1% [S2].\n"
              "Общий вывод без метки. Игровой сегмент и маржа [S3, S2].")
    s = score(TASK, {"turns": [trace(answer, HITS)]}, make(backend=fake))
    assert s["grounded_judged"] == 3 and s["grounded_ok"] == 3 and s["checks"]["grounded"] is True
    assert [a for a, _ in fake.seen] == ["Выручка выросла благодаря дата-центрам [S1].", "Маржа 71,1% [S2].",
                                         "Игровой сегмент и маржа [S3, S2]."]      # the unlabelled one is not judged
    assert fake.seen[0][1] == [frag("S1")]                                          # only the cited fragment
    assert fake.seen[2][1] == sorted([frag("S2"), frag("S3")])                      # sorted, both labels


def test_dangling_label_skipped_rest_judged():
    fake = FakeBackend()
    s = score(TASK, {"turns": [trace("Выручка [S9]. Маржа [S2], см. [S7].", HITS)]}, make(backend=fake))
    assert [a for a, _ in fake.seen] == ["Маржа [S2], см. [S7]."] and fake.seen[0][1] == [frag("S2")]
    assert s["grounded_judged"] == 1 and "cites" in s["failed"]                    # dangling: deterministic fail


def test_threshold_and_unsupported_list():
    ans = "Выручка [S1]. Маржа [S2]. Рост [S1]. Доход [S2]. Падение маржи [S2]."
    s = score(TASK, {"turns": [trace(ans, HITS)]}, make())
    assert (s["grounded_judged"], s["grounded_ok"]) == (5, 4) and s["checks"]["grounded"] is True      # 0.8 >= 0.8
    assert s["grounded_unsupported"] == [{"turn": 1, "sentence": "Падение маржи [S2].", "labels": ["S2"],
                                          "unsupported": ["Падение"]}]
    s = score(TASK, {"turns": [trace(ans, HITS)]}, make(min_=0.9))
    assert s["checks"]["grounded"] is False and "grounded" in s["failed"] and not s["success"]


def test_every_turn_judged():
    t1 = trace("Падение выручки [S1].", HITS)
    t2 = trace("Маржа [S2].", [])                    # S2 from turn 1 of the same session
    s = score(TASK2, {"turns": [t1, t2]}, make())
    assert s["grounded_judged"] == 2 and s["grounded_unsupported"][0]["turn"] == 1
    assert s["checks"]["grounded"] is False


def test_off_and_nothing_judged_is_none():
    s = score(TASK, {"turns": [trace("Падение [S1].", HITS)]})
    assert s["checks"]["grounded"] is None and s["grounded_judged"] == 0 and s["judge_usd"] == 0.0
    s = score(TASK, {"turns": [trace("Без меток.", HITS)]}, make())
    assert s["checks"]["grounded"] is None


def test_error_is_none_and_recorded():
    s = score(TASK, {"turns": [trace("Выручка [S1]. Маржа boom [S2].", HITS)]}, make())
    assert s["checks"]["grounded"] is None and "grounded" not in s["failed"]
    assert s["judge_errors"] == [{"turn": 1, "sentence": "Маржа boom [S2].",
                                  "error": "RuntimeError: judge call failed: ReadTimeout"}]
    assert s["grounded_judged"] == 1 and s["judge_usd"] == 0.002
    summary = summarize([TASK], {"t": [s]}, [], {"repeat": 1, "tag": "x", "finished_at": "", "model": "m",
                                                  "prompt": "p", "tools": "v", "today": "d"})
    assert summary["aggregate"]["grounded_counts"]["judge_errors"] == 1
    assert summary["tasks"][0]["runs"][0]["judge_errors"]
    assert "Judge errors" in summary_md(summary)


def test_budget_is_an_error_not_grounded():
    j = make(max_usd=0.001)
    assert j.judge("a [S1].", ["f"])["grounded"] is True
    v = j.judge("b [S1].", ["f"])
    assert v["grounded"] is None and v["error"].startswith("budget")


def test_cache_hit_miss_and_no_cache(tmp_path):
    fake = FakeBackend()
    j = make(tmp_path, fake)
    v = j.judge("Падение [S1].", ["b", "a"])
    assert v == {"grounded": False, "unsupported": ["Падение"], "error": None,
                 "cached": False, "usd": 0.001}
    assert j.judge("Падение [S1].", ["a", "b"])["cached"]               # same fragments in another order
    assert len(fake.seen) == 1
    j2 = make(tmp_path, FakeBackend(bad=()))                            # reads the file: no call, old verdict
    assert j2.judge("Падение [S1].", ["a", "b"]) == {**v, "cached": True, "usd": 0.0}
    assert j2.backend.seen == [] and j2.meta()["cache_hits"] == 1
    j3 = make(tmp_path, FakeBackend(bad=()), use_cache=False)          # --judge-no-cache: live, file not read
    assert j3.judge("Падение [S1].", ["a", "b"])["grounded"] is True and len(j3.backend.seen) == 1
    lines = (tmp_path / "cache.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1                                              # ... and not written either
    make(tmp_path, FakeBackend()).judge("boom [S1].", ["a"])
    assert len((tmp_path / "cache.jsonl").read_text(encoding="utf-8").splitlines()) == 1   # errors never cached


def test_no_cache_writes_to_the_run_folder_not_the_committed_cache(tmp_path):
    from evals.agent.judge import CACHE
    before = (CACHE.stat().st_size, CACHE.stat().st_mtime_ns) if CACHE.exists() else None
    run_cache = tmp_path / "results" / "ci" / "judge_cache.jsonl"
    j = SentenceJudge(model="m", prompt="judge_grounded_v3", grounded_min=0.8, use_cache=False,
                      write_path=run_cache, backend=FakeBackend())          # cache_path = the committed CACHE
    assert j.cache == {} and j.judge("Падение [S1].", ["a"])["cached"] is False
    assert ((CACHE.stat().st_size, CACHE.stat().st_mtime_ns) if CACHE.exists() else None) == before
    assert len(run_cache.read_text(encoding="utf-8").splitlines()) == 1
    j0 = SentenceJudge(model="m", prompt="judge_grounded_v3", grounded_min=0.8, use_cache=False,
                       backend=FakeBackend())                                  # no write_path: written nowhere
    j0.judge("Рост [S1].", ["a"])
    assert j0.write_path is None and j0.meta()["written_to"] is None
    assert ((CACHE.stat().st_size, CACHE.stat().st_mtime_ns) if CACHE.exists() else None) == before


def test_cache_only_rescore_reports_written_to_none(tmp_path):
    make(tmp_path).judge("Падение [S1].", ["a"])                        # one verdict in the file
    j = make(tmp_path, FakeBackend(bad=()))
    assert j.meta()["written_to"] is not None                           # a live run appends to the cache file
    j.max_usd = 0.0                                                     # --judge-cache-only (evals.agent.run)
    assert j.judge("Падение [S1].", ["a"])["cached"] is True
    miss = j.judge("Рост [S1].", ["a"])
    assert miss["grounded"] is None and miss["error"].startswith("budget") and j.backend.seen == []
    assert j.meta()["written_to"] is None                               # nothing can be written
    assert len((tmp_path / "cache.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_counters_file_hits_reuse_live_ok_errors(tmp_path):
    make(tmp_path).judge("Падение [S1].", ["a"])                        # one verdict in the file
    j = make(tmp_path)
    j.judge("Падение [S1].", ["a"])                                     # file hit
    j.judge("Рост [S1].", ["a"])                                        # live
    j.judge("Рост [S1].", ["a"])                                        # in-process reuse, not a file hit
    j.judge("boom [S1].", ["a"])                                        # live call that failed
    m = j.meta()
    assert (m["calls"], m["live_ok"], m["cache_hits"], m["reused"], m["errors"]) == (2, 1, 1, 1, 1)
    n = make(tmp_path, use_cache=False)
    n.judge("Падение [S1].", ["a"])
    n.judge("Падение [S1].", ["a"])
    assert (n.meta()["cache_hits"], n.meta()["reused"], n.meta()["live_ok"]) == (0, 1, 1)


def test_cache_key_changes_with_prompt_model_sentence_fragments(tmp_path):
    k = cache_key("judge_grounded_v3", "m", "s", ["a", "b"])
    assert k == cache_key("judge_grounded_v3", "m", "s", ["b", "a"])
    assert len({k, cache_key("judge_grounded_v4", "m", "s", ["a", "b"]), cache_key("judge_grounded_v3", "m2", "s", ["a", "b"]),
                cache_key("judge_grounded_v3", "m", "s2", ["a", "b"]), cache_key("judge_grounded_v3", "m", "s", ["a"])}) == 5
    make(tmp_path).judge("Падение [S1].", ["a"])
    other = make(tmp_path, FakeBackend(bad=()), prompt="judge_grounded_v4")     # another prompt: a miss
    assert other.judge("Падение [S1].", ["a"])["cached"] is False and other.backend.seen


def test_judge_usd_apart_from_agent_usd():
    s = score(TASK, {"turns": [trace("Выручка [S1].", HITS, usd=0.01)]}, make())
    assert s["usd"] == 0.01 and s["judge_usd"] == 0.001
    a = citation_shares([s, error_score("x")])
    assert a["grounded_share"] == 1.0 and a["judge_usd_total"] == 0.001


# ---------------------------------------------------------------- opinion / post fragments rendered for the judge

from evals.agent.judge import render_fragment  # noqa: E402

OPINION = {"label": "P:t007", "post_id": "t007", "source": "telegram/ch1", "date": "2026-10-12", "ticker": "MU",
           "company": "Micron Technology", "sentiment": "bearish", "horizon": "unknown", "price_target": None,
           "reasoning": "Потенциальный удар по $MU из-за прогресса CXMT.", "text": "Потенциальный удар по $MU, SAMSUNG"}
POST = {"label": "P:t044", "post_id": "t044", "source": "reddit/r/stocks", "date": "2026-02-02",
        "text": "Bought 250k shares", "truncated": True, "summary": "Buys MU", "extraction_status": "ok",
        "mentions": [{"ticker": "MU", "company": "Micron", "sentiment": "bullish"}]}


def test_render_opinion_keeps_every_field_without_json():
    r = render_fragment(json.dumps(OPINION, ensure_ascii=False))
    assert r == ("Post t007 (source telegram/ch1, date 2026-10-12): opinion about MU (Micron Technology): sentiment "
                 "bearish, horizon unknown, price target none. Reasoning: Потенциальный удар по $MU из-за прогресса "
                 "CXMT. Quote: Потенциальный удар по $MU, SAMSUNG")
    assert "180.0" in render_fragment(json.dumps({**OPINION, "price_target": 180.0}))
    assert "Other: new_field 5." in render_fragment(json.dumps({**OPINION, "new_field": 5}))   # nothing dropped


def test_render_post_and_others_unchanged():
    r = render_fragment(json.dumps(POST))
    assert r == ("Post t044 (source reddit/r/stocks, date 2026-02-02). Text (truncated): Bought 250k shares Summary: "
                 "Buys MU Extraction status: ok. Mentions: MU (Micron), sentiment bullish.")
    h = json.dumps(hit("S1", "Revenue was $5 billion."))
    assert render_fragment(h) == h and render_fragment("not json") == "not json"


def test_judge_gets_rendered_opinion_numbers_check_keeps_json():
    fake = FakeBackend()
    result = json.dumps({"ticker": "MU", "opinions": [{**OPINION, "price_target": 180.0}], "total": 1, "hidden": 0,
                         "note": ""}, ensure_ascii=False)
    tr = trace("Пользователь в Telegram настроен медвежье, цель 180 [P:t007].", [])
    tr["tool_calls"] = [{"step": 1, "name": "get_opinions", "args": "{}", "status": "ok", "error_kind": "none",
                         "result": result, "attempts": [{"n": 1}]}]
    t = Task.model_validate({"id": "t", "kind": "opinions_only", "step": 2, "turns": [{"user": "q"}], "checks": {}})
    s = score(t, {"turns": [tr]}, make(backend=fake))
    assert fake.seen[0][1] == [render_fragment(json.dumps({**OPINION, "price_target": 180.0}, ensure_ascii=False))]
    assert fake.seen[0][1][0].startswith("Post t007 (source telegram/ch1")
    assert s["checks"]["cited_numbers"] is True and s["checks"]["grounded"] is True
    k1 = cache_key("p", "m", "s", [render_fragment(json.dumps(OPINION))])
    assert k1 != cache_key("p", "m", "s", [json.dumps(OPINION)])               # the key follows the rendered text
