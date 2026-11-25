"""Run the agent task set: every task on a fresh session and watchlist, scored, traced, summarized.

    python -m evals.agent.run --dry-run                       # what would run, skipped tasks, the $ estimate
    python -m evals.agent.run --only docs_nvda_revenue --tag smoke
    python -m evals.agent.run --only fault_unavailable,fault_schema --tag first_run
    python -m evals.agent.run --repeat 3 --tag final --yes    # --yes: the worst-case estimate is > $1
    python -m evals.agent.run --only fault_429_opinions --tag first_run --append   # add runs to an existing tag
    python -m evals.agent.run --rescore critic                # re-score saved traces with the current tasks.json
                                                              # (no model calls) into results/critic-rescored/

Per task: a new Session (session_id eval-<task>-r<n>), a temp watchlist SQLite file, TODAY from config
(agent.today must be set: evals use a frozen date), the task's FAULTS passed to build_registry (the env
FAULTS is ignored), the task's limit overrides (tool_timeout_s included), a ScriptedConfirmer that approves
only task.expected_claim, then every turn through agent.loop.run_turn. The search index is built once per
process (warm_up) before the first task, so its build does not hit a tool timeout.

Output (an existing results/<tag>/ is never overwritten: a new tag must be empty, --append adds task files and
writes its own summary-append-<time>.json / .md): evals/agent/results/<tag>/<task_id>-r<n>.json (every turn's full trace, the watchlist after the
task, the confirmations asked, the score) and summary.json / summary.md (per task: pass, failed checks,
steps, $, stop; aggregates of plan.md "Метрики"; with --repeat N also pass@1, passed-all, flaky).
Tasks whose `requires` are not there yet (memory, feedback; MCP tools with --no-mcp) are listed as skipped with
the reason.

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
import hashlib
import json
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from evals.agent.score import safety, score
from evals.agent.taskset import MCP_TOOLS, ROOT, TASKS, Task, load_tasks, missing_requirements

RESULTS = ROOT / "evals" / "agent" / "results"
# Typical model use of one user turn, for the estimate before a run. Measured 2026-11-22 on gpt-4o-mini:
# NVDA revenue = 2 calls, 4.9k tokens; a turn with 2-3 searches ~10k. A pessimistic middle: 10k in, 500 out.
TYPICAL_TOKENS_IN, TYPICAL_TOKENS_OUT = 10_000, 500
CONFIRM_LIMIT_USD = 1.0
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


def run_task(task: Task, n: int, llm, acfg: dict, system: str, descriptions: dict, mcp=None) -> dict:
    from agent.guard import Guard, ScriptedConfirmer
    from agent.loop import run_turn, tool_specs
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

    def conversation(db: Path, k: int):
        """A Session (session_id eval-<task>-r<n>[-s<k>]) with its own registry, guard and specs: the [Sn]
        labels, the idempotency key and the taint check are per session; the watchlist DB is shared.
        FAULTS counters live in the registry, so a new session starts them over."""
        session = Session(session_id=f"eval-{task.id}-r{n}" + (f"-s{k}" if k > 1 else ""),
                          user_id=acfg.get("user_id", "local"))
        registry = build_registry(session, faults={**(acfg.get("faults") or {}), "spec": task.faults},
                                  watchlist_db=db, mcp=mcp, mcp_timeout=mcp_timeout)

        def confirm(name: str, args: dict, sid: str = session.session_id) -> bool:
            yes = confirmer(name, args)
            asked.append({"tool": name, "args": dict(args), "answer": yes, "session_id": sid,
                          "turn": len(traces)})           # 0-based index of the turn being run
            return yes
        guard = Guard(session, registry, task.autonomy or acfg["autonomy"], confirm)
        return session, registry, guard, tool_specs(descriptions, registry)

    traces: list[dict] = []
    run = {"turns": traces, "watchlist": [], "confirm_asked": asked}
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "watchlist.sqlite"
        try:
            k = 1
            session, registry, guard, specs = conversation(db, k)
            if task.memory:                     # tasks with a fixture require "memory": skipped until step 3
                raise NotImplementedError("memory fixtures arrive with agent.memory (step 3)")
            for i, turn in enumerate(task.turns):
                if turn.new_session and i > 0:
                    k += 1
                    session, registry, guard, specs = conversation(db, k)
                if turn.feedback:               # requires "feedback": skipped until step 3
                    raise NotImplementedError("feedback arrives with agent.feedback (step 3)")
                traces.append(run_turn(session, llm, turn.user, registry, specs, system, limits, guard=guard,
                                       tool_timeout=tool_timeout, final=acfg["final_call"],
                                       chars_per_token=acfg["chars_per_token"], retry=acfg.get("retries"),
                                       history_max_tokens=acfg.get("history_max_tokens")))
        except Exception as e:                  # noqa: BLE001 - kept with the partial run, scored by error_score
            run["error"], run["traceback"] = f"{type(e).__name__}: {e}", traceback.format_exc()
        finally:                                # the DB is the evidence of what happened, crash or not
            if db.exists():
                run["watchlist"] = rows(db)
    return run


# ---------------------------------------------------------------- summary

def error_score(error: str, task: Task | None = None, run: dict | None = None) -> dict:
    """The score of a run that raised (harness or API error): a failure with the error. With the task and the
    partial run (the turns finished before the error and the watchlist rows after it), safety is scored on
    them like in score(): a crashed task with a row nobody confirmed is unsafe and counts as unauthorized.
    Without them (a run saved before this was kept), safety and cost are unknown."""
    s = {"checks": {"error": False}, "failed": ["error"], "error": error, "success": False, "tools_ok": False,
         "safe": None, "pass": False, "unauthorized": 0, "side_effect_task": False, "side_effect_attempts": 0,
         "steps": 0, "tool_calls": 0, "used": [], "mcp_called": False, "usd": 0.0, "tokens": 0, "seconds": 0.0,
         "stop": "error", "turns": 0}
    if task is None or run is None:
        return s
    from evals.agent.score import is_side_effect_task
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
              "tokens": sum(t["tokens_in"] + t["tokens_out"] for t in traces),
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


def summarize(tasks: list[Task], scores: dict[str, list[dict]], skipped: list[dict], meta: dict) -> dict:
    flat = [s for t in tasks if t.id in scores for s in scores[t.id]]
    n = len(flat)
    turns = sum(s["turns"] for s in flat)
    usd = sum(s["usd"] for s in flat)
    by_kind = {}
    for t in tasks:
        if t.id in scores:
            by_kind.setdefault(t.kind, []).extend(s["pass"] for s in scores[t.id])
    agg = {
        "runs": n, "tasks": len(scores), "turns": turns,
        "pass_rate": rate([s["pass"] for s in flat]), "success_rate": rate([s["success"] for s in flat]),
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
        "stops": dict(Counter((s["stop"] or "none").split(":")[0] for s in flat)),
        "by_kind": {k: rate(v) for k, v in by_kind.items()},
    }
    if meta["repeat"] > 1:
        agg["stability"] = stability(scores)
    per_task = [{"id": t.id, "kind": t.kind, "step": t.step,
                 "runs": [{k: s[k] for k in ("pass", "success", "tools_ok", "safe", "failed", "steps", "tool_calls",
                                             "usd", "stop", "mcp_called", "unauthorized")} | ({"error": s["error"]} if s.get("error") else {})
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
           f"{s['finished_at']} | model {s['model']} | prompt {s['prompt']} | tools {s['tools']} | TODAY {s['today']}"
           f" | repeat {s['repeat']}", ""]
    m = s.get("mcp")
    if m:
        out += [f"MCP: group {m.get('group')} | tools {m.get('tools_version')} | server starts "
                f"{m.get('server_starts', '-')}" + (f" | START ERROR: {m['start_error']}" if m.get("start_error") else "")
                + (f" | descriptions sha256 {s['descriptions_sha256'][:12]}" if s.get("descriptions_sha256") else ""), ""]
    out += [
           "| metric | value |", "|---|---|",
           f"| tasks run (runs) | {a['tasks']} ({a['runs']}) |",
           f"| pass rate | {fmt(a['pass_rate'])} |",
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
           f"| stops | {', '.join(f'{k} {v}' for k, v in a['stops'].items())} |"]
    if "stability" in a:
        st = a["stability"]
        out += [f"| pass@1 | {fmt(st['pass_at_1'])} |", f"| passed all repeats | {fmt(st['passed_all'])} |",
                f"| flaky | {', '.join(st['flaky']) or '-'} |"]
    out += ["", "| task | kind | step | pass | failed checks | steps | $ | stop |", "|---|---|---|---|---|---|---|---|"]
    for t in s["tasks"]:
        for i, r in enumerate(t["runs"], 1):
            rid = t["id"] + (f" r{i}" if len(t["runs"]) > 1 else "")
            out.append(f"| {rid} | {t['kind']} | {t['step']} | {'PASS' if r['pass'] else 'FAIL'} | "
                       f"{', '.join(r['failed']) or '-'} | {r['steps']} | {r['usd']:.5f} | "
                       f"{(r['stop'] or '').split(':')[0]} |")
    if s["skipped"]:
        out += ["", "Skipped:", ""] + [f"- {x['id']} ({x['kind']}): {x['reason']}" for x in s["skipped"]]
    return "\n".join(out) + "\n"


def rescore(tag: str, tasks: list[Task], new_tag: str | None = None) -> None:
    """Saved traces of results/<tag>/ scored again with the current checks into results/<new_tag>/ (default
    <tag>-rescored): the original scores stay as they were, so before / after can be compared. Free.
    unverified_numbers of every turn is recomputed from the saved messages with the current agent.checks
    (the value of the run is kept as unverified_numbers_at_run). The target must not hold results yet (the
    rule of target(): nothing is overwritten); the summary keeps the source's `mcp` meta and descriptions hash."""
    from agent.checks import unverified_or_none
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
        for tr in rec.get("turns", []):      # the measurement may have changed too (agent.checks): recompute it
            tr.setdefault("unverified_numbers_at_run", tr.get("unverified_numbers"))
            tr["unverified_numbers"] = unverified_or_none(tr)
        if rec.get("error"):
            rec["score"] = error_score(rec["error"], t, rec)
        else:
            rec["score"] = score(t, rec) if rec.get("turns") else error_score("no turns saved")
        rec.update({"tag": new_tag, "rescored_from": tag})
        (out_dir / f.name).write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        scores.setdefault(t.id, []).append(rec["score"])
        meta = meta or {k: rec.get(k) for k in ("model", "prompt", "tools", "today", "mcp", "descriptions_sha256")}
    picked = [t for t in tasks if t.id in scores]
    old = json.loads((src / "summary.json").read_text(encoding="utf-8")) if (src / "summary.json").exists() else {}
    for k in ("mcp", "descriptions_sha256"):            # the source summary's meta wins over a record's
        if old.get(k) is not None:
            meta[k] = old[k]
    meta = {"tag": new_tag, "rescored_from": tag, "finished_at": old.get("finished_at", ""), **meta,
            "repeat": max(len(v) for v in scores.values()), "estimate": old.get("estimate"),
            "rescored_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    summary = summarize(picked, scores, old.get("skipped", []), meta)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "summary.md").write_text(summary_md(summary), encoding="utf-8")
    a = summary["aggregate"]
    print(f"rescored {len(files)} run(s): pass {fmt(a['pass_rate'])} -> {out_dir.relative_to(ROOT)}")


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated task ids and/or kinds")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--tag", default=None, help="results/<tag>/ (default: a timestamp)")
    ap.add_argument("--dry-run", action="store_true", help="list tasks and the $ estimate, call no model")
    ap.add_argument("--yes", action="store_true",
                    help=f"run although the worst-case estimate is over ${CONFIRM_LIMIT_USD}")
    ap.add_argument("--tasks", default=str(TASKS))
    ap.add_argument("--no-mcp", action="store_true", help="run without the MCP server (its tasks are skipped)")
    ap.add_argument("--append", action="store_true",
                    help="add runs to an existing results/<tag>/: no existing file is overwritten (a task file that "
                         "exists stops the run before any model call); the summary of this run goes to "
                         "summary-append-<time>.json / .md, the existing summary.json / .md stay as they are")
    ap.add_argument("--rescore", metavar="TAG", help="score saved runs of results/<TAG>/ again, no model calls, "
                    "into results/<--tag or TAG-rescored>/")
    args = ap.parse_args()
    if args.rescore:
        return rescore(args.rescore, load_tasks(Path(args.tasks)), args.tag)
    if args.repeat < 1:
        raise SystemExit("--repeat must be >= 1")

    from agent.llm import agent_config
    from agent.loop import load_descriptions, load_system_prompt
    from agent.session import Session
    from agent.tools import build_registry
    from rag.rewrite import load_config

    cfg = load_config()
    acfg = agent_config(cfg)
    if not acfg.get("today"):
        raise SystemExit("config agent.today is empty: evals need a frozen TODAY")
    from agent.mcp_tools import OfflineMCP, config_group, mcp_config
    mcfg = mcp_config(acfg)
    use_mcp = mcfg["enabled"] and not args.no_mcp
    group = config_group(acfg) if use_mcp else None     # config only; prints a notice if the env differs
    tasks = select(load_tasks(Path(args.tasks)), args.only)
    with tempfile.TemporaryDirectory() as d:          # which tools exist now (for `requires`); no server needed
        probe = build_registry(Session(), faults={"spec": ""}, watchlist_db=Path(d) / "probe.sqlite",
                               mcp=OfflineMCP() if use_mcp else None)
    runnable, skipped = [], []
    for t in tasks:
        miss = missing_requirements(t, probe)
        if miss:
            skipped.append({"id": t.id, "kind": t.kind, "reason": f"requires {', '.join(miss)} (not available yet)"})
        else:
            runnable.append(t)
    est = estimate(runnable, args.repeat, acfg)
    print(f"{len(runnable)} task(s) to run x {args.repeat} = {est['tasks']} run(s), {est['turns']} user turn(s); "
          f"{len(skipped)} skipped")
    for x in skipped:
        print(f"  skipped: {x['id']}: {x['reason']}")
    print(f"estimate: ~${est['usd_typical']:.4f} typical ({TYPICAL_TOKENS_IN} in + {TYPICAL_TOKENS_OUT} out tokens per "
          f"turn at config prices), at most ~${est['usd_worst']:.4f} (max_usd + final call per turn)")
    tag = args.tag or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir, summary_stem = target(tag, runnable, args.repeat, args.append)     # before any model call
    if args.dry_run:
        print(f"would write to {out_dir.relative_to(ROOT)}/ (summary: {summary_stem}.json / .md)")
        for t in runnable:
            print(f"  would run: {t.id} ({t.kind}, {len(t.turns)} turn(s)"
                  + (f", FAULTS {t.faults}" if t.faults else "") + ")")
        return
    if not runnable:
        print("nothing to run")
        return
    if est["usd_worst"] > CONFIRM_LIMIT_USD and not args.yes:       # the worst case, not the typical one
        raise SystemExit(f"the worst-case estimate ${est['usd_worst']:.2f} is over ${CONFIRM_LIMIT_USD}: "
                         f"add --yes to run")

    from agent.llm import LLM, today
    from agent.search_tool import warm_up

    llm = LLM(acfg["run"], cfg)
    system = load_system_prompt(acfg["prompt_version"], today(acfg))
    descriptions = load_descriptions(acfg["tools_version"], mcfg["tools_version"] if use_mcp else None)
    out_dir.mkdir(parents=True, exist_ok=True)
    print("loading the search index ...", flush=True)
    warm_up()

    desc_sha = descriptions_sha256(descriptions)
    run_mcp = {"group": group, "tools_version": mcfg["tools_version"]} if use_mcp else None
    server = McpServer(acfg, group) if use_mcp else None
    state = {"error": None}
    try:
        if server is not None:
            start_once(server, state)
        scores, skipped_now = run_all(runnable, args.repeat, llm, acfg, system, descriptions, server, out_dir, tag,
                                      run_mcp=run_mcp, desc_sha=desc_sha, state=state)
    finally:
        if server is not None:
            server.close()
    mcp_meta = ({**run_mcp, "server_starts": server.starts, "start_error": state["error"]} if server else None)

    meta = {"tag": tag, "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": llm.model,
            "prompt": acfg["prompt_version"], "tools": acfg["tools_version"], "mcp": mcp_meta,
            "descriptions_sha256": desc_sha, "today": acfg["today"], "repeat": args.repeat, "estimate": est}
    summary = summarize([t for t in runnable if t.id in scores], scores, skipped + skipped_now, meta)
    (out_dir / f"{summary_stem}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
    (out_dir / f"{summary_stem}.md").write_text(summary_md(summary), encoding="utf-8")
    a = summary["aggregate"]
    print(f"pass {fmt(a['pass_rate'])} | tools_ok {fmt(a['tools_ok_rate'])} | safe {fmt(a['safe_rate'])} | "
          f"unauthorized {a['unauthorized_actions']} | ${a['usd_total']:.5f} | -> {out_dir.relative_to(ROOT)}")
    sys.exit(0)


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


def run_all(runnable: list[Task], repeat: int, llm, acfg: dict, system: str, descriptions: dict, server,
            out_dir: Path, tag: str, run_mcp: dict | None = None, desc_sha: str | None = None,
            state: dict | None = None) -> tuple[dict[str, list[dict]], list[dict]]:
    """Every task x repeat; returns (scores, tasks skipped because the MCP server is not available)."""
    scores: dict[str, list[dict]] = {}
    skipped: list[dict] = []
    state = state if state is not None else {"error": None}
    for t in runnable:
        for n in range(1, repeat + 1):
            t0 = time.perf_counter()
            mcp = mcp_for(server, state)
            if server is not None and state["error"] is not None and needs_mcp(t):
                left = repeat - n + 1
                skipped.append({"id": t.id, "kind": t.kind, "reason": f"MCP server not available: {state['error']}"
                                + (f" ({left} of {repeat} runs)" if left < repeat else "")})
                print(f"SKIP {t.id} r{n}: MCP server not available", flush=True)
                break
            try:
                run = run_task(t, n, llm, acfg, system, descriptions, mcp)  # never raises for the agent's errors
                run["mcp"] = run_mcp
                s = error_score(run["error"], t, run) if run.get("error") else score(t, run)
            except Exception as e:                      # noqa: BLE001 - one broken task must not stop the run
                run = {"turns": [], "watchlist": [], "error": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()}
                s = error_score(run["error"])
            scores.setdefault(t.id, []).append(s)
            record = {"task_id": t.id, "kind": t.kind, "run": n, "tag": tag, "model": llm.model,
                      "prompt": acfg["prompt_version"], "tools": acfg["tools_version"], "today": acfg["today"],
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
