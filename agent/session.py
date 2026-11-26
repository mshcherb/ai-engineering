"""One conversation of one user: the state the tools, the guard and (step 3) memory share across turns.

    session_id     random per conversation (an eval task gets its own); part of the idempotency key
    user_id        whose watchlist / memory it is (config agent.user_id; one local user for now)
    user_turn_id   1, 2, ... - incremented once per user message (start_turn), NOT per model step or tool
                   retry: every retry inside one turn computes the same idempotency key
    user_messages  what the user wrote in this session: the ONLY place the taint check looks for a ticker
    history        the earlier turns as chat messages: per turn ONLY the user's message and the final answer
                   (a partial answer too); tool calls and tool results of past turns are dropped, so one big
                   turn ("check all documents") does not use up the token budget of every later turn.
                   recent_history() gives the newest whole turns that fit a token cap (config
                   agent.history_max_tokens); the user questions of the dropped turns go into one system
                   note (history_summary, config agent.history_summary_max_chars): short-term memory.
    past_sources   the tool results of the finished turns of THIS session, for the numbers and citation checks only
                   (agent.checks.check_answer: they hold the text of every [Sn] / [P:id] issued earlier, so a
                   label of an earlier turn stays citable and its fragment checkable): never sent to the model. A number the answer repeats from an earlier turn
                   ("repeat that figure") was seen by the model in a tool result of that turn, even after the
                   history dropped it. A new Session starts with none.
    labels         [Sn] labels of search_docs: one numbering for the whole session (assigned under a lock,
                   only for results the model actually gets: agent.search_tool.label_hits)
    post_ids       [P:<id>] posts returned by the opinion tools (filled by the MCP tools in step 2)
    memory         long-term memory (agent.memory.MemoryStore, shared by the sessions of one user; the CLI and
                   the eval runner set it): its active facts go into the system prompt every turn
                   (agent.loop.run_turn) and remember_fact writes to it; None = no long-term memory
    today          the agent's date for the tools: 'YYYY-MM-DD' or a callable returning it (the CLI's per-turn
                   clock); None = the memory clock, else agent.llm.today (config agent.today, frozen for
                   evals). agent.search_tool names the policy version in force on it (date()).

The session holds no tools and no model: agent.tools.build_registry(session) binds the tools to it and
agent.loop.run_turn(session, ...) runs one user turn on it.
"""
import json
import threading
import uuid
from dataclasses import dataclass, field


SUMMARY_HEAD = "Earlier in this conversation (those turns are no longer shown) the user asked:"
QUESTION_CHARS = 150            # one dropped question is cut to this many characters


def history_summary(questions: list[str], max_chars: int | None) -> tuple[str, int]:
    """The note about dropped turns: their user questions, oldest -> newest, each cut to QUESTION_CHARS, the
    whole note within max_chars; when they do not all fit, the NEWEST dropped questions are kept and the rest
    counted ("... and N earlier question(s)"). -> (text, number of questions listed); ("", 0) when nothing was
    dropped or max_chars is None / 0."""
    if not questions or not max_chars:
        return "", 0
    cut = []
    for q in questions:
        q = " ".join(q.split())
        cut.append(q if len(q) <= QUESTION_CHARS else q[:QUESTION_CHARS - 3] + "...")
    for start in range(len(cut)):                     # drop the oldest until the note fits
        listed = cut[start:]
        lines = [SUMMARY_HEAD] + ([f"(... and {start} earlier question(s))"] if start else []) + \
                [f"- {q}" for q in listed]
        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text, len(listed)
    return "", 0


@dataclass
class Session:
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    user_id: str = "local"
    user_turn_id: int = 0
    user_messages: list[str] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    past_sources: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    post_ids: set[str] = field(default_factory=set)
    memory: object | None = None
    today: object | None = None
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def date(self) -> str:
        """TODAY of this session (see `today` above)."""
        t = self.today
        if t is None and self.memory is not None:
            return self.memory.today()
        if t is None:
            from agent.llm import agent_config, today as agent_today
            return agent_today(agent_config())
        return t() if callable(t) else t

    # ------------------------------------------------------------ turns

    def start_turn(self, text: str) -> int:
        """A new user message: the next user_turn_id. Retries and model steps inside the turn keep it."""
        self.user_turn_id += 1
        self.user_messages.append(text)
        return self.user_turn_id

    def end_turn(self, trace: dict) -> None:
        """Keep the turn for the next turns: the user's message and the final answer (from the model, the
        partial-answer call or code), nothing of the tool calls in between."""
        self.history.append({"role": "user", "content": trace["question"]})
        answer = trace.get("answer") or ""
        if answer:
            self.history.append({"role": "assistant", "content": answer})
        self.past_sources.extend(c["result"] for c in trace.get("tool_calls", []) if c.get("result"))

    def history_window(self, max_tokens: int | None, chars_per_token: float,
                       summary_chars: int | None = None) -> tuple[list[dict], dict]:
        """The newest whole turns (user message + its answer) whose size fits max_tokens (estimated from
        characters, as the loop's forecast); older turns are dropped first. None = no cap.
        summary_chars (config agent.history_summary_max_chars; None / 0 = off): when turns were dropped, one
        system message before the kept turns names the dropped user questions (history_summary), so the model
        knows that earlier context exists. Deterministic, no LLM call; the answers are not summarized.
        -> (messages, {turns_kept, turns_dropped, summarized_turns, est_tokens}) - the second part goes to
        trace["history"]; est_tokens counts the summary too."""
        turns: list[list[dict]] = []
        for m in self.history:
            if m["role"] == "user" or not turns:
                turns.append([m])
            else:
                turns[-1].append(m)
        kept, used = [], 0.0
        for t in reversed(turns):
            size = len(json.dumps(t, ensure_ascii=False)) / chars_per_token
            if max_tokens is not None and used + size > max_tokens:
                break
            kept.insert(0, t)
            used += size
        dropped = turns[:len(turns) - len(kept)]
        messages = [m for t in kept for m in t]
        summary, summarized = history_summary([t[0]["content"] for t in dropped], summary_chars)
        if summary:
            messages.insert(0, {"role": "system", "content": summary})
            used += len(summary) / chars_per_token
        info = {"turns_kept": len(kept), "turns_dropped": len(dropped), "summarized_turns": summarized,
                "est_tokens": int(used)}
        return messages, info

    def recent_history(self, max_tokens: int | None, chars_per_token: float) -> list[dict]:
        """history_window without the counts."""
        return self.history_window(max_tokens, chars_per_token)[0]

    # ------------------------------------------------------------ sources

    def label(self, chunk_id: str) -> str:
        """[Sn] for a search hit: the same chunk keeps its label, a new chunk gets the next number (atomic)."""
        with self.lock:
            if chunk_id not in self.labels:
                self.labels[chunk_id] = f"S{len(self.labels) + 1}"
            return self.labels[chunk_id]

    def preview_labels(self, chunk_ids: list[str]) -> list[str]:
        """The labels label() would give these chunks, in order, without assigning them. Call under self.lock
        and commit with label() under the same lock, so nothing can take the numbers in between."""
        with self.lock:
            new: dict[str, str] = {}
            out = []
            for cid in chunk_ids:
                lab = self.labels.get(cid) or new.get(cid)
                if lab is None:
                    lab = new[cid] = f"S{len(self.labels) + len(new) + 1}"
                out.append(lab)
            return out

    def known_sources(self) -> set[str]:
        """Citation ids some tool returned in this session: S labels and P:<post_id>."""
        with self.lock:
            return set(self.labels.values()) | {f"P:{p}" for p in self.post_ids}
