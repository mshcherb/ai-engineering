"""Public repo hygiene (HW4 3c, C2): no full agent traces tracked, HW1 post origins pseudonymized (the ids, sources,
dates, texts and the golden set unchanged), committed eval summaries free of raw PII. No network, no LLM."""
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from guardrails.pii import mask, mask_obj

ROOT = Path(__file__).resolve().parent.parent
TEXTS = ROOT / "data" / "texts.jsonl"
GOLDEN = ROOT / "data" / "golden.json"
TASKS = ROOT / "evals" / "agent" / "tasks.json"
FINGERPRINT = Path(__file__).parent / "fixtures" / "texts_fingerprint.json"
HW1_RESULTS = sorted((ROOT / "results").glob("*.jsonl")) + sorted((ROOT / "results" / "superseded").glob("*.jsonl"))

# <source>:p<NN>, NN = rank of the post among the posts of its source in id order
PSEUDONYM = re.compile(r"^(?P<source>telegram/ch\d+|reddit/r/\w+):p\d{2}$")
# what an original origin looked like: a numeric Telegram message id or a Reddit item key
ORIGINAL_ORIGIN = re.compile(r"(?:telegram/ch\d+|reddit/r/\w+):(?:\d+|rd_\d+)\b")
ORIGINAL_LINK = re.compile(r"t\.me/[\w+]+/\d+|reddit\.com/r/\w+/comments/")
TRACE = re.compile(r"^evals/agent/results/.+-r\d+\.json$")


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def tracked_files() -> list[str]:
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("no git checkout")
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True).stdout
    return out.splitlines()


def post_hash(id_: str, source: str, date: str, text: str) -> str:
    return hashlib.sha256(json.dumps([id_, source, date, text], ensure_ascii=False).encode()).hexdigest()


def test_no_full_traces_tracked():
    traces = [f for f in tracked_files() if TRACE.match(f)]
    assert not traces, f"{len(traces)} full agent traces tracked, e.g. {traces[:3]}"


def test_texts_origin_pseudonymized():
    from scripts.anonymize_texts import pseudonyms
    posts = read_jsonl(TEXTS)
    expected = pseudonyms(posts)
    for p in posts:
        m = PSEUDONYM.match(p["origin"])
        assert m and m.group("source") == p["source"], (p["id"], p["origin"])
        assert p["origin"] == expected[p["id"]], (p["id"], p["origin"])
    assert len({p["origin"] for p in posts}) == len(posts)
    raw = TEXTS.read_text(encoding="utf-8")
    assert not ORIGINAL_ORIGIN.search(raw) and not ORIGINAL_LINK.search(raw)


@pytest.mark.parametrize("path", HW1_RESULTS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_hw1_results_carry_no_original_origin(path):
    raw = path.read_text(encoding="utf-8")
    assert not ORIGINAL_ORIGIN.search(raw) and not ORIGINAL_LINK.search(raw)
    for row in read_jsonl(path):
        if "origin" in row:
            assert PSEUDONYM.match(row["origin"]), (path.name, row.get("id"), row["origin"])


def test_mcp_task_ids_unchanged(opinions_db):
    """Everything except origin is the same as before pseudonymization: ids, sources, dates, texts (so the post ids
    in the agent tasks and the MCP DB point at the same posts) and the HW1 golden set byte for byte."""
    ref = json.loads(FINGERPRINT.read_text(encoding="utf-8"))
    assert hashlib.sha256(GOLDEN.read_bytes()).hexdigest() == ref["golden_sha256"]
    posts = {p["id"]: p for p in read_jsonl(TEXTS)}
    assert list(posts) == list(ref["posts"])
    for pid, p in posts.items():
        assert post_hash(pid, p["source"], p["date"], p["text"]) == ref["posts"][pid], pid
    task_ids = set(re.findall(r"\bt0\d\d\b", TASKS.read_text(encoding="utf-8")))
    assert task_ids and task_ids <= set(posts), task_ids - set(posts)
    con = sqlite3.connect(f"{opinions_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        db = {r[0]: r[1:] for r in con.execute("SELECT post_id, source, date, text, origin FROM posts")}
    finally:
        con.close()
    for pid in sorted(task_ids | set(posts)):
        source, date, text, origin = db[pid]
        assert post_hash(pid, source, date, text) == ref["posts"][pid], pid
        assert origin == posts[pid]["origin"], pid


def test_committed_summaries_have_no_raw_pii():
    summaries = [f for f in tracked_files()
                 if re.match(r"^evals/agent/results/[^/]+/summary[^/]*\.(json|md)$", f) and (ROOT / f).exists()]
    assert summaries
    dirty = []
    for f in summaries:
        text = (ROOT / f).read_text(encoding="utf-8")
        if f.endswith(".json"):
            obj = json.loads(text)
            if mask_obj(obj) != obj:
                dirty.append(f)
        elif mask(text)[0] != text:
            dirty.append(f)
    assert not dirty, dirty


# an original Telegram message id (3+ digits) next to a source label; pseudonyms are `:pNN`, test records use `:1`
ORIGINAL_TG_ID = r"telegram/ch[0-9]+:[0-9]{3,}"
LOCAL_SOURCES = ROOT / "data" / "raw" / "sources.local.json"
NOT_PUBLISHED = [":(exclude)tests/fixtures", ":(exclude)notes"]


def git_grep(*args: str) -> list[str]:
    tracked_files()  # skips without a git checkout
    res = subprocess.run(["git", "-C", str(ROOT), "grep", "-l", *args, "--", ".", *NOT_PUBLISHED],
                         capture_output=True, text=True)
    assert res.returncode in (0, 1), res.stderr  # 1 = no match
    return res.stdout.splitlines()


def test_no_original_telegram_ids_tracked():
    hits = git_grep("-E", ORIGINAL_TG_ID)
    assert not hits, f"original Telegram message ids in tracked files: {hits}"


def test_no_raw_source_names_tracked():
    """The raw export file names (look like real channel handles) and the hand-excluded message ids live only in
    the local, gitignored config of scripts/build_dataset.py; none of them may appear in a tracked file."""
    if not LOCAL_SOURCES.exists():
        pytest.skip("no local data/raw/sources.local.json")
    cfg = json.loads(LOCAL_SOURCES.read_text(encoding="utf-8"))
    values = set(cfg["exclude_ids"])
    for fname in [*cfg["telegram"], cfg["reddit"]]:
        values |= {fname, Path(fname).stem}
    patterns = [arg for v in sorted(values) for arg in ("-e", v)]
    hits = git_grep("-F", "-i", *patterns)
    assert not hits, f"raw source names / original ids in tracked files: {hits}"
