"""Agent CLI.

    python -m agent.cli --ask "Что пишут про NVDA?"   # one question: steps + answer
    python -m agent.cli                               # REPL: one session, each line is a new user turn
                                                      # (history = questions + answers, [Sn] labels and the taint check span the turns)
    python -m agent.cli --max-steps 2 --prompt agent_v1
    python -m agent.cli --autonomy read_only          # side effects: read_only | confirm (default) | auto
    echo y | python -m agent.cli --ask "Добавь NVDA в watchlist"   # the confirmation reads stdin (default: no)
    FAULTS=503 python -m agent.cli --ask "..."        # fault injection (agent/faults.py, config agent.faults)
    python -m agent.cli --no-mcp                      # without the MCP server (no opinion tools)
    python -m agent.cli --no-memory                   # without long-term memory (no remember_fact, no memory block)

Long-term memory (agent.memory, config agent.memory.db): the facts of config agent.user_id persist between runs;
the REPL commands /memory (list the active facts) and /forget <key> (delete a fact; the user's own decision, not
a tool of the model) work on it.
Feedback (agent.feedback) on the LAST answer of the REPL session: /up, /down (a rating: only a log line),
/down <correction> or /fix <correction> (a `correction` fact in memory, used from the next turn on, in this and
later sessions); every feedback is one candidate line in evals/agent/feedback_candidates.jsonl (--feedback-log),
never added to the task set automatically.
    MCP_CLIENT_GROUP=premium python -m agent.cli      # the access group the MCP server is started with

One MCP server (mcp_server, over stdio) per process, started after ensure_db (config agent.mcp) and closed on
exit, Ctrl-C or an error; its stderr goes to agent.mcp.server_log, not to this terminal. If it cannot start (DB
build, spawn, Ctrl-C), one line with advice and exit code 2 (130 for Ctrl-C), no traceback. In the REPL it is
pinged before every turn and restarted if it died (one printed line).
"""
import argparse
from datetime import date
import os
import sys

from agent.llm import LLM, agent_config
from agent.guard import AUTONOMY, Guard, stdin_confirm
from agent.loop import load_descriptions, load_system_prompt, run_turn, show, tool_specs
from agent.mcp_client import MCPConnectionError
from agent.search_tool import warm_up
from agent.session import Session
from agent.tools import build_registry
from rag.rewrite import load_config


def main():
    cfg = load_config()
    acfg = agent_config(cfg)
    p = argparse.ArgumentParser()
    p.add_argument("--ask", help="one question; without it a REPL starts")
    p.add_argument("--prompt", default=acfg["prompt_version"], help="system prompt version (prompts/<name>.md)")
    p.add_argument("--tools", default=acfg["tools_version"], help="tool descriptions (prompts/tools-<v>.json)")
    p.add_argument("--run", default=acfg["run"], help="run name from config.yaml `runs:`")
    p.add_argument("--max-steps", type=int, default=acfg["limits"]["max_steps"])
    p.add_argument("--autonomy", choices=AUTONOMY, default=acfg["autonomy"], help="side effects (config agent.autonomy)")
    p.add_argument("--db", default=acfg["watchlist_db"], help="watchlist SQLite file")
    p.add_argument("--no-mcp", action="store_true", help="run without the MCP server (config agent.mcp.enabled)")
    p.add_argument("--no-memory", action="store_true", help="run without long-term memory")
    p.add_argument("--memory-db", default=None, help="memory SQLite file (default config agent.memory.db)")
    p.add_argument("--today", type=iso_day, default=None, metavar="YYYY-MM-DD",
                   help="the agent's date (system prompt and memory clock); default the real date. Config "
                        "agent.today is the frozen date of the eval runner only")
    p.add_argument("--feedback-log", default=None,
                   help="feedback candidates JSONL (default evals/agent/feedback_candidates.jsonl)")
    args = p.parse_args()

    from agent.mcp_tools import McpServer, mcp_config
    mcfg = mcp_config(acfg)
    use_mcp = mcfg["enabled"] and not args.no_mcp
    mcp = McpServer(acfg, message="MCP server did not answer: restarted it") if use_mcp else None
    try:
        if mcp is not None:
            start_or_exit(mcp, mcfg)
        run(args, cfg, acfg, mcfg, mcp)
    except KeyboardInterrupt:                   # Ctrl-C during an answer: leave quietly, the server is closed below
        print("\ninterrupted")
    finally:
        if mcp is not None:
            mcp.close()


def iso_day(value: str) -> str:
    """argparse type of --today: a real calendar date YYYY-MM-DD."""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date YYYY-MM-DD: {value!r}") from None


def cli_today(args) -> str:
    """The CLI's date: --today, else the real date (review 1 of step 3, R8: config agent.today is frozen for the
    eval runner; the CLI must not answer "today" with it). The system prompt and the memory clock get the same
    value."""
    return getattr(args, "today", None) or date.today().isoformat()


def cli_clock(args):
    """The CLI's date as a clock, read once per turn (review 2 of step 3, R7: a REPL left open past midnight
    must not keep yesterday's date): --today is fixed, else the real date at the time of the call. The system
    prompt of a turn, the memory clock and the session's TODAY (agent.search_tool: which policy version is in
    force) read the same clock."""
    return lambda: cli_today(args)


def one_line(e: BaseException) -> str:
    text = " ".join(str(e).split()) or type(e).__name__
    return text if len(text) <= 300 else text[:297] + "..."


def start_or_exit(mcp, mcfg: dict) -> None:
    """Start the MCP server; on failure one line with advice on stderr and SystemExit (2, or 130 for Ctrl-C)."""
    try:
        mcp.get()
    except KeyboardInterrupt:
        print("\ninterrupted while starting the MCP server (use --no-mcp to run without it)", file=sys.stderr)
        raise SystemExit(130) from None
    except Exception as e:                      # noqa: BLE001 - DB build or spawn: any error, one line, no traceback
        reason = one_line(e).removeprefix("MCP server did not start: ")
        if not isinstance(e, MCPConnectionError):
            reason = f"{type(e).__name__}: {reason}"            # a DB build error: say which
        print(f"MCP server did not start: {reason}. Check the opinions DB with `make mcp-db` "
              f"(rebuild: ARGS=--force) and the server log {mcfg['server_log']}, or run with --no-mcp.",
              file=sys.stderr)
        raise SystemExit(2) from None


def ensure_alive(mcp) -> None:
    """Before a REPL turn: ping the server, restart it if it died; a failed restart is reported, and the turn runs
    anyway (the opinion tools then fail as `unavailable`)."""
    try:
        mcp.get()
    except Exception as e:                      # noqa: BLE001
        print(f"MCP server could not be restarted: {one_line(e)} (opinion tools are unavailable this turn)")


def run(args, cfg: dict, acfg: dict, mcfg: dict, mcp) -> None:
    from agent.memory import MemoryStore
    clock = cli_clock(args)                     # one clock for the system prompt, memory and the session, per turn
    memory = None if args.no_memory else MemoryStore.from_config(acfg, args.memory_db, today=clock)
    session = Session(user_id=acfg.get("user_id", "local"), memory=memory,   # one session for the whole REPL
                      today=clock)
    registry = build_registry(session, faults=acfg.get("faults"), watchlist_db=args.db, mcp=mcp,
                              mcp_timeout=acfg["tool_timeout_s"] + mcfg["call_timeout_margin_s"])
    guard = Guard(session, registry, args.autonomy, stdin_confirm)
    specs = tool_specs(load_descriptions(args.tools, mcfg["tools_version"] if mcp else None), registry)
    limits = {**acfg["limits"], "max_steps": args.max_steps}
    llm = LLM(args.run, cfg)
    from agent.feedback import DEFAULT_LOG
    fb = {"last": None, "log": args.feedback_log or DEFAULT_LOG,
          "versions": {"prompt": args.prompt, "tools": args.tools, "mcp_tools": mcfg["tools_version"] if mcp else None}}

    def ask(question: str):
        system = load_system_prompt(args.prompt, clock())       # today's date of THIS turn
        trace = run_turn(session, llm, question, registry, specs, system, limits, guard=guard,
                         tool_timeout=acfg["tool_timeout_s"], final=acfg["final_call"],
                         chars_per_token=acfg["chars_per_token"], retry=acfg.get("retries"),
                         history_max_tokens=acfg.get("history_max_tokens"),
                         history_summary_chars=acfg.get("history_summary_max_chars"))
        fb["last"] = trace
        print(show(trace), flush=True)

    print("loading the search index ...", flush=True)
    warm_up()
    print(f"model {llm.model} | prompt {args.prompt} | tools {', '.join(registry) or 'none'}"
          f" | max_steps {limits['max_steps']} | autonomy {args.autonomy}"
          + (f" | FAULTS {os.environ['FAULTS']}" if os.environ.get("FAULTS") else "")
          + (f" | memory {memory.path} ({len(memory.active(session.user_id))} fact(s), /memory, /forget <key>,"
             f" /up, /down [correction])"
             if memory else " | memory off"))
    if mcp is not None:
        c = mcp.client
        print(f"MCP server {c.server_info.get('name')} {c.server_info.get('version')} | group {c.group} | "
              f"tools {', '.join(t['name'] for t in c.list_tools())} | stderr -> {mcfg['server_log']}")
    else:
        print("MCP: off")
    if args.ask:
        return ask(args.ask)
    print("Empty line or Ctrl-D to exit.")
    while True:
        try:
            q = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not q:
            break
        if q.startswith("/"):
            if q.split()[0] in FEEDBACK_COMMANDS:
                print(feedback_command(q, session, memory, fb["last"], fb["log"], fb["versions"]))
            else:
                print(command(q, memory, session.user_id))
            continue
        if mcp is not None:
            ensure_alive(mcp)
        ask(q)


def command(line: str, memory, user_id: str) -> str:
    """REPL commands: /memory lists the active facts, /forget <key> deletes every fact of that key. Not tools:
    only the user decides what to forget."""
    cmd, _, arg = line.strip().partition(" ")
    if memory is None and cmd in ("/memory", "/forget"):
        return "memory is off (--no-memory)"
    if cmd == "/memory":
        facts = memory.active(user_id)
        if not facts:
            return "memory: no facts"
        return "\n".join(f"  [{f.type}] {f.key}: {f.text} (written {f.created_at}, expires {f.expires_at}, "
                         f"{f.source})" for f in facts)
    if cmd == "/forget":
        key = arg.strip()
        if not key:
            return "usage: /forget <key>  (keys: /memory)"
        n = memory.forget(user_id, key)
        return f"forgot {key}: {n} row(s) deleted" if n else f"no fact with key {key!r} (keys: /memory)"
    return HELP


HELP = ("commands: /memory, /forget <key>; feedback on the last answer: /up, /down, /down <correction>, "
        "/fix <correction> (stored in memory, used from the next answer on); an empty line exits")
FEEDBACK_COMMANDS = ("/up", "/down", "/fix")


def feedback_command(line: str, session, memory, last: dict | None, log_path, versions: dict | None = None,
                     now: str | None = None) -> str:
    """/up, /down [text], /fix <text> on the LAST answer of the session (agent.feedback.apply_feedback): what was
    stored, or why nothing was (no answer yet, a correction over the limit, ...)."""
    from datetime import datetime, timezone
    from agent.feedback import FeedbackError, apply_feedback
    cmd, _, text = line.strip().partition(" ")
    text = text.strip() or None
    if cmd == "/fix" and not text:
        return "usage: /fix <correction>  (e.g. /fix Пиши суммы в миллионах, как в таблице отчёта)"
    if cmd == "/up" and text:
        return "/up takes no text; a correction goes with /down <text> or /fix <text>"
    if last is None:
        return "no answer yet: ask a question first, then /up, /down or /fix"
    rating = "up" if cmd == "/up" else "down"
    try:
        r = apply_feedback(session, memory, last, rating, text,
                           now or datetime.now(timezone.utc).isoformat(timespec="seconds"), log_path, versions)
    except FeedbackError as e:
        return f"Отзыв не принят: {e}"
    return r.message


if __name__ == "__main__":
    main()
