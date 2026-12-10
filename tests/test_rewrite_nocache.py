"""Rewriter without the cache (HW2 CI runs live): evals/rewrite_cache.jsonl is neither read nor written.
A fake client stands in for the model; no network."""
import json
import sys
from pathlib import Path

import pytest

import evals.answer_eval as answer_eval
import rag.answer
import rag.rewrite
from extractor.client import CallResult
from rag.rewrite import Rewriter

QUESTION = "Какая выручка у JPM во втором квартале 2026 года?"
LIVE = {"query_en": "JPMorgan revenue in Q2 2026", "tickers": ["jpm"],
        "period": {"year": 2026, "quarter": 2, "fiscal": False}}


class FakeClient:
    def __init__(self):
        self.calls = 0

    def extract(self, system_prompt, text, temperature, top_p, schema=None):
        self.calls += 1
        return CallResult(content=json.dumps(LIVE), cost_usd=0.0001, latency_s=0.01)


def planted_cache(tmp_path: Path, rw_key: str) -> Path:
    path = tmp_path / "rewrite_cache.jsonl"
    rec = {"key": rw_key, "prompt": "p", "model": "m", "question": QUESTION, "query_en": "PLANTED",
           "tickers": ["XXX"], "period": None, "cost_usd": 0.0, "latency_s": 0.0}
    path.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def test_planted_record_is_used_with_a_cache(tmp_path):
    """Control: the same planted record is served when a cache file is given."""
    key = Rewriter(cache=None).key(QUESTION)
    path = planted_cache(tmp_path, key)
    rw = Rewriter(cache=path)
    rw._client = FakeClient()
    r = rw.rewrite(QUESTION)
    assert r.query_en == "PLANTED" and rw._client.calls == 0


def test_cache_file_not_read(tmp_path, monkeypatch):
    key = Rewriter(cache=None).key(QUESTION)
    path = planted_cache(tmp_path, key)
    before = path.read_bytes()
    real = rag.rewrite.CACHE
    real_before = real.read_bytes() if real.exists() else None
    monkeypatch.setattr(rag.rewrite, "CACHE", path)    # even a module-level lookup would find the plant

    touched = []
    orig_read_text, orig_open = Path.read_text, Path.open

    def spy_read_text(self, *a, **kw):
        if self.name == "rewrite_cache.jsonl":
            touched.append(("read", self))
        return orig_read_text(self, *a, **kw)

    def spy_open(self, *a, **kw):
        if self.name == "rewrite_cache.jsonl":
            touched.append(("open", self))
        return orig_open(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "open", spy_open)

    rw = Rewriter(cache=None)
    rw._client = FakeClient()
    r1 = rw.rewrite(QUESTION)
    r2 = rw.rewrite(QUESTION)
    assert r1.query_en == r2.query_en == LIVE["query_en"]
    assert r1.tickers == ["JPM"] and r1.error is None
    assert rw._client.calls == 2                       # no in-memory reuse either: every call is live
    assert touched == []
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert (real.read_bytes() if real.exists() else None) == real_before


def test_default_cache_is_the_committed_file():
    assert Rewriter().cache_path == rag.rewrite.CACHE


def test_cli_no_rewrite_cache_passes_none(tmp_path, monkeypatch):
    seen = {}

    class FakeRAG:
        def __init__(self, *a, **kw):
            seen.update(kw)

        def ask(self, question):
            return {"found": False, "answer": "не знаю", "cited": [], "latency_s": 0.0,
                    "cost_usd": 0.0, "prompt": "answer_vX"}

    monkeypatch.setattr(rag.answer, "RAG", FakeRAG)
    monkeypatch.setattr(answer_eval, "OUT", tmp_path)
    monkeypatch.setattr(answer_eval, "ANSWERS", tmp_path / "answers.jsonl")
    monkeypatch.setattr(answer_eval, "ROOT", tmp_path.parent)
    monkeypatch.setattr(sys, "argv", ["answer_eval", "--no-rewrite-cache"])
    answer_eval.main()
    assert "rewrite_cache" in seen and seen["rewrite_cache"] is None

    seen.clear()
    monkeypatch.setattr(sys, "argv", ["answer_eval"])
    answer_eval.main()
    assert seen.get("rewrite_cache", rag.rewrite.CACHE) == rag.rewrite.CACHE   # default unchanged


def test_rag_passes_cache_to_rewriter(monkeypatch):
    got = {}

    class SpyRewriter:
        def __init__(self, *a, **kw):
            got.update(kw)

    monkeypatch.setattr(rag.answer, "Rewriter", SpyRewriter)
    monkeypatch.setattr(rag.answer, "Retriever", lambda *a, **kw: None)
    monkeypatch.setattr(rag.answer, "make_client", lambda *a, **kw: None)
    rag.answer.RAG(rewrite_cache=None)
    assert got == {"cache": None}
    got.clear()
    rag.answer.RAG()
    assert got.get("cache", rag.rewrite.CACHE) == rag.rewrite.CACHE


@pytest.mark.parametrize("flag", ["--no-rewrite-cache"])
def test_help_mentions_flag(flag, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["answer_eval", "--help"])
    with pytest.raises(SystemExit):
        answer_eval.main()
    assert flag in capsys.readouterr().out
