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
                   agent.history_max_tokens). Until short-term memory (step 3) this is the whole memory.
    past_sources   the tool results of the finished turns of THIS session, for the unverified_numbers check only
                   (agent.checks): never sent to the model. A number the answer repeats from an earlier turn
                   ("repeat that figure") was seen by the model in a tool result of that turn, even after the
                   history dropped it. A new Session starts with none.
    labels         [Sn] labels of search_docs: one numbering for the whole session (assigned under a lock,
                   only for results the model actually gets: agent.search_tool.label_hits)
    post_ids       [P:<id>] posts returned by the opinion tools (filled by the MCP tools in step 2)
    memory         long-term memory store (step 3); None until then

The session holds no tools and no model: agent.tools.build_registry(session) binds the tools to it and
agent.loop.run_turn(session, ...) runs one user turn on it.
"""
import json
import threading
import uuid
from dataclasses import dataclass, field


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
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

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

    def history_window(self, max_tokens: int | None, chars_per_token: float) -> tuple[list[dict], dict]:
        """The newest whole turns (user message + its answer) whose size fits max_tokens (estimated from
        characters, as the loop's forecast); older turns are dropped first. None = no cap.
        -> (messages, {turns_kept, turns_dropped, est_tokens}) - the second part goes to trace["history"]."""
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
        info = {"turns_kept": len(kept), "turns_dropped": len(turns) - len(kept), "est_tokens": int(used)}
        return [m for t in kept for m in t], info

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
