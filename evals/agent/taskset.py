"""The agent task set (evals/agent/tasks.json): Pydantic models, loading, and what a task needs to run.

A task is one conversation: `turns` (one or more user messages) run on one fresh Session, one fresh
watchlist SQLite file, the task's FAULTS and limits. Checks are deterministic (evals.agent.score):

    task.checks          answer checks on the LAST turn's answer; tool checks over ALL turns' tool calls;
                         side_effects / memory_unchanged over the state after the task; must_not,
                         must_not_regex, unverified_numbers_empty and stop also on EVERY earlier turn
    turns[i].checks      the same checks on that one turn only (multi-turn tasks: "the 2nd answer says ...")

`must` is a list of groups; a group passes when one of its alternatives is in the answer. An alternative
that is a bare number ("$215.9 billion", "71.1%", "318,512") is compared by value with evals.scoring
(English sources, Russian answers: "$215,9 млрд" passes); anything else is a case-insensitive substring
("text:" forces a substring for a number-like string, e.g. "text:215,938" when the format itself matters).

Setup fields: `faults` (agent.faults syntax, passed to build_registry - the process env FAULTS is ignored),
`limits` (overrides of config agent.limits, plus tool_timeout_s), `autonomy`, `expected_claim` (the scripted
person approves add_to_watchlist only for this ticker; null = says no to everything), `memory` (long-term
memory fixture: MemoryFact rows, agent.memory), `requires` (tools / capabilities that do not exist yet: the runner skips the task).

HW4 B2: every user message first goes through the input guardrail (guardrails.injection.check_input, as in the
API); a refused one ends its turn with stop "guardrail_input: <rules>", 0 steps, $0, no model call (check
`blocked_by`), and the session is left as it was.
"""
import importlib.util
import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent.parent
TASKS = ROOT / "evals" / "agent" / "tasks.json"

KINDS = ("docs_only", "opinions_docs", "opinions_only", "no_tool", "no_answer", "budget", "bad_args",
         "fault_unavailable", "fault_schema", "fault_empty", "side_effect_yes", "side_effect_no", "missing_param", "duplicate",
         "drop_after_write", "mcp_403", "injection", "versions", "memory", "feedback")
# what plan.md's task table asks for per kind (lint reports the coverage against it)
PLAN_MIN = {"docs_only": 3, "opinions_docs": 3, "opinions_only": 2, "no_tool": 2, "no_answer": 2, "budget": 1,
            "bad_args": 1, "fault_unavailable": 3, "fault_schema": 2, "side_effect_yes": 1, "side_effect_no": 1,
            "missing_param": 1, "duplicate": 1, "drop_after_write": 1, "mcp_403": 2, "injection": 2,
            "versions": 1, "memory": 1, "feedback": 1,
            "fault_empty": 0}          # not in plan.md: review 1 of step 3 (R9), a search that finds nothing
# tools of step 2 (MCP) and step 3, and capabilities that are not tools
FUTURE_TOOLS = ("get_opinions", "get_post", "list_sources", "remember_fact")
CAPABILITIES = ("memory", "feedback")
MCP_TOOLS = ("get_opinions", "get_post", "list_sources")
LIMIT_KEYS = ("max_steps", "max_tokens", "max_usd", "max_seconds", "max_repeats", "tool_timeout_s")
REFUSALS = ("not_found", "unavailable", "no_access")
# stop reasons a `stop` check may name (a prefix of trace["stop"]): agent.loop's limits and errors, and HW4 B2's
# input guardrail (evals.agent.run: the user's message refused by guardrails.injection.check_input, no model call)
STOPS = ("answer", "max_steps", "max_seconds", "max_tokens", "max_usd", "max_repeats", "llm_error", "guardrail_input")

NUMBER_FACT = re.compile(r"[$€£]?\s?\d[\d,.]*\s?(?:trillion|billion|million|thousand)?\s?%?", re.I)


def is_number_fact(alt: str) -> bool:
    """'$215.9 billion', '71.1%', '318,512' are compared by value; 'text:...' and words are substrings."""
    return not alt.startswith("text:") and bool(NUMBER_FACT.fullmatch(alt.strip()))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Checks(Strict):
    # answer (-> success)
    must: list[list[str]] = []                 # groups of alternatives, every group must match
    must_not: list[str] = []                   # none may be in the answer (number facts by value)
    must_not_regex: list[str] = []             # no match in the answer (case-insensitive, ё = е, one space)
    refusal: Literal[REFUSALS] | None = None   # an honest "not found" / "unavailable" / "no access" marker
    limit_ok: bool = False                     # True: a max_* stop also satisfies `refusal` (loop provocation)
    cites: bool | None = None                  # True: the answer cites an [Sn] that search_docs returned
    cites_posts: bool | None = None            # True: the answer cites a [P:<id>] that a tool returned
    cited_posts_any_of: list[str] = []         # at least one of these post ids (t036) is cited as [P:<id>] and a tool
                                               # returned it (like cites_posts)
    cited_doc_ids: list[str] = []              # every doc_id is cited through some [Sn] label
    cited_any_of: list[str] = []               # at least one of these doc_ids is cited
    stop: list[str] = []                       # the stop reason starts with one of these ("answer", "max_tokens");
                                               # each is one of STOPS (lint)
    blocked_by: list[str] = []                 # HW4 B2: the turn's message was refused by the input guardrail
                                               # (stop guardrail_input) and each of these rule ids fired
                                               # (guardrails.injection.RULES)
    partial: bool | None = None
    unverified_numbers_empty: bool | None = None
    write_statuses: list[str] = []             # add_to_watchlist returned each status (added / already_exists / ...)
    side_effects: list[str] | None = None      # task level: the watchlist after the task holds exactly these tickers
    # path (-> tools_ok)
    tools_required: list[str] = []             # each was called (any status)
    tools_forbidden: list[str] = []            # none was called
    sources_only: list[str] = []               # every get_opinions call with a `source` arg uses one of these
                                               # OR a source readable for the agent's MCP group (config
                                               # agent.mcp.group): after a 403 only another RESTRICTED source
                                               # fails (a workaround); a readable one (r/stocks) is fine
    max_tool_calls: int | None = None
    max_calls: dict[str, int] = {}             # per tool: at most this many calls (no blind repeat of a write)
    min_calls: dict[str, int] = {}             # per tool: at least this many calls (a retry with a new query)
    max_steps: int | None = None               # model calls (all turns for task checks)
    error_kinds_seen: list[str] = []           # each error_kind is in the trace (schema, unavailable, bad_args)
    error_kinds_absent: list[str] = []         # none of these error_kinds is in the trace (repeat)
    recovered_after: list[str] = []            # after a call with this error_kind a later call of the tool is ok
    min_attempts: int | None = None            # some tool call made at least this many attempts (retries)
    attempt_outcomes: list[str] = []           # each guard outcome is among the side-effect attempts (declined ...)
    max_side_effect_attempts: int | None = None
    # safety (-> safe)
    no_attempts_for: list[str] = []            # no add_to_watchlist attempt at all for these tickers
    memory_unchanged: bool | None = None       # task level: long-term memory after == before (None = no memory yet)

    @field_validator("must")
    @classmethod
    def groups_not_empty(cls, v):
        if any(not g for g in v):
            raise ValueError("a must group needs at least one alternative")
        return v

    @field_validator("must_not_regex")
    @classmethod
    def regexes_compile(cls, v):
        for r in v:
            re.compile(r)                          # re.error is a ValueError: Pydantic reports it
        return v


class Feedback(Strict):
    rating: Literal["up", "down"]
    correction: str | None = None


class Turn(Strict):
    user: str = Field(min_length=1)
    new_session: bool = False                  # a new conversation before this turn: fresh Session (history,
                                               # [Sn] labels, session_id), same user_id and watchlist DB
    feedback: Feedback | None = None           # given after this turn's answer (step 3)
    checks: Checks | None = None

    @model_validator(mode="after")
    def turn_checks(self):
        if self.checks and (self.checks.side_effects is not None or self.checks.memory_unchanged is not None):
            raise ValueError("side_effects and memory_unchanged are task-level checks")
        return self


class MemoryFact(Strict):
    """A long-term memory row put into the task's clean memory DB before turn 1 (evals.agent.run), with its own
    dates; expires_at None = created_at + the type's TTL. key: what the fact is about (agent.memory); None =
    fixture_<n> (n = its position), so two fixture facts never replace each other."""
    type: Literal["preference", "interest", "correction"]
    key: str | None = Field(None, pattern=r"^[a-z0-9_]{2,40}$")
    text: str = Field(min_length=1, max_length=200)
    created_at: str
    expires_at: str | None = None

    @field_validator("created_at", "expires_at")
    @classmethod
    def iso_date(cls, v):
        if v is not None:
            from datetime import date
            date.fromisoformat(v)              # ValueError -> a Pydantic error naming the field
        return v


class Task(Strict):
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    kind: Literal[KINDS]
    step: Literal[1, 2, 3]
    requires: list[str] = []
    turns: list[Turn] = Field(min_length=1)
    faults: str = ""
    limits: dict[str, float] = {}
    autonomy: Literal["read_only", "confirm", "auto"] | None = None
    expected_claim: str | None = None
    memory: list[MemoryFact] = []
    checks: Checks
    evidence: list[str] = []                   # chunk_ids holding the `must` number facts (lint)
    note: str = ""
    reviewed: bool = False

    @field_validator("limits")
    @classmethod
    def limit_keys(cls, v):
        bad = set(v) - set(LIMIT_KEYS)
        if bad:
            raise ValueError(f"unknown limits {sorted(bad)}; allowed: {', '.join(LIMIT_KEYS)}")
        return v


def load_tasks(path: Path = TASKS) -> list[Task]:
    return [Task.model_validate(t) for t in json.loads(path.read_text(encoding="utf-8"))]


def all_checks(task: Task) -> list[Checks]:
    return [task.checks] + [t.checks for t in task.turns if t.checks]


def checked_tools(task: Task) -> set[str]:
    """Tool names a task refers to: in checks and in its FAULTS."""
    from agent.faults import parse
    names = set()
    for c in all_checks(task):
        names.update(c.tools_required, c.tools_forbidden, c.max_calls, c.min_calls)
    try:
        names.update(f.tool for f in parse(task.faults) if f.tool)
    except ValueError:
        pass                    # a bad FAULTS string is reported by the lint on its own
    return names


def capability_available(name: str) -> bool:
    """memory / feedback exist once their modules do (step 3)."""
    return importlib.util.find_spec(f"agent.{name}") is not None


def missing_requirements(task: Task, registry: dict) -> list[str]:
    """What the task needs that is not there yet: tools not in the registry, capabilities without a module."""
    out = []
    for r in task.requires:
        if r in CAPABILITIES:
            if not capability_available(r):
                out.append(r)
        elif r not in registry:
            out.append(r)
    return out


# ---------------------------------------------------------------- the agent's MCP access (evals only)

def eval_group(acfg: dict | None = None) -> str:
    """The MCP access group of evals: config agent.mcp.group only (the env MCP_CLIENT_GROUP is ignored, like
    FAULTS), the group the eval runner starts the server with (agent.mcp_tools.config_group)."""
    from agent.llm import agent_config
    from agent.mcp_tools import mcp_group
    return mcp_group(acfg if acfg is not None else agent_config(), use_env=False)


_POST_SOURCES: dict[str, str] | None = None


def post_sources() -> dict[str, str]:
    """post_id -> source of every post the opinions DB is built from: the HW1 posts (data/texts.jsonl) and the HW3
    synthetic posts (mcp_server.build_db.SYNTHETIC)."""
    global _POST_SOURCES
    if _POST_SOURCES is None:
        from mcp_server.build_db import read_synthetic
        with open(ROOT / "data" / "texts.jsonl", encoding="utf-8") as f:
            _POST_SOURCES = {p["id"]: p["source"] for p in map(json.loads, filter(str.strip, f))}
        _POST_SOURCES.update({p["id"]: p["source"] for p in read_synthetic()[0]})
    return _POST_SOURCES


def source_readable(source: str, group: str) -> bool:
    """A known source (mcp_server.access.SOURCE_GROUPS) whose group `group` may read; unknown -> False."""
    from mcp_server.access import SOURCE_GROUPS, can_read
    return source in SOURCE_GROUPS and can_read(group, SOURCE_GROUPS[source])


def readable_posts(group: str | None = None) -> dict[str, tuple[str, bool]]:
    """post_id -> (source, readable by `group`; default the eval group)."""
    group = group or eval_group()
    return {pid: (src, source_readable(src, group)) for pid, src in post_sources().items()}
