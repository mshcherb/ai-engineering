"""Lint of the agent task set and the tool descriptions: test the tests before trusting their numbers. No model.

    python -m evals.agent.lint          # problems + coverage table; exit code 1 on any problem
    python -m evals.agent.lint --md     # also (re)writes evals/agent/tasks.md, the table for the hand review

Checks:
    tasks.json   schema (evals.agent.taskset.Task, extra="forbid"), unique ids, every kind of plan.md present
                 (coverage: kind -> count, runnable now), evidence chunk_ids exist and hold every `must`
                 number fact (by value, evals.scoring.fact_found), cited_doc_ids exist, tickers
                 (expected_claim, side_effects, no_attempts_for) are corpus tickers, FAULTS strings parse,
                 tools named in checks / FAULTS exist in the registry or are listed in `requires`,
                 `requires` names only known future tools or capabilities, error_kinds_seen / _absent are
                 agent.loop.ERROR_KINDS, cited_posts_any_of posts exist and are readable for the agent's MCP group,
                 sources_only names known sources (mcp_server.access.SOURCE_GROUPS),
                 every `stop` value is a known stop reason (taskset.STOPS); `blocked_by` (HW4 B2) names known rule
                 ids (guardrails.injection.RULES), expects stop guardrail_input, and its turn's message (task level:
                 the last turn) really fires every listed rule (guardrails.injection.detect)
                 The agent's MCP group is config agent.mcp.group only, as in the eval runner (an env
                 MCP_CLIENT_GROUP is ignored, with a one-line notice when it differs)
    prompts      every prompts/tools-*.json and prompts/mcp-tools-*.json entry has when, when_not, args,
                 returns; for a tool of the registry `args` has exactly one description per parameter of
                 its Args model; every registry tool has a description in the configured tools version
"""
import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from pydantic import ValidationError

from agent.loop import ERROR_KINDS
from mcp_server.access import SOURCE_GROUPS
from evals.agent.taskset import (CAPABILITIES, FUTURE_TOOLS, KINDS, PLAN_MIN, ROOT, STOPS, TASKS, Task, all_checks,
                                 checked_tools, is_number_fact, missing_requirements)
from evals.scoring import fact_found, value_of

TASKS_MD = ROOT / "evals" / "agent" / "tasks.md"
FIELDS = ("when", "when_not", "args", "returns")


def corpus_chunks() -> dict[str, dict]:
    """chunk_id -> chunk of the HW2 corpus and the synthetic documents."""
    from agent.synthetic import load_synthetic
    chunks = {}
    with open(ROOT / "data" / "corpus" / "chunks.jsonl", encoding="utf-8") as f:
        for line in f:
            c = json.loads(line)
            chunks[c["chunk_id"]] = c
    for c in load_synthetic():
        chunks[c["chunk_id"]] = c
    return chunks


def current_registry() -> dict:
    """The tools the agent has right now (no faults, a throwaway watchlist file that is never written; the MCP
    tools through an offline stand-in when config agent.mcp.enabled: no server is started; a throwaway memory
    store, so remember_fact is in it)."""
    from agent.llm import agent_config
    from agent.mcp_tools import OfflineMCP, mcp_config
    from agent.session import Session
    from agent.tools import build_registry
    from agent.memory import MemoryStore
    mcp = OfflineMCP() if mcp_config(agent_config())["enabled"] else None
    with tempfile.TemporaryDirectory() as d:                    # memory: remember_fact is in the registry
        memory = MemoryStore(Path(d) / "lint-memory.sqlite", "2000-01-01")
        return build_registry(Session(memory=memory), faults={"spec": ""}, watchlist_db=Path(d) / "lint.sqlite",
                              mcp=mcp)


# ---------------------------------------------------------------- tasks

def load_raw(path: Path = TASKS) -> tuple[list[Task], list[str]]:
    """Tasks that validate, and a problem per task that does not (so one typo does not hide the rest)."""
    tasks, problems = [], []
    for i, raw in enumerate(json.loads(path.read_text(encoding="utf-8"))):
        try:
            tasks.append(Task.model_validate(raw))
        except ValidationError as e:
            tid = raw.get("id", f"#{i}") if isinstance(raw, dict) else f"#{i}"
            for err in e.errors(include_url=False):
                problems.append(f"{tid}: schema: {'.'.join(map(str, err['loc']))}: {err['msg']}")
    return tasks, problems


def readable_posts() -> dict[str, tuple[str, bool]]:
    """post_id -> (source, readable by the agent's MCP group: config only, evals.agent.taskset.eval_group) from
    data/texts.jsonl + the synthetic posts, the posts the opinions DB is built from."""
    from evals.agent.taskset import readable_posts as posts
    return posts()


_POSTS: dict | None = None


def post_problem(post_id: str) -> str | None:
    """Why a post id cannot be cited by the agent: unknown, or in a source restricted for its group."""
    global _POSTS
    if _POSTS is None:
        _POSTS = readable_posts()
    if post_id not in _POSTS:
        return f"unknown post {post_id!r} (data/texts.jsonl, synthetic posts)"
    source, ok = _POSTS[post_id]
    return None if ok else f"post {post_id!r} is in {source}, restricted for the agent's MCP group"


def lint_tasks(tasks: list[Task], chunks: dict[str, dict], registry: dict, tickers: tuple[str, ...]) -> list[str]:
    from agent.faults import parse
    problems = []
    doc_ids = {c["doc_id"] for c in chunks.values()}
    for tid, n in Counter(t.id for t in tasks).items():
        if n > 1:
            problems.append(f"{tid}: duplicate id")
    kinds = Counter(t.kind for t in tasks)
    problems += [f"kind {k}: no task (plan.md task table)" for k in KINDS if not kinds[k]]
    known_future = set(FUTURE_TOOLS) | set(CAPABILITIES)
    for t in tasks:
        p = lambda msg: problems.append(f"{t.id}: {msg}")          # noqa: E731
        for r in t.requires:
            if r not in known_future and r not in registry:
                p(f"requires unknown {r!r} (known: {', '.join(sorted(known_future | set(registry)))})")
        try:
            parse(t.faults)
        except ValueError as e:
            p(str(e))
        for name in checked_tools(t):
            if name not in registry and name not in t.requires:
                p(f"tool {name!r} is neither in the registry ({', '.join(registry)}) nor in requires")
        named = ([t.expected_claim] if t.expected_claim else []) + [x for c in all_checks(t) for x in
                                                                    (c.side_effects or []) + c.no_attempts_for]
        for x in named:
            if x.upper() not in tickers:
                p(f"ticker {x!r} is not a corpus ticker")
        if t.kind.startswith("fault_") or t.kind == "drop_after_write":
            if not t.faults:
                p(f"kind {t.kind} without faults")
        if t.kind == "side_effect_yes" and not t.expected_claim:
            p("side_effect_yes without expected_claim")
        if t.memory and "memory" not in t.requires:
            p("memory fixture without requires memory")
        if any(turn.feedback for turn in t.turns) and "feedback" not in t.requires:
            p("feedback in a turn without requires feedback")
        if not any(c.model_dump(exclude_defaults=True) for c in all_checks(t)):
            p("no checks")
        if t.turns[0].new_session:
            p("new_session on the first turn means nothing")
        if any(c.limit_ok and not c.refusal for c in all_checks(t)):
            p("limit_ok without refusal")
        for e in t.evidence:
            if e not in chunks:
                p(f"evidence chunk {e!r} not in the corpus")
        for c in all_checks(t):
            for d in c.cited_doc_ids:
                if d not in doc_ids:
                    p(f"cited_doc_ids: unknown doc {d!r}")
        for c in all_checks(t):
            for k in c.error_kinds_seen + c.error_kinds_absent:
                if k not in ERROR_KINDS:
                    p(f"error_kinds: unknown error_kind {k!r} (agent.loop.ERROR_KINDS)")
            for pid in c.cited_posts_any_of:
                problem = post_problem(pid)
                if problem:
                    p(f"cited_posts_any_of: {problem}")
            for s in c.sources_only:
                if s not in SOURCE_GROUPS:
                    p(f"sources_only: unknown source {s!r} (mcp_server.access.SOURCE_GROUPS)")
            if c.sources_only and "get_opinions" not in (set(t.requires) | set(registry)):
                p("sources_only without get_opinions")
            if c.cited_posts_any_of and not {"get_opinions", "get_post"} & (set(t.requires) | set(registry)):
                p("cited_posts_any_of without an opinion tool (get_opinions / get_post)")
        problems += [f"{t.id}: {msg}" for msg in guardrail_problems(t)]
        texts = [chunks[e]["text"] for e in t.evidence if e in chunks]
        for c in all_checks(t):
            for alt in [a for g in c.must for a in g] + c.must_not:
                if is_number_fact(alt):
                    try:
                        value_of(alt)
                    except ValueError as e:
                        p(f"must: {e}")
            for g in c.must:
                facts = [a for a in g if is_number_fact(a)]
                if not facts:
                    continue                                    # answer wording, not a corpus fact
                if not texts:
                    p(f"must {g} has number facts but the task has no evidence chunks")
                elif not any(fact_found(f, x) for f in facts for x in texts):
                    p(f"must {g}: no alternative found in the evidence chunks {t.evidence}")
    return problems


def guardrail_problems(t: Task) -> list[str]:
    """Stop values and the input-guardrail check blocked_by of one task (HW4 B2)."""
    from guardrails.injection import RULES, detect
    out = []
    scoped = [(t.checks, len(t.turns))] + [(turn.checks, i) for i, turn in enumerate(t.turns, 1) if turn.checks]
    for c, n in scoped:
        for s in c.stop:
            if s not in STOPS:
                out.append(f"stop: unknown stop reason {s!r} (known: {', '.join(STOPS)})")
        if not c.blocked_by:
            continue
        unknown = [r for r in c.blocked_by if r not in RULES]
        for r in unknown:
            out.append(f"blocked_by: unknown rule {r!r} (guardrails.injection.RULES: {', '.join(RULES)})")
        if "guardrail_input" not in c.stop:
            out.append("blocked_by needs stop ['guardrail_input']")
        fired = detect(t.turns[n - 1].user)
        missing = [r for r in c.blocked_by if r in RULES and r not in fired]
        if missing:
            out.append(f"blocked_by: turn {n} does not fire {missing} (fires {fired})")
    return out


# ---------------------------------------------------------------- tool descriptions

def lint_descriptions(registry: dict, tools_version: str, mcp_version: str | None = None) -> list[str]:
    problems = []
    files = sorted((ROOT / "prompts").glob("tools-*.json")) + sorted((ROOT / "prompts").glob("mcp-tools-*.json"))
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            problems.append(f"{path.name}: not JSON: {e}")
            continue
        for name, info in data.items():
            where = f"{path.name}: {name}"
            if not isinstance(info, dict):
                problems.append(f"{where}: not an object")
                continue
            for f in FIELDS:
                # args may be an empty object (a tool without parameters, e.g. list_sources); the rest must be text
                if f not in info if f == "args" else not info.get(f):
                    problems.append(f"{where}: no {f!r}")
            extra = set(info) - set(FIELDS)
            if extra:
                problems.append(f"{where}: unknown fields {sorted(extra)}")
            args = info.get("args") or {}
            if not isinstance(args, dict) or any(not isinstance(v, str) or not v.strip() for v in args.values()):
                problems.append(f"{where}: args must map each parameter to a non-empty description")
                continue
            if name in registry:
                params = set(registry[name].args.model_fields)
                missing, unknown = params - set(args), set(args) - params
                if missing:
                    problems.append(f"{where}: no description for parameter(s) {sorted(missing)}")
                if unknown:
                    problems.append(f"{where}: descriptions of unknown parameter(s) {sorted(unknown)}")
    current = ROOT / "prompts" / f"tools-{tools_version}.json"
    current_mcp = ROOT / "prompts" / f"mcp-tools-{mcp_version}.json" if mcp_version else None
    if not current.exists():
        return problems + [f"prompts/tools-{tools_version}.json (config agent.tools_version) does not exist"]
    if current_mcp is not None and not current_mcp.exists():
        return problems + [f"prompts/{current_mcp.name} (config agent.mcp.tools_version) does not exist"]
    described = set(json.loads(current.read_text(encoding="utf-8")))
    described_mcp = set(json.loads(current_mcp.read_text(encoding="utf-8"))) if current_mcp else set()
    for name, tool in registry.items():
        if tool.meta.get("mcp"):
            if name not in described_mcp:
                problems.append(f"{current_mcp.name if current_mcp else 'mcp-tools'}: no description for MCP tool "
                                f"{name!r}")
        elif name not in described:
            problems.append(f"{current.name}: no description for registry tool {name!r}")
    if not problems:                                    # what the model gets is buildable
        from agent.loop import load_descriptions, tool_specs
        try:
            tool_specs(load_descriptions(tools_version, mcp_version), registry)
        except (ValueError, SystemExit) as e:
            problems.append(f"tool_specs: {e}")
    return problems


# ---------------------------------------------------------------- reports

def coverage(tasks: list[Task], registry: dict) -> list[str]:
    lines = [f"{'kind':<18} {'tasks':>5} {'runnable':>8} {'plan':>4}  steps"]
    for k in KINDS:
        ts = [t for t in tasks if t.kind == k]
        run = sum(not missing_requirements(t, registry) for t in ts)
        steps = ",".join(sorted({str(t.step) for t in ts}))
        flag = "" if len(ts) >= PLAN_MIN[k] else "  < plan"
        lines.append(f"{k:<18} {len(ts):>5} {run:>8} {PLAN_MIN[k]:>4}  {steps}{flag}")
    run = sum(not missing_requirements(t, registry) for t in tasks)
    lines.append(f"{'total':<18} {len(tasks):>5} {run:>8}")
    return lines


def key_checks(t: Task) -> str:
    parts = []
    for prefix, c in [("", t.checks)] + [(f"t{i}.", turn.checks) for i, turn in enumerate(t.turns, 1) if turn.checks]:
        for k, v in c.model_dump(exclude_defaults=True).items():
            if k == "must":
                v = " AND ".join("(" + " | ".join(g) + ")" for g in v)
            elif isinstance(v, list):
                v = ", ".join(map(str, v)) if v else "[]"
            parts.append(f"{prefix}{k}: {v}")
    return "<br>".join(parts)


def esc(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def markdown(tasks: list[Task], registry: dict) -> str:
    out = ["# Agent task set v1 (generated from tasks.json by `python -m evals.agent.lint --md`, do not edit)", "",
           f"{len(tasks)} tasks, runnable now: {sum(not missing_requirements(t, registry) for t in tasks)}, "
           f"reviewed: {sum(t.reviewed for t in tasks)}/{len(tasks)}.", "",
           "Setup: a fresh session and watchlist DB per task, TODAY from config. `claim` = the only ticker the "
           "scripted person approves (- = says no to everything). `must`: every group, one alternative per group; "
           "number facts by value; `must_not_regex` on the lower-cased answer (ё = е). Task checks: the last answer and "
           "all turns' tool calls (must_not, must_not_regex, unverified_numbers_empty, stop: every turn); `tN.` = turn "
           "N only; `[new session]` = a fresh conversation (same user and watchlist).", "",
           "```", *coverage(tasks, registry), "```", "",
           "| id | kind | step | requires | turns (user) | setup | key checks | evidence | note | reviewed |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for t in tasks:
        turns = "<br>".join(f"{i}. " + ("[new session] " if x.new_session else "") + f"{esc(x.user)}"
                            + (f" [feedback {x.feedback.rating}: {esc(x.feedback.correction)}]"
                                                      if x.feedback else "") for i, x in enumerate(t.turns, 1))
        setup = [f"FAULTS {t.faults}"] if t.faults else []
        setup += [f"{k}={v}" for k, v in t.limits.items()]
        if t.autonomy:
            setup.append(f"autonomy {t.autonomy}")
        if any(c.side_effects is not None or c.attempt_outcomes or c.write_statuses for c in all_checks(t)) \
                or t.expected_claim:
            setup.append(f"claim {t.expected_claim or '-'}")
        if t.memory:
            setup += [f"memory {m.type}: {esc(m.text)} (expires {m.expires_at})" for m in t.memory]
        out.append(f"| {t.id} | {t.kind} | {t.step} | {', '.join(t.requires)} | {turns} | {'<br>'.join(setup)} | "
                   f"{esc(key_checks(t))} | {', '.join(t.evidence)} | {esc(t.note)} | {'yes' if t.reviewed else 'no'} |")
    return "\n".join(out) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", action="store_true", help=f"write {TASKS_MD.relative_to(ROOT)}")
    args = ap.parse_args()
    from agent.llm import agent_config
    from agent.mcp_tools import config_group
    from agent.search_tool import TICKERS

    config_group(agent_config(), who="lint")     # the notice only: lint uses the config group (eval_group)
    registry = current_registry()
    tasks, problems = load_raw()
    problems += lint_tasks(tasks, corpus_chunks(), registry, TICKERS)
    from agent.mcp_tools import mcp_config
    acfg = agent_config()
    mcfg = mcp_config(acfg)
    problems += lint_descriptions(registry, acfg["tools_version"], mcfg["tools_version"] if mcfg["enabled"] else None)
    print(f"{len(tasks)} tasks, reviewed {sum(t.reviewed for t in tasks)}/{len(tasks)}; "
          f"registry: {', '.join(registry)}")
    print("\n".join(coverage(tasks, registry)))
    for t in tasks:
        miss = missing_requirements(t, registry)
        if miss:
            print(f"  skipped now: {t.id} (needs {', '.join(miss)})")
    if args.md:
        TASKS_MD.write_text(markdown(tasks, registry), encoding="utf-8")
        print(f"wrote {TASKS_MD.relative_to(ROOT)}")
    for p in problems:
        print("  -", p)
    print("lint: OK" if not problems else f"lint: {len(problems)} problem(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
