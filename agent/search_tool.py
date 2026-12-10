"""search_docs: the HW2 hybrid search + rerank over SEC filings and the HW3 synthetic documents.

No query rewriter inside: the agent itself writes the English query and picks the filters, so the
decision what to search for is visible in the trace and costs no hidden LLM call.

The retriever (Qdrant in memory, BM25, reranker) is built once per process and shared by all sessions;
the [Sn] labels belong to the agent.session.Session of one conversation, so eval tasks do not leak into each other.
"""
import json
import logging
import re
import threading
import time
from datetime import date
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, field_validator, model_validator

from agent.session import Session
from agent.synthetic import SYNTHETIC_CACHE, load_synthetic
from agent.tools import SEARCH_FORMATS, Args, Out  # noqa: F401 - SEARCH_FORMATS re-exported
from obs import trace as obs_trace
from rag.index import CHUNK_SETS

log = logging.getLogger("agent.search_tool")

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


class VersionRef(Out):
    label: str = Field(pattern=r"^S\d+$")
    doc_id: str
    title: str
    effective: str                  # the document's period (YYYY-MM-DD)


class RuleChange(Out):
    rule: str                       # the rule title, e.g. "Gross margin"
    change: Literal["threshold", "added", "removed", "text"]
    old: str | None = None
    new: str | None = None


class VersionGroup(Out):
    """Several versions of one policy among the hits: which is in force on today's date and what changed. Facts
    only: whether a company passes the policy is left to the agent."""
    family: str
    in_force: VersionRef | None     # the latest effective date <= today; None if none is in force yet
    superseded: list[VersionRef]    # older versions already in force before, newest first
    not_yet_in_force: list[VersionRef]
    changes: list[RuleChange]       # older -> newer version (see detect_versions)
    changes_parsed: bool            # False: no parseable "## Rules" list, only the version change is known


class SearchResult(Out):
    """The output contract of search_docs; agent.loop.execute validates every result against it. The field order
    is the order of the JSON the model reads (model_dump follows it): `versions` before the long `hits` list,
    so the model sees which policy version is in force before the texts."""
    query_en: str
    filters: dict[str, str]
    versions: list[VersionGroup] | None = None     # several versions of one policy among the hits (label_hits)
    hits: list[Hit]
    note: str | None = None


# ---------------------------------------------------------------- the compact view the model may get (HW4 C5)

class CompactHit(Out):
    """A hit as the model reads it in the compact format: no doc_id, chunk_id, section, url (~385 of ~2060
    o200k tokens of a mean search result in the 3b traces); the label is how the model cites it. The hits lose
    doc_id, but versions[] (VersionGroup / VersionRef) is kept whole, its doc_id included."""
    label: str = Field(pattern=r"^S\d+$")
    ticker: str | None
    kind: str
    period: str
    title: str
    text: str
    truncated: bool


class CompactSearchResult(Out):
    """The model's copy of a SearchResult in the compact format (same field order). The trace's tool_calls keep
    the full SearchResult: the citation check, the scorer (cited_doc_ids), the LLM judge, the [Sn] labels of the
    session (chunk_id) and the partial answer all read it from there, never from the model's copy."""
    query_en: str
    filters: dict[str, str]
    versions: list[VersionGroup] | None = None
    hits: list[CompactHit]
    note: str | None = None


def compact_view(text: str) -> str:
    """meta["model_view"] of search_docs with search_format compact: the JSON text of a (validated, labelled,
    redacted) SearchResult -> the JSON text of its CompactSearchResult. A text that is not such a result (an
    error text, an unexpected shape) is returned as it is: the model then gets the full text, never less data.
    The fallback is logged as a warning (exception type only, no content), so a lost compact view is visible."""
    try:
        data = json.loads(text)
        keep = {k: data[k] for k in CompactSearchResult.model_fields if k in data}
        keep["hits"] = [{k: h[k] for k in CompactHit.model_fields if k in h} for h in data["hits"]]
        out = CompactSearchResult.model_validate(keep)
    except Exception as e:                      # noqa: BLE001 - not a search result: the full text goes on
        log.warning("compact_view: not a search result, the model gets the full text (%s)", type(e).__name__)
        return text
    return json.dumps(out.model_dump(mode="json"), ensure_ascii=False)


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


_search_slots = None


def search_slots() -> threading.BoundedSemaphore:
    """At most agent.search_parallel searches inside the shared retriever at once (per process): the local Qdrant
    and the one cross-encoder may not be thread-safe, and the tool executor has more threads than that."""
    global _search_slots
    with _lock:
        if _search_slots is None:
            from agent.llm import agent_config
            _search_slots = threading.BoundedSemaphore(int(agent_config().get("search_parallel", 2)))
        return _search_slots


def warm_up() -> None:
    """Build the index and load the reranker before the first tool call, so it does not hit the tool timeout."""
    get_retriever().search("revenue", MODE, k=1)


def timed_search(retriever, args: SearchArgs) -> list[dict]:
    """retriever.search under the search semaphore, in the calling thread (the tool executor's: search_docs is a
    plain tool function, so the wait never blocks the event loop). Spans of the current trace (obs.trace; the loop
    runs tools under copy_context, so the request's trace and tool span are current here): search.wait (the
    semaphore), then search.embed / vector / bm25 / rrf / rerank from rag.search's `timings` (starts laid end to
    end from the search start). Nothing goes into the result (SearchResult is extra=forbid)."""
    slots = search_slots()
    wall, w0 = time.time(), time.perf_counter()
    slots.acquire()
    try:
        waited = (time.perf_counter() - w0) * 1000
        obs_trace.add_span("search.wait", duration_ms=waited, start=wall)
        timings: dict = {}
        start = time.time()
        try:
            return retriever.search(args.query_en, MODE, args.filters(), args.k, timings=timings)
        finally:
            for stage, ms in timings.items():
                obs_trace.add_span(f"search.{stage}", duration_ms=ms, start=start, attrs={"mode": MODE})
                start += ms / 1000
    finally:
        slots.release()


def search_docs(args: SearchArgs) -> dict:
    """A plain dict WITHOUT [Sn] labels: the loop gives them (label_hits) only to a result the model gets, i.e.
    after an attempt that finished in time and kept the output contract. A timed-out attempt keeps running in
    its thread (agent.loop.run_tool) and must not take label numbers the model never sees."""
    retriever = get_retriever()
    hits = timed_search(retriever, args)
    out = [{"doc_id": h["doc_id"], "chunk_id": h["chunk_id"],
            "ticker": h["ticker"], "kind": h["kind"], "period": h["period"], "title": h["title"],
            "section": h["section"] or "", "url": h["url"], "text": h["text"][:TEXT_CAP],
            "truncated": len(h["text"]) > TEXT_CAP} for h in hits]
    applied = {k: ", ".join(v) if isinstance(v, list) else v for k, v in (args.filters() or {}).items()}
    note = None if out else empty_note(args)
    return {"query_en": args.query_en, "filters": applied, "hits": out, "note": note}


VERSION_ID = re.compile(r"^(?P<family>.+)_v(?P<n>\d+)$")      # POLICY_watchlist_v2 -> POLICY_watchlist, 2
RULE = re.compile(r"^\s*\d+\.\s+(?P<title>.+?)\.(?:\s+|$)(?P<body>.*)$")   # "3. Gross margin. Gross margin ... 65%."
# the title ends at the first "." followed by whitespace or the line end, so "1. Revenue above $1.5 billion. ..."
# keeps "Revenue above $1.5 billion"
RULE_REF = re.compile(r"\brules?\s+\d+(?:\s*(?:,|and|or|to)\s*\d+)*", re.I)  # "rules 2 to 4", "rule 2, 3 or 4"
NUMBER = re.compile(r"\d+(?:\.\d+)?%?")
SENTENCE_CAP = 200
TITLE_CAP = 80        # rule titles are copied from document text: capped like the sentences


def parse_rules(text: str) -> dict[str, tuple[str, str]] | None:
    """lowercased rule title -> (title capped at TITLE_CAP, rule body) of the numbered lines under "## Rules"; None
    if there are none or two rules of the text share a title (ambiguous: the text counts as unparseable rather than
    one rule silently overwriting the other)."""
    rules, inside = {}, False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "rules"
            continue
        m = RULE.match(line) if inside else None
        if m:
            title = m["title"].strip()
            if title.lower() in rules:
                return None
            rules[title.lower()] = (title[:TITLE_CAP], m["body"].strip())
    return rules or None


def numbers(body: str) -> list[str]:
    """The numbers of a rule body, without rule-number references ("rules 2 to 4")."""
    return NUMBER.findall(RULE_REF.sub("rules", body))


def rule_changes(old: str, new: str) -> list[RuleChange] | None:
    """Rule differences old -> new, in the order of the new version, then removed rules. A same-title rule counts
    only if its numbers differ ("threshold": the numbers that are only in old / only in new) or its wording differs
    beyond rule-number references ("text"), so renumbering ("rules 2 and 3" -> "rules 2 to 4") is no change.
    A rule whose numbers and wording both change is reported only as "threshold" (the wording change is not shown).
    RULE_REF normalisation also hides a change in the rule numbers a rule refers to ("rule 2" -> "rule 3" is no
    change), not only renumbering. None if either text has no parseable rules (e.g. a truncated hit)."""
    a, b = parse_rules(old), parse_rules(new)
    if not a or not b:
        return None
    cut = lambda s: s[:SENTENCE_CAP]
    out = []
    for key, (title, body) in b.items():
        if key not in a:
            out.append(RuleChange(rule=title, change="added", new=cut(body)))
            continue
        ob = a[key][1]
        na, nb = numbers(ob), numbers(body)
        if sorted(na) != sorted(nb):
            only_old = [n for n in na if n not in nb] or na
            only_new = [n for n in nb if n not in na] or nb
            out.append(RuleChange(rule=title, change="threshold", old=", ".join(only_old), new=", ".join(only_new)))
        elif RULE_REF.sub("rules", ob).lower() != RULE_REF.sub("rules", body).lower():
            out.append(RuleChange(rule=title, change="text", old=cut(ob), new=cut(body)))
    out += [RuleChange(rule=title, change="removed", old=cut(body)) for key, (title, body) in a.items()
            if key not in b]
    return out


def detect_versions(hits: list[dict], today: str) -> list[VersionGroup] | None:
    """Review 2 of step 3 (R2), structured: the labelled hits holding more than one version of the same policy
    (kind policy, doc ids <family>_v<n> of data/corpus/synthetic/; one entry per document, its first label;
    effective date = the document's period) -> one VersionGroup per family: the version in force on `today`, the
    superseded and the not yet effective ones, and the rule changes old -> new between
      - the newest superseded version -> the version in force, if both exist;
      - else the version in force -> the earliest not yet in force one, if both exist;
      - else (none in force) the two earliest not yet in force versions.
    Versions are ordered by (period, version number n), so X_v10 follows X_v9 on the same period. A hit without a
    period has no effective date: it is left out of detection (listed in no field of the group); a family with
    fewer than 2 dated versions gets no group. A truncated hit, a text without "## Rules" or with two rules of the
    same title -> changes_parsed False. No verdict about any company. None if no family has 2 versions."""
    families: dict[str, dict[str, tuple[str, int, dict]]] = {}
    for h in hits:
        m = VERSION_ID.match(h.get("doc_id") or "")
        period = str(h.get("period") or "").strip()     # stripped once, used for filtering, `today` and sorting
        if h.get("kind") == "policy" and m and period:
            families.setdefault(m["family"], {}).setdefault(h["doc_id"], (period, int(m["n"]), h))  # one label per doc
    groups = []
    for family, docs in sorted(families.items()):
        if len(docs) < 2:
            continue
        dated = sorted(docs.values(), key=lambda pnh: (pnh[0], pnh[1]))
        vs = [h for _, _, h in dated]
        valid = [h for p, _, h in dated if p <= today]
        future = [h for h in vs if h not in valid]
        cur = valid[-1] if valid else None
        old = valid[:-1][::-1]
        pair = (old[0], cur) if cur and old else (cur, future[0]) if cur else (future[0], future[1])
        texts = [h.get("text") if isinstance(h.get("text"), str) and not h.get("truncated") else "" for h in pair]
        changes = rule_changes(*texts)
        ref = lambda h: VersionRef(label=h["label"], doc_id=h["doc_id"], title=h.get("title") or "",
                                   effective=str(h.get("period") or ""))
        groups.append(VersionGroup(family=family, in_force=ref(cur) if cur else None,
                                   superseded=[ref(h) for h in old],
                                   not_yet_in_force=[ref(h) for h in future],
                                   changes=changes or [], changes_parsed=changes is not None))
    return groups or None


def label_hits(result, session: Session, check):
    """meta["finalize"] of search_docs (agent.loop.run_checked): [Sn] labels for the hits, then check(result)
    (the output contract). Under the session lock: the labels are previewed, the labelled result is checked,
    and only a result that passes commits its labels, so a schema error assigns none and two concurrent
    searches never get the same Sn. Hits of several versions of one policy get the `versions` field
    (detect_versions). A result without the expected shape goes to check() unlabelled."""
    hits = result.get("hits") if isinstance(result, dict) else None
    if not isinstance(hits, list) or not all(isinstance(h, dict) and isinstance(h.get("chunk_id"), str)
                                             for h in hits):
        return check(result)
    with session.lock:
        ids = [h["chunk_id"] for h in hits]
        labels = session.preview_labels(ids)
        labelled = [{"label": lab, **h} for lab, h in zip(labels, hits)]
        out = {**result, "hits": labelled}
        groups = detect_versions(labelled, session.date())
        if groups:
            out["versions"] = [g.model_dump(mode="json") for g in groups]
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
