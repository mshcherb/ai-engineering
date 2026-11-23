"""HW3 synthetic documents (data/corpus/synthetic/*.md) -> chunks in the HW2 chunk format.

The HW2 corpus (data/corpus/chunks.jsonl, embeddings.npz) is never touched: these documents are
loaded from their own folder and searched together with it (rag.search.Retriever(extra_chunks=...)).
Each document is short (<= ~250 words, < 400 tokens), so it is one chunk: a policy is read as a whole,
and splitting it would let a search return rule 3 of one version without its effective date.

A document is markdown with YAML front matter holding the chunk metadata (doc_id, title, kind, ticker,
company, form, period, filed, latest, url); the first "# " heading becomes the section.
"""
import hashlib
from pathlib import Path

import tiktoken
import yaml

ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC = ROOT / "data" / "corpus" / "synthetic"
# Vectors of the synthetic chunks: gitignored data/index/, rebuilt in about a second on the first search.
# Never data/corpus/embeddings.npz: embed_chunks rewrites the cache it is given.
SYNTHETIC_CACHE = ROOT / "data" / "index" / "embeddings_synthetic.npz"
PIPELINE_VERSION = "synthetic-v1"
INGESTED_AT = "2026-11-22T12:00:00+00:00"     # fixed, so the chunks do not change between runs
REQUIRED = ("doc_id", "title", "kind", "ticker", "company", "form", "period", "filed", "latest", "url")
ENC = tiktoken.get_encoding("cl100k_base")    # the same tokenizer as rag.ingest.n_tokens


def sha(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


def parse(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError(f"{path.name}: no front matter")
    head, body = raw[4:].split("\n---\n", 1)
    meta = yaml.safe_load(head)
    missing = [f for f in REQUIRED if f not in meta]
    if missing:
        raise ValueError(f"{path.name}: front matter lacks {missing}")
    body = body.strip()
    section = next((ln[2:].strip() for ln in body.splitlines() if ln.startswith("# ")), meta["title"])
    text = "\n".join(ln for ln in body.splitlines() if not ln.startswith("# ")).strip()
    return {
        "chunk_id": f"{meta['doc_id']}#0", "doc_id": meta["doc_id"], "ticker": meta["ticker"],
        "company": meta["company"], "kind": meta["kind"], "form": meta["form"],
        "period": str(meta["period"]), "filed": str(meta["filed"]), "latest": bool(meta["latest"]),
        "title": meta["title"], "url": meta["url"], "format": "md", "doc_hash": sha(body),
        "section": section, "page": None, "chunk_hash": sha(text), "chunk_index": 0,
        "n_tokens": len(ENC.encode(text, disallowed_special=())), "text": text,
        "pipeline_version": PIPELINE_VERSION, "ingested_at": INGESTED_AT,
    }


def load_synthetic(folder: Path = SYNTHETIC) -> list[dict]:
    chunks = [parse(p) for p in sorted(folder.glob("*.md"))]
    ids = [c["doc_id"] for c in chunks]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate doc_id in {folder}: {ids}")
    return chunks
