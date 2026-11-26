"""search_docs: the HW2 hybrid search + rerank over SEC filings and the HW3 synthetic documents.

No query rewriter inside: the agent itself writes the English query and picks the filters, so the
decision what to search for is visible in the trace and costs no hidden LLM call.

The retriever (Qdrant in memory, BM25, reranker) is built once per process and shared by all sessions;
the [Sn] labels belong to the agent.session.Session of one conversation, so eval tasks do not leak into each other.
"""
import json
import re
import threading
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, field_validator, model_validator

from agent.session import Session
from agent.synthetic import SYNTHETIC_CACHE, load_synthetic
from agent.tools import Args, Out
from rag.index import CHUNK_SETS

MODE = "hybrid+rerank"     # the best HW2 mode (REPORT_hw2.md)
TEXT_CAP = 2000            # characters of chunk text per hit: most chunks whole (p95 2121, max 2561) and every
                           # synthetic document whole; 5 hits stay under ~2.5k tokens
K_DEFAULT, K_MAX = 5, 8


# ---------------------------------------------------------------- what the corpus holds (for the schema)

@lru_cache(maxsize=1)
def corpus_values() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(tickers, kinds) present in the HW2 chunks + the synthetic documents: the schema enums follow the data."""
    tickers, kinds = set(), set()
    with CHUNK_SETS["sections"][0].open(encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            tickers.add(c["ticker"])
            kinds.add(c["kind"])
    for c in load_synthetic():
        if c["ticker"]:
            tickers.add(c["ticker"])
        kinds.add(c["kind"])
    return tuple(sorted(tickers)), tuple(sorted(kinds))


@lru_cache(maxsize=1)
def kinds_by_ticker() -> dict[str, tuple[str, ...]]:
    """ticker -> the document kinds it has (HW2 chunks + synthetic): named in the note of an empty result, so a
    wrong kind filter (e.g. kind=earnings for TSMC, whose quarterly PDFs are earnings_release /
    management_report / presentation) is fixed by the next call instead of a rewording of the query."""
    out: dict[str, set[str]] = {}
    with CHUNK_SETS["sections"][0].open(encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            out.setdefault(c["ticker"], set()).add(c["kind"])
    for c in load_synthetic():
        if c["ticker"]:
            out.setdefault(c["ticker"], set()).add(c["kind"])
    return {t: tuple(sorted(k)) for t, k in out.items()}


def empty_note(args: "SearchArgs") -> str:
    """The note of a result without hits: what to change in the next call."""
    note = "No documents matched. Try another wording, a wider period or fewer filters."
    if args.ticker and args.kind:
        kinds = kinds_by_ticker().get(args.ticker, ())
        if args.kind not in kinds:
            note += (f" {args.ticker} has no documents of kind={args.kind}; its kinds are: {', '.join(kinds)}"
                     " (or omit kind).")
    return note


TICKERS, KINDS = corpus_values()
Ticker = Annotated[Literal[TICKERS], BeforeValidator(lambda v: v.strip().upper() if isinstance(v, str) else v)]
Kind = Literal[KINDS]


class SearchArgs(Args):
    query_en: str = Field(min_length=3, max_length=300)
    ticker: Ticker | None = None
    kind: Kind | None = None
    period_from: date | None = None
    period_to: date | None = None
    k: int = Field(K_DEFAULT, ge=1, le=K_MAX)

    @field_validator("query_en")
    @classmethod
    def english(cls, v: str) -> str:
        if re.search(r"[А-Яа-яЁёІіЇїЄєҐґ]", v):
            raise ValueError("write the query in English: the documents and the search models are English")
        return v.strip()

    @model_validator(mode="after")
    def period_order(self):
        if self.period_from and self.period_to and self.period_from > self.period_to:
            raise ValueError(f"period_from {self.period_from} is after period_to {self.period_to}")
        return self

    def filters(self) -> dict | None:
        """The filter shape of rag.search.matches / rag.rewrite.Rewrite.filters."""
        f = {}
        if self.ticker:
            f["ticker"] = [self.ticker]
        if self.kind:
            f["kind"] = [self.kind]
        if self.period_from:
            f["period_from"] = self.period_from.isoformat()
        if self.period_to:
            f["period_to"] = self.period_to.isoformat()
        return f or None


class Hit(Out):
    label: str = Field(pattern=r"^S\d+$")
    doc_id: str
    chunk_id: str
    ticker: str | None
    kind: str
    period: str
    title: str
    section: str
    url: str | None
    text: str
    truncated: bool


class SearchResult(Out):
    """The output contract of search_docs; agent.loop.execute validates every result against it."""
    query_en: str
    filters: dict[str, str]
    hits: list[Hit]
    note: str | None = None


# ---------------------------------------------------------------- the shared retriever

_retriever = None
_lock = threading.Lock()


def get_retriever():
    """HW2 corpus + synthetic documents, built on the first call (~1-2 min on CPU) and kept for the process."""
    global _retriever
    with _lock:
        if _retriever is None:
            from rag.search import Retriever          # heavy imports (fastembed, qdrant) only when needed
            _retriever = Retriever(extra_chunks=load_synthetic(), extra_cache=SYNTHETIC_CACHE)
        return _retriever


def warm_up() -> None:
    """Build the index and load the reranker before the first tool call, so it does not hit the tool timeout."""
    get_retriever().search("revenue", MODE, k=1)


def search_docs(args: SearchArgs) -> dict:
    """A plain dict WITHOUT [Sn] labels: the loop gives them (label_hits) only to a result the model gets, i.e.
    after an attempt that finished in time and kept the output contract. A timed-out attempt keeps running in
    its thread (agent.loop.call_with_timeout) and must not take label numbers the model never sees."""
    hits = get_retriever().search(args.query_en, MODE, args.filters(), args.k)
    out = [{"doc_id": h["doc_id"], "chunk_id": h["chunk_id"],
            "ticker": h["ticker"], "kind": h["kind"], "period": h["period"], "title": h["title"],
            "section": h["section"] or "", "url": h["url"], "text": h["text"][:TEXT_CAP],
            "truncated": len(h["text"]) > TEXT_CAP} for h in hits]
    applied = {k: ", ".join(v) if isinstance(v, list) else v for k, v in (args.filters() or {}).items()}
    note = None if out else empty_note(args)
    return {"query_en": args.query_en, "filters": applied, "hits": out, "note": note}


VERSION_ID = re.compile(r"^(?P<family>.+)_v(?P<n>\d+)$")      # POLICY_watchlist_v2 -> POLICY_watchlist, 2


def versions_note(hits: list[dict], today: str) -> str | None:
    """Review 2 of step 3 (R2): when the labelled hits hold more than one version of the same policy (kind
    policy, doc ids <family>_v<n> of data/corpus/synthetic/, effective date = the document's period), a
    deterministic line for the result's note: every version with its label, title and effective date, which
    one is in force on `today` (the latest effective date <= today), which are superseded (or not yet in force),
    and that the answer must name both, cite both labels and say what changed. None otherwise."""
    families: dict[str, dict[str, dict]] = {}
    for h in hits:
        m = VERSION_ID.match(h.get("doc_id") or "")
        if h.get("kind") == "policy" and m:
            families.setdefault(m["family"], {}).setdefault(h["doc_id"], h)     # one label per document
    lines = []
    for family, docs in sorted(families.items()):
        if len(docs) < 2:
            continue
        vs = sorted(docs.values(), key=lambda h: (str(h.get("period") or ""), h["doc_id"]))
        listed = "; ".join(f"[{h['label']}] {h['doc_id']} \"{h['title']}\", effective {h['period']}" for h in vs)
        valid = [h for h in vs if str(h.get("period") or "") <= today]
        line = f"These results hold {len(vs)} versions of the same policy: {listed}."
        if valid:
            cur = valid[-1]
            old = [h for h in vs if h is not cur and h in valid]
            future = [h for h in vs if h not in valid]
            line += f" On today's date {today} the version in force is [{cur['label']}] ({cur['doc_id']}, effective " \
                    f"{cur['period']})"
            if old:
                line += "; superseded: " + ", ".join(f"[{h['label']}] ({h['doc_id']}, effective {h['period']})"
                                                     for h in old)
            if future:
                line += "; not yet in force: " + ", ".join(f"[{h['label']}] ({h['doc_id']}, effective "
                                                         f"{h['period']})" for h in future)
            line += f". Apply only [{cur['label']}]."
        else:
            line += f" None of them is in force yet on today's date {today}."
        line += (" The answer must name both versions, cite both labels and say what changed between them (the "
                 "rules and their thresholds).")
        lines.append(line)
    return " ".join(lines) or None


def label_hits(result, session: Session, check):
    """meta["finalize"] of search_docs (agent.loop.run_checked): [Sn] labels for the hits, then check(result)
    (the output contract). Under the session lock: the labels are previewed, the labelled result is checked,
    and only a result that passes commits its labels, so a schema error assigns none and two concurrent
    searches never get the same Sn. Hits of several versions of one policy add versions_note to the note. A result without the expected shape goes to check() unlabelled."""
    hits = result.get("hits") if isinstance(result, dict) else None
    if not isinstance(hits, list) or not all(isinstance(h, dict) and isinstance(h.get("chunk_id"), str)
                                             for h in hits):
        return check(result)
    with session.lock:
        ids = [h["chunk_id"] for h in hits]
        labels = session.preview_labels(ids)
        labelled = [{"label": lab, **h} for lab, h in zip(labels, hits)]
        extra = versions_note(labelled, session.date())
        out = {**result, "hits": labelled}
        if extra:
            out["note"] = f"{result['note']} {extra}" if result.get("note") else extra
        checked = check(out)
        for cid in ids:
            session.label(cid)
        return checked


def brief_hits(result: dict, chars: int) -> list[str]:
    """One line per hit for a partial answer: label, ticker, kind, period, title, section, then `chars` of text."""
    lines = []
    for h in result.get("hits", []):
        head = f"[{h['label']}] {h['ticker'] or '-'} {h['kind']} {h['period']}: {h['title']}"
        if h.get("section"):
            head += f" / {h['section']}"
        text = " ".join(h["text"].split())[:chars] if chars > 0 else ""
        lines.append(f"{head}: {text}" if text else head)
    return lines or [f"no hits for {result.get('query_en')!r}"]
