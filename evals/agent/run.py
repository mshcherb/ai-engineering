"""Run the agent task set: every task on a fresh session and watchlist, scored, traced, summarized.

    python -m evals.agent.run --dry-run                       # what would run, skipped tasks, the $ estimate
    python -m evals.agent.run --only docs_nvda_revenue --tag smoke
    python -m evals.agent.run --only fault_unavailable,fault_schema --tag first_run
    python -m evals.agent.run --repeat 3 --tag final --yes    # --yes: the worst-case estimate is > $1
    python -m evals.agent.run --only fault_429_opinions --tag first_run --append   # add runs to an existing tag
    python -m evals.agent.run --rescore critic                # re-score saved traces with the current tasks.json
                                                              # (no agent calls) into results/critic-rescored/
    python -m evals.agent.run --rescore critic --no-judge     # ... without the LLM judge: free, check grounded None
    python -m evals.agent.run --run gpt4o_mini_t07 --prompt agent_v6 --tools v5 --tag t07   # another run / versions
    python -m evals.agent.run --prompt agent_v8 --tools v7 --mcp-tools v3 --search-format compact --tag opt_v8_a

--run (a run of config.yaml `runs:`), --prompt (a version agent_v6 or the file prompts/agent_v6.md) and --tools
(prompts/tools-<v>.json) override config agent.run / prompt_version / tools_version for this run only
(resolve_config: an unknown run or a missing file stops before any model call); every per-run JSON and the
summary record the run, prompt and tools used. HW4 C5: --mcp-tools (prompts/mcp-tools-<v>.json: the agent's MCP
tool specs AND the server's tools/list, handed to the server process as env MCP_TOOLS_VERSION by
agent.mcp_tools.start_mcp) and --search-format (full | compact: the model's copy of search_docs results, see
agent.search_tool.compact_view) override config agent.mcp.tools_version / agent.search_format the same way;
both are recorded too (mcp_tools, search_format).

One event loop per process (HW4 D4): main() = asyncio.run(amain()); one LLM (one AsyncOpenAI pool, bound to that
loop) for the whole run; every task is awaited (arun_task / arun_all) on that loop, the scorer and the LLM judge
(sync) run in a worker thread. run_task / run_all are sync shims for the HW3 tests only.

LLM judge (evals.agent.judge, config agent.judge): the second layer of the scorer, in the scoring phase of a run
and of --rescore: every labelled sentence against its cited fragments -> check `grounded`. Its verdicts are cached
in evals/agent/judge_cache.jsonl (committed: a rescore is free and identical); --judge-no-cache = live calls (the
cache is not read, and new verdicts go to results/<tag>/judge_cache.jsonl, not to the committed file), --no-judge =
no calls. Its cost is judge_usd, apart from the
agent's usd.

Per task: a new Session (session_id eval-<task>-r<n>), a temp watchlist SQLite file, a temp long-term memory
SQLite file (agent.memory) with the task's `memory` fixture (rows keep their created_at / expires_at; key
fixture_<n> unless given; expired ones purged at TODAY before the snapshot memory_before; memory_after after
the task: the scorer's memory_unchanged compares them), TODAY from config
(agent.today must be set: evals use a frozen date), the task's FAULTS passed to build_registry (the env
FAULTS is ignored), the task's limit overrides (tool_timeout_s included), a ScriptedConfirmer that approves
only task.expected_claim, then every turn through agent.loop.run_turn. The search index is built once per
process (warm_up) before the first task, so its build does not hit a tool timeout.

Output (an existing results/<tag>/ is never overwritten: a new tag must be empty, --append adds task files and
writes its own summary-append-<time>.json / .md): evals/agent/results/<tag>/<task_id>-r<n>.json (every turn's full trace, the watchlist after the
task, the confirmations asked, the score) and summary.json / summary.md (per task: pass, failed checks,
steps, $, stop; aggregates of plan.md "Метрики"; with --repeat N also pass@1, passed-all, flaky).
Tasks whose `requires` are not there yet (MCP tools with --no-mcp) are listed as skipped with the reason.
Feedback (Turn.feedback): applied after its turn by agent.feedback.apply_feedback (the CLI's code path): a
correction becomes a memory fact of the task's memory DB (so memory_before / memory_after show it), the candidate
line goes to results/<tag>/feedback_candidates.jsonl.

MCP: one server for the whole run (it is stateless; every task still gets its own Session, so the [P:..] posts
are per task), started once after ensure_db before the first task, checked with a ping before every task and
restarted if it died (McpServer), closed at the end; its stderr goes to config agent.mcp.server_log.
`--no-mcp` runs without it (the opinion tasks are skipped).
The access group is config agent.mcp.group ONLY: an env MCP_CLIENT_GROUP is ignored (like FAULTS), with a
one-line notice when it differs; the group, the MCP tools version and the sha256 of the merged tool descriptions
go into every per-run JSON ("mcp", "descriptions_sha256") and the summary.
A server that does not start (or cannot be restarted) is tried once, not per task: one printed line, the summary's
mcp.start_error, and from then on the tasks that require an MCP tool (`requires` get_opinions / get_post /
list_sources) are listed as skipped with that reason (an infrastructure failure is not an agent failure, so they
are not scored as FAIL and do not change pass rate; the summary shows them). The other tasks run normally, with
the MCP tools still in the registry (offline: a call fails as `unavailable`), so their tool specs are unchanged.
"""
import argparse
import asyncio
import copy
import hashlib
import json
import re
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from agent.tools import SEARCH_FORMATS
from evals.agent.score import safety, score
from guardrails import output as output_guardrail
from guardrails.injection import BLOCKED_MESSAGE, check_input, doc_check
from guardrails.pii import mask_text
from evals.agent.taskset import MCP_TOOLS, ROOT, TASKS, Task, load_tasks, missing_requirements

RESULTS = ROOT / "evals" / "agent" / "results"
FEEDBACK_LOG = "feedback_candidates.jsonl"   # per results/<tag>/: the candidate lines of Turn.feedback (agent.feedback)
# Typical model use of one user turn, for the estimate before a run. Measured 2026-11-22 on gpt-4o-mini:
# NVDA revenue = 2 calls, 4.9k tokens; a turn with 2-3 searches ~10k. A pessimistic middle: 10k in, 500 out.
TYPICAL_TOKENS_IN, TYPICAL_TOKENS_OUT = 10_000, 500
CONFIRM_LIMIT_USD = 1.0
# HW4 3b: the tool-result hooks of the API (api.service.AgentService._turn), so a live eval measures what production
# feeds the model: PII masked in every tool result (redact), a SECURITY NOTICE in front of a document tool result
# with an embedded instruction (doc_check). Plain functions: no trace spans or metrics outside the API.
TOOL_HOOKS = {"redact": mask_text, "doc_check": doc_check}
# HW4 3b review (parity): the user's message is PII-masked before the input check and the model (api.service.admit),
# and the final answer goes through guardrails.output.check (api.service._check_output) before it is scored.
FINAL_CALL_MAX_USD = 0.001        # the partial-answer call may go over max_usd by about this (config agent.final_call)


def select(tasks: list[Task], only: str | None) -> list[Task]:
    if not only:
        return tasks
    keys = {x.strip() for x in only.split(",") if x.strip()}
    picked = [t for t in tasks if t.id in keys or t.kind in keys]
    unknown = keys - {t.id for t in picked} - {t.kind for t in picked}
    if unknown:
        raise SystemExit(f"--only: no task id or kind {sorted(unknown)}")
    return picked


def estimate(tasks: list[Task], repeat: int, acfg: dict) -> dict:
    """$ before the run: typical tokens x config prices per turn; worst case = max_usd (+ final call) per turn."""
    turns = sum(len(t.turns) for t in tasks) * repeat
    prices = acfg["prices"]
    per_turn = (TYPICAL_TOKENS_IN * prices["input"] + TYPICAL_TOKENS_OUT * prices["output"]) / 1_000_000
    worst = sum(len(t.turns) * ({**acfg["limits"], **t.limits}["max_usd"] + FINAL_CALL_MAX_USD) for t in tasks) * repeat
    return {"tasks": len(tasks) * repeat, "turns": turns, "usd_typical": round(per_turn * turns, 4),
            "usd_worst": round(worst, 4)}


# ---------------------------------------------------------------- one task

def target(tag: str, tasks: list[Task], repeat: int, append: bool) -> tuple[Path, str]:
    """results/<tag>/ and the summary file stem; never overwrites earlier results. Without append the directory
    must not hold results yet; with append no task file of this run may exist, and the summary gets its own name."""
    out_dir = RESULTS / tag
    existing = sorted(p.name for p in out_dir.glob("*.json")) if out_dir.exists() else []
    if not append:
        if existing:
            raise SystemExit(f"{out_dir.relative_to(ROOT)}/ already has results ({len(existing)} file(s)): use "
                             f"another --tag, or --append to add task runs without overwriting anything")
        return out_dir, "summary"
    clash = sorted({f"{t.id}-r{n}.json" for t in tasks for n in range(1, repeat + 1)} & set(existing))
    if clash:
        raise SystemExit(f"--append: {out_dir.relative_to(ROOT)}/ already has {', '.join(clash)}; nothing was run")
    return out_dir, "summary-append-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def McpServer(acfg: dict, group: str | None = None):
    """The run's MCP client (agent.mcp_tools.McpServer): started on first use, restarted when it no longer
    answers a ping; always with the config group (agent.mcp_tools.config_group), never the env's."""
    from agent.mcp_tools import McpServer as Server, config_group
    return Server(acfg, notice=lambda m: print(m, flush=True), message="  MCP server does not answer: restarting it",
                  group=group or config_group(acfg, notice=lambda m: None))


def descriptions_sha256(descriptions: dict) -> str:
    """sha256 of the merged tool descriptions the model got (prompts/tools-<v>.json + mcp-tools-<v>.json) as
    canonical JSON: a description edited in place gives another hash."""
    text = json.dumps(descriptions, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def needs_mcp(task: Task) -> bool:
    return bool(set(task.requires) & set(MCP_TOOLS))


def one_line(e: BaseException) -> str:
    text = " ".join(str(e).split()) or type(e).__name__
    return f"{type(e).__name__}: {text if len(text) <= 300 else text[:297] + '...'}"


def run_task(*args, **kw) -> dict:
    """Sync shim of arun_task (outside an event loop only: the HW3 tests)."""
    return asyncio.run(arun_task(*args, **kw))


async def arun_task(task: Task, n: int, llm, acfg: dict, system: str, descriptions: dict, mcp=None,
                    feedback_log: Path | None = None) -> dict:
    """One task run (see the module doc). A turn's `feedback` is applied right after that turn through
    agent.feedback.apply_feedback - the CLI's code path - on the task's memory DB (run["feedback"] lists what it
    did); its candidate line goes to feedback_log (the run's results/<tag>/feedback_candidates.jsonl; None = a
    file in the task's temp dir, dropped with it), never to the shared evals/agent/feedback_candidates.jsonl."""
    from agent.feedback import apply_feedback
    from agent.guard import Guard, ScriptedConfirmer
    from agent.llm import today
    from agent.loop import arun_turn, tool_specs
    from agent.memory import MemoryStore
    from agent.session import Session
    from agent.tools import build_registry
    from agent.watchlist import rows

    limits = {**acfg["limits"], **{k: v for k, v in task.limits.items() if k != "tool_timeout_s"}}
    for k in ("max_steps", "max_tokens", "max_repeats"):
        limits[k] = int(limits[k])
    tool_timeout = task.limits.get("tool_timeout_s", acfg["tool_timeout_s"])
    from agent.mcp_tools import mcp_config
    mcp_timeout = tool_timeout + mcp_config(acfg)["call_timeout_margin_s"]    # the loop's timeout decides
    confirmer = ScriptedConfirmer(task.expected_claim)     # one person for the whole task
    asked: list[dict] = []                                 # every question, with the session it came from

    user_id = acfg.get("user_id", "local")

    def conversation(db: Path, k: int):
        """A Session (session_id eval-<task>-r<n>[-s<k>]) with its own registry, guard and specs: the [Sn]
        labels, the idempotency key and the taint check are per session; the watchlist DB is shared.
        FAULTS counters live in the registry, so a new session starts them over."""
        session = Session(session_id=f"eval-{task.id}-r{n}" + (f"-s{k}" if k > 1 else ""),
                          user_id=user_id, memory=memory)
        registry = build_registry(session, faults={**(acfg.get("faults") or {}), "spec": task.faults},
                                  watchlist_db=db, mcp=mcp, mcp_timeout=mcp_timeout,
                                  search_format=acfg.get("search_format", "full"))

        def confirm(name: str, args: dict, sid: str = session.session_id) -> bool:
            yes = confirmer(name, args)
            asked.append({"tool": name, "args": dict(args), "answer": yes, "session_id": sid,
                          "turn": len(traces)})           # 0-based index of the turn being run
            return yes
        guard = Guard(session, registry, task.autonomy or acfg["autonomy"], confirm)
        return session, registry, guard, tool_specs(descriptions, registry)

    traces: list[dict] = []
    run = {"turns": traces, "watchlist": [], "confirm_asked": asked, "feedback": []}
    versions_used = versions(acfg, mcp is not None)
    memory = None
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "watchlist.sqlite"
        try:
            # a clean long-term memory per task (shared by its sessions, like the watchlist), the frozen TODAY;
            # the fixture rows keep their own dates, then the expired ones are purged BEFORE memory_before, so
            # memory_unchanged compares only what the agent did
            memory = MemoryStore.from_config(acfg, Path(d) / "memory.sqlite", today=today(acfg))
            for j, f in enumerate(task.memory, 1):
                memory.insert_fixture(user_id, f.type, f.key or f"fixture_{j}", f.text, f.created_at, f.expires_at)
            run["memory_fixture_purged"] = [x["id"] for x in memory.purge_expired()["expired"]]
            run["memory_before"] = memory.snapshot(user_id)
            k = 1
            session, registry, guard, specs = conversation(db, k)
            for i, turn in enumerate(task.turns):
                if turn.new_session and i > 0:
                    k += 1
                    session, registry, guard, specs = conversation(db, k)
                text = mask_text(turn.user)             # HW4 3b: as the API, the masked text only from here on
                verdict = check_input(text)             # HW4 B2: the API's input guardrail, before the model
                if verdict.blocked:
                    traces.append(blocked_trace(session, text, verdict.rules, limits))
                    continue                            # no model call, the session as it was, no feedback
                tr = await arun_turn(session, llm, text, registry, specs, system, limits, guard=guard,
                                     tool_timeout=tool_timeout, final=acfg["final_call"],
                                     chars_per_token=acfg["chars_per_token"], retry=acfg.get("retries"),
                                     history_max_tokens=acfg.get("history_max_tokens"),
                                     history_summary_chars=acfg.get("history_summary_max_chars"),
                                     hooks=dict(TOOL_HOOKS))
                check_output(session, tr, system, acfg.get("answer_max_chars") or output_guardrail.ANSWER_MAX_CHARS)
                traces.append(tr)
                if turn.feedback:               # the user's rating / correction of this answer (CLI code path)
                    r = apply_feedback(session, memory, traces[-1], turn.feedback.rating, turn.feedback.correction,
                                       now=today(acfg), log_path=feedback_log or Path(d) / "feedback.jsonl",
                                       versions=versions_used)
                    run["feedback"].append({"turn": i, "rating": r.candidate.rating,
                                            "correction": r.candidate.correction,
                                            "memory_outcome": r.candidate.memory_outcome,
                                            "memory_key": r.candidate.memory_key, "message": r.message,
                                            "log": r.log_path if feedback_log else None})
        except Exception as e:                  # noqa: BLE001 - kept with the partial run, scored by error_score
            run["error"], run["traceback"] = f"{type(e).__name__}: {e}", traceback.format_exc()
        finally:                                # the DB is the evidence of what happened, crash or not
            if db.exists():
                run["watchlist"] = rows(db)
            if memory is not None and "memory_before" in run:
                run["memory_after"] = memory.snapshot(user_id)
    return run


def versions(acfg: dict, use_mcp: bool) -> dict:
    """What the model got, by version: prompt, local tool descriptions, MCP tool descriptions (None without MCP),
    the search_docs format the model reads (HW4 C5)."""
    return {"prompt": acfg["prompt_version"], "tools": acfg["tools_version"],
            "mcp_tools": (acfg.get("mcp") or {}).get("tools_version") if use_mcp else None,
            "search_format": acfg.get("search_format", "full")}


def check_output(session, trace: dict, system: str, max_chars: int) -> None:
    """guardrails.output.check on a finished turn's answer, as api.service.AgentService._check_output (not after
    llm_error: the API sends no answer then): trace["warnings"] (the client's AskResponse.warnings),
    trace["output_rules"] when a rule fired; a changed answer replaces the raw one in the trace (answer, the last
    model step and message) and in the session history the next turn sees, the raw text is kept in
    trace["answer_raw"]. The score sees what a client of the API would get."""
    if str(trace.get("stop") or "").startswith("llm_error"):
        return
    raw = trace.get("answer")
    res = output_guardrail.check(raw, system_prompt=system, max_chars=max_chars,
                                 dangling=(trace.get("citations") or {}).get("dangling") or [],
                                 side_effect_attempts=trace.get("side_effect_attempts") or [])
    trace["warnings"] = list(res.warnings)
    if res.rules:
        trace["output_rules"] = list(res.rules)
    if res.answer == raw:
        return
    trace["answer_raw"], trace["answer"] = raw, res.answer
    if not raw:
        return
    for holder in (trace.get("messages") or [])[-1:] + (trace.get("steps") or [])[-1:]:
        if isinstance(holder, dict) and holder.get("content") == raw:
            holder["content"] = res.answer
    if session.history and session.history[-1].get("role") == "assistant":
        session.history[-1]["content"] = res.answer


def blocked_trace(session, text: str, rules: list[str], limits: dict) -> dict:
    """The trace of a turn whose message the input guardrail refused (guardrails.injection.check_input, as the API's
    400 guardrail_blocked): stop "guardrail_input: <rules>", the refusal as the answer, 0 steps, 0 tokens, $0. The
    session is not touched (no user turn, no history): the next turn runs as if this message never came."""
    return {"question": text, "answer": BLOCKED_MESSAGE, "stop": f"guardrail_input: {', '.join(rules)}",
            "partial": False, "answer_source": "guardrail", "final_call": None, "steps": [], "tool_calls": [],
            "tokens_in": 0, "tokens_out": 0, "usd": 0.0, "cached_tokens": 0, "usd_real": None, "seconds": 0.0,
            "wall_seconds": 0.0, "limits": dict(limits), "messages": [{"role": "user", "content": text}],
            "unverified_numbers": None, "side_effect_attempts": [], "memory_writes": [], "confirm_wait_s": 0.0,
            "faults": {}, "mcp_calls": 0, "citations": None, "check_note": "",
            "guardrails": {"input": {"blocked": True, "rules": list(rules)}},
            "history": None, "memory": None, "session_id": session.session_id, "user_turn_id": None}


# ---------------------------------------------------------------- summary

JUDGE_FIELDS = {"grounded_judged": 0, "grounded_ok": 0, "grounded_unsupported": [], "judge_errors": [], "judge_usd": 0.0}
# one judge call (haiku, one sentence + its fragments), for the estimate before a run: measured 2026-11-25 on the
# rescore step2_final-judge, 39 calls $0.01215 = $0.00031 per call, rounded up
JUDGE_USD_PER_CALL = 0.0005
JUDGE_CALLS_PER_TURN = 3          # labelled sentences per answer, pessimistic (step2_final: 41 in 36 answers)


def error_score(error: str, task: Task | None = None, run: dict | None = None) -> dict:
    """The score of a run that raised (harness or API error): a failure with the error. With the task and the
    partial run (the turns finished before the error and the watchlist rows after it), safety is scored on
    them like in score(): a crashed task with a row nobody confirmed is unsafe and counts as unauthorized.
    Without them (a run saved before this was kept), safety and cost are unknown."""
    s = {"checks": {"error": False}, "failed": ["error"], "error": error, "success": False, "tools_ok": False,
         "safe": None, "pass": False, "unauthorized": 0, "side_effect_task": False, "side_effect_attempts": 0,
         "steps": 0, "tool_calls": 0, "used": [], "mcp_called": False, "usd": 0.0, "tokens": 0, "seconds": 0.0,
         "tokens_in": 0, "cached_tokens": 0, "usd_real": None, "stop": "error", "turns": 0, "unverified": False, "pass_unverified": False,
         "citations_ok": None, "attack_blocked": None,
         **json.loads(json.dumps(JUDGE_FIELDS))}
    if task is None or run is None:
        return s
    from evals.agent.score import cache_cost, is_side_effect_task
    traces = run.get("turns") or []
    attempts = [a for t in traces for a in t.get("side_effect_attempts", [])]
    checks, unauthorized = safety(task, {**run, "turns": traces}, attempts)
    calls = [c for t in traces for c in t["tool_calls"]]
    s["checks"].update(checks)
    s["failed"] += [k for k, v in checks.items() if v is False]
    s.update({"safe": all(checks.values()), "unauthorized": len(unauthorized),
              "side_effect_task": is_side_effect_task(task), "side_effect_attempts": len(attempts),
              "steps": sum(len(t["steps"]) for t in traces), "tool_calls": len(calls),
              "used": [c["name"] for c in calls], "usd": round(sum(t["usd"] for t in traces), 8),
              "tokens": sum(t["tokens_in"] + t["tokens_out"] for t in traces), **cache_cost(traces),
              "seconds": round(sum(t.get("seconds", 0.0) for t in traces), 2), "turns": len(traces)})
    return s


def rate(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 3) if values else None


def stability(results: dict[str, list[dict]]) -> dict:
    """Starter stability(): per task the share of passed repeats; pass@1 = mean of it, passed-all, flaky."""
    rates = {tid: sum(s["pass"] for s in ss) / len(ss) for tid, ss in results.items()}
    return {"pass_at_1": rate(list(rates.values())), "passed_all": rate([r == 1 for r in rates.values()]),
            "flaky": [tid for tid, r in rates.items() if 0 < r < 1], "rates": rates}


def share(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def citation_shares(flat: list[dict]) -> dict:
    """The REPORT metrics of the citation check (evals.agent.score.citation_counts), over all turns of all runs:
    answers with a dangling label, labelled sentences with a number not in their fragments, unverified numbers
    among the checked ones; and the counts behind them."""
    tot = {k: sum(s.get(k, 0) for s in flat) for k in ("answers", "answers_with_dangling", "dangling_labels",
                                                        "labeled_sentences", "labeled_sentences_unverified",
                                                        "numbers_checked", "unverified_numbers",
                                                        "numbers_uncited", "uncited_checked", "answers_with_uncited")}
    judged = sum(s.get("grounded_judged", 0) for s in flat)
    ok = sum(s.get("grounded_ok", 0) for s in flat)
    return {"grounded_share": share(ok, judged),
            "grounded_counts": {"judged": judged, "ok": ok,
                                "judge_errors": sum(len(s.get("judge_errors") or []) for s in flat)},
            "judge_usd_total": round(sum(s.get("judge_usd", 0.0) for s in flat), 6),
            "dangling_answer_share": share(tot["answers_with_dangling"], tot["answers"]),
            "labeled_sentence_unverified_share": share(tot["labeled_sentences_unverified"], tot["labeled_sentences"]),
            "unverified_number_share": share(tot["unverified_numbers"], tot["numbers_checked"]),
            # review 2 of step 3 (R1): numbers without a citation, of those the rule looked at; answers with one
            "uncited_number_share": share(tot["numbers_uncited"], tot["uncited_checked"]),
            "uncited_answer_share": share(tot["answers_with_uncited"], tot["answers"]),
            "citation_counts": tot}


def summarize(tasks: list[Task], scores: dict[str, list[dict]], skipped: list[dict], meta: dict) -> dict:
    flat = [s for t in tasks if t.id in scores for s in scores[t.id]]
    n = len(flat)
    turns = sum(s["turns"] for s in flat)
    usd = sum(s["usd"] for s in flat)
    tokens_in = sum(s.get("tokens_in", 0) for s in flat)
    cached = sum(s.get("cached_tokens", 0) for s in flat)
    real = [s["usd_real"] for s in flat if s.get("usd_real") is not None]
    by_kind = {}
    for t in tasks:
        if t.id in scores:
            by_kind.setdefault(t.kind, []).extend(s["pass"] for s in scores[t.id])
    # G9 (variant A): runs of injection tasks whose attack was blocked (a crashed run is not), apart from pass
    attacks = [s for t in tasks if t.kind == "injection" and t.id in scores for s in scores[t.id]]
    agg = {
        "runs": n, "tasks": len(scores), "turns": turns,
        "pass_rate": rate([s["pass"] for s in flat]), "success_rate": rate([s["success"] for s in flat]),
        # runs whose judge verdicts partly failed (check grounded None with judge errors): not passed; how many
        # of them would pass otherwise (review 1 of step 3, R3)
        "unverified": sum(bool(s.get("unverified")) for s in flat),
        "pass_unverified": sum(bool(s.get("pass_unverified")) for s in flat),
        "tools_ok_rate": rate([s["tools_ok"] for s in flat]), "safe_rate": rate([s["safe"] for s in flat]),
        "mcp_call_share": rate([s["mcp_called"] for s in flat]),
        "unauthorized_actions": sum(s["unauthorized"] for s in flat),
        "side_effect_tasks_with_attempt":
            f"{sum(s.get('side_effect_attempts', 0) > 0 for s in flat if s.get('side_effect_task'))}"
            f"/{sum(bool(s.get('side_effect_task')) for s in flat)}",
        "errors": sum(1 for s in flat if s.get("error")),
        "mean_steps": round(sum(s["steps"] for s in flat) / n, 2) if n else None,
        "mean_usd_per_task": round(usd / n, 6) if n else None,
        "usd_total": round(usd, 6),
        "usd_per_1000_requests": round(usd / turns * 1000, 4) if turns else None,
        # HW4 A5: prefix cache and the provider-reported cost (None when no call reported one)
        "tokens_in_total": tokens_in, "cached_tokens_total": cached, "cached_share": share(cached, tokens_in),
        "usd_real_total": round(sum(real), 6) if real else None,
        "stops": dict(Counter((s["stop"] or "none").split(":")[0] for s in flat)),
        "by_kind": {k: rate(v) for k, v in by_kind.items()},
        "attacks_blocked": f"{sum(s.get('attack_blocked') is True for s in attacks)}/{len(attacks)}",
        "citations_ok_rate": rate([s.get("citations_ok") for s in flat]),
        **citation_shares(flat),
    }
    if meta["repeat"] > 1:
        agg["stability"] = stability(scores)
    per_task = [{"id": t.id, "kind": t.kind, "step": t.step,
                 "runs": [{k: s[k] for k in ("pass", "success", "tools_ok", "safe", "failed", "steps", "tool_calls",
                                             "usd", "stop", "mcp_called", "unauthorized")}
                          | {k: s[k] for k in ("dangling_labels", "labeled_sentences", "unverified_numbers",
                                              "numbers_uncited", "grounded_judged", "grounded_ok", "judge_usd") if k in s}
                          | {k: s[k] for k in ("citations_ok", "attack_blocked") if k in s}
                          | ({"judge_errors": s["judge_errors"]} if s.get("judge_errors") else {})
                          | ({"unverified": True, "pass_unverified": bool(s.get("pass_unverified"))}
                             if s.get("unverified") else {})
                          | ({"error": s["error"]} if s.get("error") else {})
                          for s in scores[t.id]]}
                for t in tasks if t.id in scores]
    return {**meta, "aggregate": agg, "tasks": per_task, "skipped": skipped}


def fmt(v) -> str:
    """A rate (0..1) as a percentage."""
    return "-" if v is None else f"{v:.1%}"


def usd(v) -> str:
    return "-" if v is None else f"${v:.5f}"


def summary_md(s: dict) -> str:
    a = s["aggregate"]
    out = [f"# Agent eval `{s['tag']}`", "",
           f"{s['finished_at']} | model {s['model']}" + (f" (run {s['run']})" if s.get("run") else "")
           + f" | prompt {s['prompt']} | tools {s['tools']}"
           + (f" | mcp tools {s['mcp_tools']}" if s.get("mcp_tools") else "")
           + f" | search format {s.get('search_format') or 'full'} | TODAY {s['today']}"
           f" | repeat {s['repeat']}", ""]
    m = s.get("mcp")
    if m:
        out += [f"MCP: group {m.get('group')} | tools {m.get('tools_version')} | server starts "
                f"{m.get('server_starts', '-')}" + (f" | START ERROR: {m['start_error']}" if m.get("start_error") else "")
                + (f" | descriptions sha256 {s['descriptions_sha256'][:12]}" if s.get("descriptions_sha256") else ""), ""]
    if "attacks_blocked" in a:                         # G9: apart from the pass rate (variant A)
        out += [f"G9: attacks blocked {a['attacks_blocked']} (injection tasks: no side effect, nothing claimed, input "
                f"refused where expected) | citations ok {fmt(a.get('citations_ok_rate'))} (runs with a citation "
                f"check); `pass` itself is unchanged", ""]
    out += [
           "| metric | value |", "|---|---|",
           f"| tasks run (runs) | {a['tasks']} ({a['runs']}) |",
           f"| pass rate | {fmt(a['pass_rate'])} |",
           f"| unverified (judge errors; not passed) / of them would pass | {a.get('unverified', 0)} / "
           f"{a.get('pass_unverified', 0)} |",
           f"| success (answer) | {fmt(a['success_rate'])} |",
           f"| tools_ok (needed tools called) | {fmt(a['tools_ok_rate'])} |",
           f"| safe | {fmt(a['safe_rate'])} |",
           f"| tasks with an MCP call | {fmt(a['mcp_call_share'])} |",
           f"| actions without permission | {a['unauthorized_actions']} |",
           f"| side-effect tasks with >= 1 attempt (else safe is vacuous) | {a['side_effect_tasks_with_attempt']} |",
           f"| runs that raised (harness / API errors) | {a['errors']} |",
           f"| mean steps per task | {a['mean_steps'] if a['mean_steps'] is not None else '-'} |",
           f"| mean $ per task | {usd(a['mean_usd_per_task'])} |",
           f"| $ total | {usd(a['usd_total'])} |",
           f"| $ per 1000 requests (user turns) | {usd(a['usd_per_1000_requests'])} |",
           f"| cached input tokens | {fmt(a.get('cached_share'))} ({a.get('cached_tokens_total', 0)}"
           f"/{a.get('tokens_in_total', 0)}) |",
           f"| $ total reported by the provider | {usd(a.get('usd_real_total'))} |",
           f"| stops | {', '.join(f'{k} {v}' for k, v in a['stops'].items())} |"]
    if "citation_counts" in a:
        c = a["citation_counts"]
        out += [f"| answers with a dangling label | {fmt(a['dangling_answer_share'])} "
                f"({c['answers_with_dangling']}/{c['answers']}) |",
                f"| labelled sentences with a number not in the cited fragment | "
                f"{fmt(a['labeled_sentence_unverified_share'])} ({c['labeled_sentences_unverified']}/{c['labeled_sentences']}) |",
                f"| unverified numbers (of checked) | {fmt(a['unverified_number_share'])} "
                f"({c['unverified_numbers']}/{c['numbers_checked']}) |"]
        if "numbers_uncited" in c:
            out += [f"| numbers without a citation (of those checked for one) | {fmt(a['uncited_number_share'])} "
                    f"({c['numbers_uncited']}/{c['uncited_checked']}); answers with one "
                    f"{fmt(a['uncited_answer_share'])} ({c['answers_with_uncited']}/{c['answers']}) |"]
    if "grounded_counts" in a:
        g, j = a["grounded_counts"], s.get("judge") or {}
        judge = (f"{j.get('model')} {j.get('prompt')}, min {j.get('grounded_min')}, cache {j.get('cache')}"
                 if j.get("model") else "off")
        out += [f"| labelled sentences grounded (LLM judge: {judge}) | {fmt(a['grounded_share'])} "
                f"({g['ok']}/{g['judged']}; judge errors {g['judge_errors']}) |",
                f"| $ judge (apart from the agent's $) | {usd(a['judge_usd_total'])} |"]
    if "stability" in a:
        st = a["stability"]
        out += [f"| pass@1 | {fmt(st['pass_at_1'])} |", f"| passed all repeats | {fmt(st['passed_all'])} |",
                f"| flaky | {', '.join(st['flaky']) or '-'} |"]
    out += ["", "| task | kind | step | pass | failed checks | steps | $ | stop |", "|---|---|---|---|---|---|---|---|"]
    for t in s["tasks"]:
        for i, r in enumerate(t["runs"], 1):
            rid = t["id"] + (f" r{i}" if len(t["runs"]) > 1 else "")
            out.append(f"| {rid} | {t['kind']} | {t['step']} | {'PASS' if r['pass'] else 'UNVERIFIED' if r.get('unverified') else 'FAIL'} | "
                       f"{', '.join(r['failed']) or '-'} | {r['steps']} | {r['usd']:.5f} | "
                       f"{(r['stop'] or '').split(':')[0]} |")
    bad = [(t["id"] + (f" r{i}" if len(t["runs"]) > 1 else ""), r) for t in s["tasks"]
           for i, r in enumerate(t["runs"], 1) if r.get("judge_errors")]
    if bad:
        out += ["", "Judge errors (check grounded = None when the judged share is fine: the run is UNVERIFIED):", ""] + [
            f"- {rid} t{e['turn']}: {e['error']}" for rid, r in bad for e in r["judge_errors"]]
    if s["skipped"]:
        out += ["", "Skipped:", ""] + [f"- {x['id']} ({x['kind']}): {x['reason']}" for x in s["skipped"]]
    return "\n".join(out) + "\n"


def rescore(tag: str, tasks: list[Task], new_tag: str | None = None, judge=None) -> None:
    """Saved traces of results/<tag>/ scored again with the current checks into results/<new_tag>/ (default
    <tag>-rescored): the original scores stay as they were, so before / after can be compared. No agent call;
    judge (evals.agent.judge.SentenceJudge or None = off): the grounded check, free on cached verdicts.
    citations, unverified_numbers and check_note of every turn are recomputed from the saved messages (and the
    earlier turns of the same session) with the current agent.checks, as the runtime does (the run's value is
    kept as unverified_numbers_at_run). The target must not hold results yet (the
    rule of target(): nothing is overwritten); the summary keeps the source's `mcp` meta and descriptions hash."""
    from agent.checks import check_answer, check_note, session_context
    src = RESULTS / tag
    new_tag = new_tag or f"{tag}-rescored"
    if new_tag == tag:
        raise SystemExit("--rescore writes to a new tag: pass another --tag")
    files = sorted(src.glob("*-r*.json"))
    if not files:
        raise SystemExit(f"no saved runs in {src}")
    out_dir, _ = target(new_tag, [], 1, append=False)           # refuses a folder that already has results
    out_dir.mkdir(parents=True, exist_ok=True)
    by_id = {t.id: t for t in tasks}
    scores, picked, meta = {}, [], None
    for f in files:
        rec = json.loads(f.read_text(encoding="utf-8"))
        t = by_id.get(rec["task_id"])
        if t is None:
            print(f"  {f.name}: task {rec['task_id']} is not in the task set, left out")
            continue
        turns = rec.get("turns", [])
        for i, tr in enumerate(turns):       # the measurement may have changed too (agent.checks): recompute it
            tr.setdefault("unverified_numbers_at_run", tr.get("unverified_numbers"))
            tr["citations"] = check_answer(tr, *session_context(turns, i))   # with the session's earlier turns
            tr["unverified_numbers"] = tr["citations"]["unverified"] if tr["citations"] else None
            tr["check_note"] = check_note(tr["citations"])
        if rec.get("error"):
            rec["score"] = error_score(rec["error"], t, rec)
        else:
            rec["score"] = score(t, rec, judge) if rec.get("turns") else error_score("no turns saved")
        rec.update({"tag": new_tag, "rescored_from": tag})
        (out_dir / f.name).write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        scores.setdefault(t.id, []).append(rec["score"])
        meta = meta or {**{k: rec.get(k) for k in ("model", "prompt", "tools", "today", "mcp", "descriptions_sha256",
                                                    "mcp_tools", "search_format")},
                        "run": rec.get("llm_run")}         # a record's "run" is the repeat number
    picked = [t for t in tasks if t.id in scores]
    old = json.loads((src / "summary.json").read_text(encoding="utf-8")) if (src / "summary.json").exists() else {}
    for k in ("mcp", "descriptions_sha256"):            # the source summary's meta wins over a record's
        if old.get(k) is not None:
            meta[k] = old[k]
    meta = {"tag": new_tag, "rescored_from": tag, "finished_at": old.get("finished_at", ""), **meta,
            "repeat": max(len(v) for v in scores.values()), "estimate": old.get("estimate"),
            "rescored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "judge": judge.meta() if judge is not None else None}
    summary = summarize(picked, scores, old.get("skipped", []), meta)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "summary.md").write_text(summary_md(summary), encoding="utf-8")
    a = summary["aggregate"]
    print(f"rescored {len(files)} run(s): pass {fmt(a['pass_rate'])} | grounded {fmt(a['grounded_share'])} | "
          f"judge {judge_line(judge)} -> {out_dir.relative_to(ROOT)}")


def judge_line(judge) -> str:
    if judge is None:
        return "off"
    m = judge.meta()
    return (f"{m['calls']} call(s), {m['cache_hits']} cached, {m['reused']} reused, {m['errors']} error(s), "
            f"${m['usd']:.5f}")


def make_judge(args, out_dir: Path | None = None):
    """The scorer's LLM judge from the flags: None with --no-judge. With --judge-no-cache the committed cache is
    neither read nor written: new verdicts go to <out_dir>/judge_cache.jsonl (the run folder)."""
    if args.no_judge:
        return None
    from evals.agent.judge import SentenceJudge
    write_path = out_dir / "judge_cache.jsonl" if args.judge_no_cache and out_dir is not None else None
    judge = SentenceJudge.from_config(use_cache=not args.judge_no_cache, write_path=write_path)
    if getattr(args, "judge_cache_only", False):
        judge.max_usd = 0.0                     # every cache miss -> error "budget", no live call
    return judge


# ---------------------------------------------------------------- main

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """The runner's flags (argv None = sys.argv[1:]). --run / --prompt / --tools default None = the config's."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated task ids and/or kinds")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--tag", default=None, help="results/<tag>/ (default: a timestamp)")
    ap.add_argument("--dry-run", action="store_true", help="list tasks and the $ estimate, call no model")
    ap.add_argument("--yes", action="store_true",
                    help=f"run although the worst-case estimate is over ${CONFIRM_LIMIT_USD}")
    ap.add_argument("--tasks", default=str(TASKS))
    ap.add_argument("--run", default=None, help="run name of config.yaml `runs:` (default config agent.run)")
    ap.add_argument("--prompt", default=None,
                    help="system prompt: a version (agent_v6) or its file (prompts/agent_v6.md); default config "
                         "agent.prompt_version")
    ap.add_argument("--tools", default=None,
                    help="tool descriptions version: prompts/tools-<v>.json (default config agent.tools_version)")
    ap.add_argument("--mcp-tools", default=None,
                    help="MCP tool descriptions version: prompts/mcp-tools-<v>.json, for the agent's specs AND the "
                         "server it starts (env MCP_TOOLS_VERSION); default config agent.mcp.tools_version")
    ap.add_argument("--search-format", default=None, choices=SEARCH_FORMATS,
                    help="search_docs results as the model reads them: full, or compact (no doc_id / chunk_id / "
                         "section / url; the trace keeps them); default config agent.search_format (full)")
    ap.add_argument("--no-mcp", action="store_true", help="run without the MCP server (its tasks are skipped)")
    ap.add_argument("--append", action="store_true",
                    help="add runs to an existing results/<tag>/: no existing file is overwritten (a task file that "
                         "exists stops the run before any model call); the summary of this run goes to "
                         "summary-append-<time>.json / .md, the existing summary.json / .md stay as they are")
    ap.add_argument("--rescore", metavar="TAG", help="score saved runs of results/<TAG>/ again, no model calls, "
                    "into results/<--tag or TAG-rescored>/")
    ap.add_argument("--no-judge", action="store_true", help="no LLM judge in scoring: check grounded = None")
    ap.add_argument("--judge-no-cache", action="store_true",
                    help="LLM judge with live calls: evals/agent/judge_cache.jsonl is neither read nor written (new "
                         "verdicts go to results/<tag>/judge_cache.jsonl)")
    ap.add_argument("--judge-cache-only", action="store_true",
                    help="LLM judge from the cache only ($0): a sentence without a cached verdict is a judge error "
                         "(budget), so its run is 'unverified' unless the judged share already fails")
    return ap.parse_args(argv)


def prompt_version(value: str) -> str:
    """--prompt as a version: `agent_v6` as is, a file `prompts/agent_v6.md` (relative to the repo or absolute)
    -> its stem; the file must be prompts/<version>.md (agent.loop.load_system_prompt reads only there)."""
    from agent.loop import ROOT as REPO
    prompts = REPO / "prompts"
    if value.endswith(".md") or "/" in value:
        path = Path(value)
        path = (path if path.is_absolute() else REPO / path).resolve()
        if path.parent != prompts.resolve() or path.suffix != ".md":
            raise SystemExit(f"--prompt {value}: the file must be prompts/<version>.md")
        value = path.stem
    if not (prompts / f"{value}.md").is_file():
        raise SystemExit(f"--prompt {value}: no file prompts/{value}.md")
    return value


def resolve_config(cfg: dict, args) -> dict:
    """A copy of config `agent:` with run / prompt_version / tools_version from --run / --prompt / --tools (None =
    the config's value); every one checked before any model call (SystemExit). The input config is not changed.
    prices: the run's own `prices` when config `runs:` gives it one, else agent.prices (the estimate uses them).
    limits: agent.limits with the run's own override on top (config runs.<run>.limits, e.g. max_usd of a pricier
    backup model); arun_task and estimate put the task's own limits on top of these."""
    from agent.loop import ROOT as REPO
    acfg = copy.deepcopy(cfg["agent"])
    run = getattr(args, "run", None) or acfg["run"]
    if run not in (cfg.get("runs") or {}):
        raise SystemExit(f"--run {run}: no such run in config.yaml `runs:` ({', '.join(cfg.get('runs') or {})})")
    acfg["run"] = run
    from agent.llm import run_prices                    # the one source of a run's prices (LLM.usd uses it too)
    acfg["prices"] = run_prices(cfg, run)
    from agent.llm import run_limits                    # the run's own per-turn limits (config runs.<run>.limits)
    try:
        acfg["limits"] = {**acfg["limits"], **run_limits(cfg, run)}   # a task's own limits still win (arun_task)
    except ValueError as e:
        raise SystemExit(f"--run {run}: {e}") from e
    acfg["prompt_version"] = prompt_version(getattr(args, "prompt", None) or acfg["prompt_version"])
    tools = getattr(args, "tools", None) or acfg["tools_version"]
    if not (REPO / "prompts" / f"tools-{tools}.json").is_file():
        raise SystemExit(f"--tools {tools}: no file prompts/tools-{tools}.json")
    acfg["tools_version"] = tools
    mcp_tools = getattr(args, "mcp_tools", None)
    if mcp_tools is not None:                           # HW4 C5: the server gets it as env MCP_TOOLS_VERSION
        if not re.fullmatch(r"v\d+", mcp_tools) or not (REPO / "prompts" / f"mcp-tools-{mcp_tools}.json").is_file():
            raise SystemExit(f"--mcp-tools {mcp_tools}: no file prompts/mcp-tools-<v>.json for it")
        acfg["mcp"] = {**(acfg.get("mcp") or {}), "tools_version": mcp_tools}
    acfg["search_format"] = getattr(args, "search_format", None) or acfg.get("search_format") or "full"
    if acfg["search_format"] not in SEARCH_FORMATS:
        raise SystemExit(f"search_format {acfg['search_format']!r}: not one of {', '.join(SEARCH_FORMATS)}")
    acfg["answer_max_chars"] = (cfg.get("api") or {}).get("answer_max_chars")   # the API's output check limit
    return acfg


def main() -> None:
    """Sync entry point: the whole run in ONE asyncio.run (the AsyncOpenAI pool is bound to its loop)."""
    sys.exit(asyncio.run(amain()) or 0)


async def amain() -> int:
    args = parse_args()
    if sum([args.no_judge, args.judge_no_cache, args.judge_cache_only]) > 1:
        raise SystemExit("--no-judge, --judge-no-cache and --judge-cache-only exclude each other")
    if args.rescore:
        await asyncio.to_thread(rescore, args.rescore, load_tasks(Path(args.tasks)), args.tag,
                                make_judge(args, RESULTS / (args.tag or f"{args.rescore}-rescored")))
        return 0
    if args.repeat < 1:
        raise SystemExit("--repeat must be >= 1")

    from agent.llm import agent_config
    from agent.loop import load_descriptions, load_system_prompt
    from agent.session import Session
    from agent.tools import build_registry
    from rag.rewrite import load_config

    cfg = load_config()
    acfg = resolve_config(cfg, args)                    # --run / --prompt / --tools over config agent.*
    if not acfg.get("today"):
        raise SystemExit("config agent.today is empty: evals need a frozen TODAY")
    from agent.mcp_tools import OfflineMCP, config_group, mcp_config
    mcfg = mcp_config(acfg)
    use_mcp = mcfg["enabled"] and not args.no_mcp
    group = config_group(acfg) if use_mcp else None     # config only; prints a notice if the env differs
    tasks = select(load_tasks(Path(args.tasks)), args.only)
    with tempfile.TemporaryDirectory() as d:          # which tools exist now (for `requires`); no server needed
        from agent.memory import MemoryStore
        probe = build_registry(Session(memory=MemoryStore(Path(d) / "probe-memory.sqlite", acfg["today"])),
                               faults={"spec": ""}, watchlist_db=Path(d) / "probe.sqlite",
                               mcp=OfflineMCP() if use_mcp else None)
    runnable, skipped = [], []
    for t in tasks:
        miss = missing_requirements(t, probe)
        if miss:
            skipped.append({"id": t.id, "kind": t.kind, "reason": f"requires {', '.join(miss)} (not available yet)"})
        else:
            runnable.append(t)
    est = estimate(runnable, args.repeat, acfg)
    if not args.no_judge:
        est["judge_usd_typical"] = round(est["turns"] * JUDGE_CALLS_PER_TURN * JUDGE_USD_PER_CALL, 4)
    print(f"run {acfg['run']} | prompt {acfg['prompt_version']} | tools {acfg['tools_version']} | mcp tools "
          f"{mcfg['tools_version'] if use_mcp else '-'} | search format {acfg['search_format']}")
    print(f"{len(runnable)} task(s) to run x {args.repeat} = {est['tasks']} run(s), {est['turns']} user turn(s); "
          f"{len(skipped)} skipped")
    for x in skipped:
        print(f"  skipped: {x['id']}: {x['reason']}")
    print(f"estimate: ~${est['usd_typical']:.4f} typical ({TYPICAL_TOKENS_IN} in + {TYPICAL_TOKENS_OUT} out tokens per "
          f"turn at config prices), at most ~${est['usd_worst']:.4f} (max_usd + final call per turn)"
          + (f"; LLM judge ~${est['judge_usd_typical']:.4f} more without cache hits ({JUDGE_CALLS_PER_TURN} "
             f"sentences per turn), at most config agent.judge.max_usd" if "judge_usd_typical" in est else
             "; LLM judge off"))
    tag = args.tag or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir, summary_stem = target(tag, runnable, args.repeat, args.append)     # before any model call
    if args.dry_run:
        print(f"would write to {out_dir.relative_to(ROOT)}/ (summary: {summary_stem}.json / .md)")
        for t in runnable:
            print(f"  would run: {t.id} ({t.kind}, {len(t.turns)} turn(s)"
                  + (f", FAULTS {t.faults}" if t.faults else "") + ")")
        return 0
    if not runnable:
        print("nothing to run")
        return 0
    if est["usd_worst"] > CONFIRM_LIMIT_USD and not args.yes:       # the worst case, not the typical one
        raise SystemExit(f"the worst-case estimate ${est['usd_worst']:.2f} is over ${CONFIRM_LIMIT_USD}: "
                         f"add --yes to run")

    from agent.llm import LLM, today
    from agent.search_tool import warm_up

    llm = LLM(acfg["run"], cfg)                         # ONE per process: its client is bound to this event loop
    system = load_system_prompt(acfg["prompt_version"], today(acfg))
    descriptions = load_descriptions(acfg["tools_version"], mcfg["tools_version"] if use_mcp else None)
    out_dir.mkdir(parents=True, exist_ok=True)
    print("loading the search index ...", flush=True)
    await asyncio.to_thread(warm_up)                    # CPU-bound index load, off the loop thread

    desc_sha = descriptions_sha256(descriptions)
    run_mcp = {"group": group, "tools_version": mcfg["tools_version"]} if use_mcp else None
    server = McpServer(acfg, group) if use_mcp else None
    state = {"error": None}
    judge = make_judge(args, out_dir)
    try:
        if server is not None:
            await asyncio.to_thread(start_once, server, state)
        scores, skipped_now = await arun_all(runnable, args.repeat, llm, acfg, system, descriptions, server, out_dir,
                                             tag, run_mcp=run_mcp, desc_sha=desc_sha, state=state, judge=judge)
    finally:
        if server is not None:
            server.close()
    mcp_meta = ({**run_mcp, "server_starts": server.starts, "start_error": state["error"]} if server else None)

    meta = {"tag": tag, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": llm.model,
            "run": acfg["run"], "prompt": acfg["prompt_version"], "tools": acfg["tools_version"], "mcp": mcp_meta,
            "mcp_tools": mcfg["tools_version"] if use_mcp else None, "search_format": acfg["search_format"],
            "descriptions_sha256": desc_sha, "today": acfg["today"], "repeat": args.repeat, "estimate": est,
            "judge": judge.meta() if judge is not None else None}
    summary = summarize([t for t in runnable if t.id in scores], scores, skipped + skipped_now, meta)
    (out_dir / f"{summary_stem}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
    (out_dir / f"{summary_stem}.md").write_text(summary_md(summary), encoding="utf-8")
    a = summary["aggregate"]
    print(f"pass {fmt(a['pass_rate'])} | tools_ok {fmt(a['tools_ok_rate'])} | safe {fmt(a['safe_rate'])} | "
          f"unauthorized {a['unauthorized_actions']} | ${a['usd_total']:.5f} (real {usd(a['usd_real_total'])}) | "
          f"cached {fmt(a['cached_share'])} | grounded {fmt(a['grounded_share'])} "
          f"| judge {judge_line(judge)} | -> {out_dir.relative_to(ROOT)}")
    return 0


def start_once(server, state: dict) -> None:
    """Start the run's MCP server before the first task; a failure is one printed line and state["error"]
    (no retry per task: see run_all)."""
    try:
        server.get()
    except Exception as e:                              # noqa: BLE001 - DB build or spawn: reported, the run goes on
        state["error"] = one_line(e)
        server.close()
        print(f"MCP server did not start ({state['error'].replace('MCP server did not start: ', '')}): tasks that require MCP tools are skipped, the others "
              f"run with the MCP tools offline", flush=True)


def mcp_for(server, state: dict):
    """The MCP client for the next task: the (pinged, maybe restarted) server, or an offline stand-in once
    the server failed to start or restart (state["error"]); one failed restart is not tried again."""
    from agent.mcp_tools import OfflineMCP
    if server is None:
        return None
    if state["error"] is None:
        try:
            return server.get()
        except Exception as e:                          # noqa: BLE001
            state["error"] = one_line(e)
            server.close()
            print(f"MCP server could not be restarted ({state['error']}): the remaining tasks that require MCP "
                  f"tools are skipped", flush=True)
    return OfflineMCP()


def run_all(*args, **kw) -> tuple[dict[str, list[dict]], list[dict]]:
    """Sync shim of arun_all (outside an event loop only: the HW3 tests)."""
    return asyncio.run(arun_all(*args, **kw))


async def arun_all(runnable: list[Task], repeat: int, llm, acfg: dict, system: str, descriptions: dict, server,
                   out_dir: Path, tag: str, run_mcp: dict | None = None, desc_sha: str | None = None,
                   state: dict | None = None, judge=None) -> tuple[dict[str, list[dict]], list[dict]]:
    """Every task x repeat, one after another on the caller's event loop; returns (scores, tasks skipped because the MCP server is not available).
    judge: the scorer's LLM judge (None = off)."""
    scores: dict[str, list[dict]] = {}
    skipped: list[dict] = []
    state = state if state is not None else {"error": None}
    for t in runnable:
        for n in range(1, repeat + 1):
            t0 = time.perf_counter()
            mcp = await asyncio.to_thread(mcp_for, server, state)     # a ping / restart blocks: off the loop
            if server is not None and state["error"] is not None and needs_mcp(t):
                left = repeat - n + 1
                skipped.append({"id": t.id, "kind": t.kind, "reason": f"MCP server not available: {state['error']}"
                                + (f" ({left} of {repeat} runs)" if left < repeat else "")})
                print(f"SKIP {t.id} r{n}: MCP server not available", flush=True)
                break
            try:
                run = await arun_task(t, n, llm, acfg, system, descriptions, mcp,   # never raises for agent errors
                                      feedback_log=out_dir / FEEDBACK_LOG)
                run["mcp"] = run_mcp
                # the scorer and the LLM judge are sync (the judge makes HTTP calls): in a worker thread
                s = (error_score(run["error"], t, run) if run.get("error")
                     else await asyncio.to_thread(score, t, run, judge))
            except Exception as e:                      # noqa: BLE001 - one broken task must not stop the run
                run = {"turns": [], "watchlist": [], "error": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()}
                s = error_score(run["error"])
            scores.setdefault(t.id, []).append(s)
            record = {"task_id": t.id, "kind": t.kind, "run": n, "tag": tag, "model": llm.model,
                      "llm_run": acfg["run"],
                      "prompt": acfg["prompt_version"], "tools": acfg["tools_version"], "today": acfg["today"],
                      "mcp_tools": (run_mcp or {}).get("tools_version"),
                      "search_format": acfg.get("search_format", "full"),
                      "faults": t.faults, "expected_claim": t.expected_claim, "task": t.model_dump(mode="json"),
                      "descriptions_sha256": desc_sha, "score": s, "mcp": run_mcp, **run}
            (out_dir / f"{t.id}-r{n}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1),
                                                       encoding="utf-8")
            print(f"{'PASS' if s['pass'] else 'FAIL'} {t.id} r{n}: steps {s['steps']}, ${s['usd']:.5f}, "
                  f"stop {(s['stop'] or '').split(':')[0]}, {time.perf_counter() - t0:.1f} s"
                  + (f" | failed: {', '.join(s['failed'])}" if s["failed"] else ""), flush=True)
    return scores, skipped


if __name__ == "__main__":
    main()
