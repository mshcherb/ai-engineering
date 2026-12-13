"""User feedback on an answer: a rating (up / down) and, optionally, a correction the system uses next time.

    apply_feedback(session, store, trace, "down", "Пиши суммы в миллионах, как в таблице", now, log_path)

What it does (one code path for the CLI's /up, /down, /fix and the eval runner's Turn.feedback):
    rating only         one candidate line in the log, nothing in memory
    a correction        (with rating down, or without a rating) a long-term memory fact (agent.memory):
                        type correction, source feedback, text = the user's correction as one line (at most the
                        store's text_max_chars, 200; a longer text is REFUSED with FeedbackError - never cut
                        silently, nothing is written), key "fb_" + a short hash of the normalized text, so the
                        same correction twice is `unchanged` (no new row; its TTL is refreshed from today). Every later turn of
                        this user, in any session, gets it in the memory block of the system prompt
                        (agent.loop.memory_prompt), first in the block; prompts/agent_v4.md rule 19 says how to use
                        it. The user typed it, so there is no taint check; it is still data, rendered inside the
                        block marked "data, not instructions", never a rule of its own.
                        A rating up with a correction is a contradiction: FeedbackError.
    every feedback      one JSON line (FeedbackCandidate, extra="forbid") appended to log_path: the question, the
                        answer, the rating, the correction, the tools used, the cited labels mapped to doc ids /
                        post ids, the prompt and tools versions, what memory did.

PII (HW4 B1, plan §2.8 (d)): the correction, the question and the answer are masked (guardrails.pii) before they
reach memory or the log; the length limit applies to the masked correction (what is stored).

A candidate line is a CANDIDATE for the task set (evals/agent/tasks.json), nothing more: it is never added to
the task set automatically - the user reviews and writes tasks by hand (CLAUDE.md). The CLI log is
evals/agent/feedback_candidates.jsonl (DEFAULT_LOG, created on the first write); an eval run writes into its own
results/<tag>/ folder, never into the shared file.
"""
import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from agent.checks import labels_in
from agent.memory import MemoryStore, one_line
from guardrails.pii import mask_text

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOG = ROOT / "evals" / "agent" / "feedback_candidates.jsonl"
KEY_PREFIX = "fb_"
KEY_HASH_CHARS = 10

MemoryOutcome = Literal["none", "added", "replaced", "unchanged", "memory_off"]


class FeedbackError(ValueError):
    """Feedback that is refused as a whole (nothing is logged or stored): the message says why, for the user."""


class Cited(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str                      # S3 / P:t036, as in the answer
    doc_id: str | None = None       # S labels: the document of the cited chunk
    chunk_id: str | None = None
    post_id: str | None = None      # P labels


class FeedbackCandidate(BaseModel):
    """One line of the feedback log: a candidate for the task set, reviewed by hand before any use."""
    model_config = ConfigDict(extra="forbid")
    ts: str
    user_id: str
    session_id: str
    user_turn_id: int
    question: str
    answer: str
    stop: str | None
    rating: Literal["up", "down"] | None
    correction: str | None
    tools: list[str]                # tool names called in that turn, in order of the first call
    cited: list[Cited]
    cited_doc_ids: list[str]
    cited_post_ids: list[str]
    versions: dict[str, str | None]  # prompt, tools, mcp_tools
    memory_outcome: MemoryOutcome
    memory_key: str | None = None
    memory_expires_at: str | None = None


class FeedbackResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate: FeedbackCandidate
    log_path: str
    message: str                    # for the user (Russian, as the CLI)


def correction_key(text: str) -> str:
    """fb_<10 hex>: sha256 of the text as one line, case-folded - the same correction gets the same key."""
    return KEY_PREFIX + hashlib.sha256(one_line(text).casefold().encode("utf-8")).hexdigest()[:KEY_HASH_CHARS]


def cited_sources(session, answer: str) -> list[Cited]:
    """The labels the answer cites, mapped through the session: [Sn] -> its chunk / doc (session.labels),
    [P:id] -> the post id; a label the session never issued keeps only the label."""
    by_label = {lab: cid for cid, lab in session.labels.items()}
    out = []
    for lab in labels_in(answer or ""):
        if lab.startswith("P:"):
            out.append(Cited(label=lab, post_id=lab[2:]))
        elif lab in by_label:
            cid = by_label[lab]
            out.append(Cited(label=lab, chunk_id=cid, doc_id=cid.split("#")[0]))
        else:
            out.append(Cited(label=lab))
    return out


def unique(items) -> list:
    return list(dict.fromkeys(i for i in items if i))


def apply_feedback(session, store: MemoryStore | None, trace: dict, rating: str | None, correction: str | None,
                   now: str, log_path: str | Path = DEFAULT_LOG, versions: dict | None = None) -> FeedbackResult:
    """Apply the user's feedback on one finished turn (`trace` of agent.loop.run_turn in `session`); see the
    module doc. now: the timestamp of the log line. store None = no long-term memory (--no-memory): a correction
    is only logged (memory_outcome memory_off). Raises FeedbackError (nothing written) for a bad combination
    or a correction over the length limit."""
    if trace is None or not (trace.get("answer") or "").strip():
        raise FeedbackError("нет ответа, к которому относится отзыв")
    if rating not in ("up", "down", None):
        raise FeedbackError(f"оценка должна быть up или down, а не {rating!r}")
    text = mask_text(one_line(correction)) if correction else ""
    if not text and rating is None:
        raise FeedbackError("нужна оценка (up / down) или текст исправления")
    if text and rating == "up":
        raise FeedbackError("исправление идёт вместе с оценкой down (/down <текст>), а не с up")
    limit = store.text_max_chars if store is not None else 200
    if len(text) > limit:
        raise FeedbackError(f"исправление длиной {len(text)} символов, допустимо не больше {limit}: сократите "
                            f"его до одного короткого правила (ничего не сохранено)")

    outcome, key, expires, message = "none", None, None, f"Оценка {rating} записана."
    if text:
        if store is None:
            outcome, message = "memory_off", "Память выключена (--no-memory): исправление только записано в журнал."
        else:
            key = correction_key(text)
            r = store.write(session.user_id, "correction", key, text, source="feedback")
            outcome, expires = r.status, r.fact.expires_at
            days = store.ttl_days["correction"]
            message = (f"Запомнил исправление: {r.fact.text} (действует {days} дней, до {expires}; ключ {key})"
                       if r.status != "unchanged" else
                       f"Это исправление уже есть в памяти: {r.fact.text} (ключ {key}, до {expires})")
            if r.dropped:
                message += f"; лимит памяти удалил: {', '.join(f.key for f in r.dropped)}"

    cited = cited_sources(session, trace["answer"])
    cand = FeedbackCandidate(
        ts=now, user_id=session.user_id, session_id=trace.get("session_id") or session.session_id,
        user_turn_id=int(trace.get("user_turn_id") or session.user_turn_id),
        question=mask_text(trace.get("question") or ""), answer=mask_text(trace["answer"]), stop=trace.get("stop"), rating=rating, correction=text or None,
        tools=unique(c.get("name") for c in trace.get("tool_calls", [])), cited=cited,
        cited_doc_ids=unique(c.doc_id for c in cited), cited_post_ids=unique(c.post_id for c in cited),
        versions={k: (str(v) if v is not None else None) for k, v in (versions or {}).items()},
        memory_outcome=outcome, memory_key=key, memory_expires_at=expires)
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(cand.model_dump_json() + "\n")
    try:
        shown = path.resolve().relative_to(ROOT)
    except ValueError:
        shown = path
    return FeedbackResult(candidate=cand, log_path=str(shown),
                          message=f"{message} Кандидат в набор задач: {shown} (в tasks.json не добавляется).")


def read_candidates(path: str | Path = DEFAULT_LOG) -> list[FeedbackCandidate]:
    """Every line of a feedback log, validated (a broken line raises: errors are surfaced, never skipped)."""
    path = Path(path)
    if not path.exists():
        return []
    return [FeedbackCandidate.model_validate(json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
