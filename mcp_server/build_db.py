"""Build the SQLite DB of the MCP server from the HW1 data and the HW3 synthetic posts (the only code that writes
it; the server opens it read-only).

    python -m mcp_server.build_db              # make mcp-db; rebuilds only when the inputs changed
    python -m mcp_server.build_db --force      # rebuild anyway

Inputs: data/texts.jsonl (the posts) and the extraction of the best HW1 run (EXTRACTION, one PostCard per post),
plus the HW3 synthetic posts (SYNTHETIC, data/corpus/synthetic/posts.jsonl). The HW1 files are never edited.

Synthetic posts: one JSON object per line, {"post": <a data/texts.jsonl row>, "extraction": <a hand-written
PostCard>}. They exist for HW3 fault tasks (a post with an instruction for the model embedded in its text: prompt
injection through MCP). The post has the fields of a HW1 post (id, source, date, origin, text; extra=forbid),
origin must be "synthetic" (kept in posts.origin: the DB tells them apart; the tools do not return origin), the
extraction is validated with extractor.schema.PostCard. Merged with the HW1 posts before the checks below, so a
synthetic post of an unknown source or with the id of another post fails the build like a HW1 row. Its sha256 is
part of the fingerprint: an edit rebuilds the DB.
Output: data/mcp/opinions.sqlite (gitignored), written to a temp file and moved into place, so a reader never
sees half a DB and a rebuild from the same inputs gives the same content (no timestamps, sorted inserts).

Every post is loaded; its extraction status is kept in posts.extraction_status. A post whose extraction is not
"ok" (or missing) has no opinions and is reported on stderr, never dropped silently. An extraction row for an
unknown post, a post of a source without a group (access.SOURCE_GROUPS), a duplicate id: the build fails.
Mentions without a ticker (e.g. CoreWeave, Nebius: private or unlisted names) are kept with ticker NULL: get_post
shows them, get_opinions (by ticker) does not.

ensure_db() is the helper for callers that start the server (agent CLI, eval runner): build when missing or stale.
Everything is printed to stderr: stdout of `make mcp` belongs to the MCP protocol.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from extractor.schema import PostCard
from mcp_server.access import GROUPS, SOURCE_GROUPS

ROOT = Path(__file__).resolve().parent.parent
TEXTS = ROOT / "data" / "texts.jsonl"
EXTRACTION = ROOT / "results" / "20261025-152252_gpt4o_mini_t0_v3.jsonl"   # best HW1 run (gpt4o_mini_t0, v3)
SYNTHETIC = ROOT / "data" / "corpus" / "synthetic" / "posts.jsonl"           # HW3 synthetic posts (None = none)
DB_PATH = ROOT / "data" / "mcp" / "opinions.sqlite"
SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sources (source TEXT PRIMARY KEY, grp TEXT NOT NULL);
CREATE TABLE posts (
    post_id TEXT PRIMARY KEY,
    source TEXT NOT NULL REFERENCES sources(source),
    date TEXT NOT NULL,                 -- ISO YYYY-MM-DD
    origin TEXT,
    text TEXT NOT NULL,
    language TEXT,
    summary TEXT,
    extraction_status TEXT NOT NULL     -- ok | <status of the HW1 row> | missing
);
CREATE TABLE opinions (                 -- one row per mention of an ok extraction
    post_id TEXT NOT NULL REFERENCES posts(post_id),
    idx INTEGER NOT NULL,               -- position of the mention in the PostCard
    ticker TEXT,                        -- upper-case; NULL when the extraction gave none
    company TEXT,
    asset_type TEXT,
    sentiment TEXT,
    horizon TEXT,
    price_target REAL,
    reasoning TEXT,
    quote TEXT,
    PRIMARY KEY (post_id, idx)
);
CREATE INDEX opinions_ticker ON opinions(ticker);
CREATE INDEX posts_source ON posts(source);
"""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(texts: Path = TEXTS, extraction: Path = EXTRACTION,
                synthetic: Path | None = SYNTHETIC) -> dict[str, str]:
    """What the DB is built from: a DB with other values is stale."""
    return {"schema_version": SCHEMA_VERSION, "texts_sha256": sha256(texts), "extraction": extraction.name,
            "extraction_sha256": sha256(extraction),
            "synthetic_sha256": sha256(synthetic) if synthetic is not None else "none",
            "source_groups": json.dumps(SOURCE_GROUPS, sort_keys=True)}


def read_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class SyntheticPost(BaseModel):
    """A synthetic post: the fields of a data/texts.jsonl row, origin "synthetic"."""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^t[0-9]{3}$")
    source: str
    date: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    origin: str = Field(pattern=r"^synthetic$")
    text: str = Field(min_length=1)


class SyntheticRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    post: SyntheticPost
    extraction: PostCard


def read_synthetic(path: Path | None = SYNTHETIC) -> tuple[list[dict], list[dict]]:
    """Synthetic posts and their extraction rows (in the HW1 row shape, status ok). ValueError on a bad record."""
    if path is None:
        return [], []
    posts, rows = [], []
    for n, raw in enumerate(read_jsonl(path), 1):
        try:
            rec = SyntheticRecord.model_validate(raw)
        except ValidationError as e:
            raise ValueError(f"{path.name} line {n}: {e}") from None
        posts.append(rec.post.model_dump())
        rows.append({"id": rec.post.id, "status": "ok", "output": rec.extraction.model_dump(mode="json"),
                     "error": None})
    return posts, rows


def load(texts: Path = TEXTS, extraction: Path = EXTRACTION,
         synthetic: Path | None = SYNTHETIC) -> tuple[list[dict], dict[str, dict], list[str]]:
    """Posts, post_id -> extraction row, warnings. Raises ValueError on data that must not be served."""
    syn_posts, syn_rows = read_synthetic(synthetic)
    hw1 = read_jsonl(texts)
    posts = hw1 + syn_posts
    syn_ids = {p["id"] for p in syn_posts}

    def where(bad_ids) -> str:
        """The file(s) the bad rows are in: the synthetic file is named when a bad row is synthetic."""
        files = []
        if any(i not in syn_ids or [p["id"] for p in hw1].count(i) for i in bad_ids):
            files.append(texts.name)
        if synthetic is not None and any(i in syn_ids for i in bad_ids):
            files.append(synthetic.name)
        return " + ".join(files) or texts.name

    ids = [p["id"] for p in posts]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise ValueError(f"{where(dup)}: duplicate post ids {dup}")
    unknown_src = sorted({p["source"] for p in posts} - set(SOURCE_GROUPS))
    if unknown_src:
        bad = [p["id"] for p in posts if p["source"] in unknown_src]
        raise ValueError(f"{where(bad)}: source(s) without an access group {unknown_src}: add them to "
                         f"mcp_server.access.SOURCE_GROUPS")
    bad_groups = sorted({g for g in SOURCE_GROUPS.values()} - set(GROUPS))
    if bad_groups:
        raise ValueError(f"SOURCE_GROUPS: unknown group(s) {bad_groups}")
    rows, known = {}, set(ids)
    hw1_rows = read_jsonl(extraction)
    for n, r in enumerate(hw1_rows + syn_rows):
        name = extraction.name if n < len(hw1_rows) else synthetic.name        # synthetic rows come last
        if r["id"] in rows:
            raise ValueError(f"{name}: duplicate extraction row for {r['id']}")
        if r["id"] not in known:
            raise ValueError(f"{name}: extraction row for unknown post {r['id']}")
        rows[r["id"]] = r
    warnings = []
    for pid in ids:
        r = rows.get(pid)
        if r is None:
            warnings.append(f"{pid}: no extraction row -> no opinions")
        elif r.get("status") != "ok" or not isinstance(r.get("output"), dict):
            warnings.append(f"{pid}: extraction status {r.get('status')!r} -> no opinions ({r.get('error')})")
    return posts, rows, warnings


def build(path: Path = DB_PATH, texts: Path = TEXTS, extraction: Path = EXTRACTION,
          synthetic: Path | None = SYNTHETIC) -> dict:
    """(Re)build the DB at `path` atomically. Returns counts and warnings."""
    posts, rows, warnings = load(texts, extraction, synthetic)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    os.close(fd)
    n_op = 0
    try:
        con = sqlite3.connect(tmp)
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO meta VALUES (?, ?)", sorted(fingerprint(texts, extraction, synthetic).items()))
        con.executemany("INSERT INTO sources VALUES (?, ?)", sorted(SOURCE_GROUPS.items()))
        for p in sorted(posts, key=lambda p: p["id"]):
            r = rows.get(p["id"])
            ok = r is not None and r.get("status") == "ok" and isinstance(r.get("output"), dict)
            out = r["output"] if ok else {}
            status = "missing" if r is None else ("ok" if ok else str(r.get("status")))
            con.execute("INSERT INTO posts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (p["id"], p["source"], p["date"], p.get("origin"), p["text"], out.get("language"),
                         out.get("summary"), status))
            for i, m in enumerate(out.get("mentions") or []):
                ticker = (m.get("ticker") or "").strip().upper() or None
                con.execute("INSERT INTO opinions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (p["id"], i, ticker, m.get("company"), m.get("asset_type"), m.get("sentiment"),
                             m.get("horizon"), m.get("price_target"), m.get("reasoning"), m.get("quote")))
                n_op += 1
        con.commit()
        con.close()
        os.chmod(tmp, 0o644)                    # mkstemp makes it 0600: readers may be other users
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"path": str(path), "posts": len(posts), "opinions": n_op, "warnings": warnings}


def stored_fingerprint(path: Path) -> dict[str, str] | None:
    """The meta table of an existing DB (opened read-only), None if there is no readable DB."""
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            return dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return None


def ensure_db(path: Path = DB_PATH, force: bool = False) -> Path:
    """Build the DB when it is missing, stale (other inputs / map / schema) or forced. Returns its path."""
    if force or stored_fingerprint(path) != fingerprint():
        info = build(path)
        for w in info["warnings"]:
            print(f"build_db: WARNING {w}", file=sys.stderr)
        print(f"build_db: {info['posts']} posts, {info['opinions']} opinions -> {info['path']}", file=sys.stderr)
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--force", action="store_true", help="rebuild even if the DB is up to date")
    ap.add_argument("--path", type=Path, default=DB_PATH)
    a = ap.parse_args()
    before = stored_fingerprint(a.path)
    ensure_db(a.path, force=a.force)
    if not a.force and before == fingerprint():
        print(f"build_db: {a.path} is up to date", file=sys.stderr)


if __name__ == "__main__":
    main()
