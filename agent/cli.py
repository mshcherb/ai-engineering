"""Agent CLI.

    python -m agent.cli --ask "Что пишут про NVDA?"   # one question: steps + answer
    python -m agent.cli                               # REPL: one session, each line is a new user turn
                                                      # (history = questions + answers, [Sn] labels and the taint check span the turns)
    python -m agent.cli --max-steps 2 --prompt agent_v1
    python -m agent.cli --autonomy read_only          # side effects: read_only | confirm (default) | auto
    echo y | python -m agent.cli --ask "Добавь NVDA в watchlist"   # the confirmation reads stdin (default: no)
    FAULTS=503 python -m agent.cli --ask "..."        # fault injection (agent/faults.py, config agent.faults)
    python -m agent.cli --no-mcp                      # without the MCP server (no opinion tools)
    MCP_CLIENT_GROUP=premium python -m agent.cli      # the access group the MCP server is started with

One MCP server (mcp_server, over stdio) per process, started after ensure_db (config agent.mcp) and closed on
exit, Ctrl-C or an error; its stderr goes to agent.mcp.server_log, not to this terminal. If it cannot start (DB
build, spawn, Ctrl-C), one line with advice and exit code 2 (130 for Ctrl-C), no traceback. In the REPL it is
pinged before every turn and restarted if it died (one printed line).
"""
import argparse
import os
import sys

from agent.llm import LLM, agent_config, today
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
    session = Session(user_id=acfg.get("user_id", "local"))      # one session for the whole REPL
    registry = build_registry(session, faults=acfg.get("faults"), watchlist_db=args.db, mcp=mcp,
                              mcp_timeout=acfg["tool_timeout_s"] + mcfg["call_timeout_margin_s"])
    guard = Guard(session, registry, args.autonomy, stdin_confirm)
    specs = tool_specs(load_descriptions(args.tools, mcfg["tools_version"] if mcp else None), registry)
    system = load_system_prompt(args.prompt, today(acfg))
    limits = {**acfg["limits"], "max_steps": args.max_steps}
    llm = LLM(args.run, cfg)

    def ask(question: str):
        print(show(run_turn(session, llm, question, registry, specs, system, limits, guard=guard,
                            tool_timeout=acfg["tool_timeout_s"], final=acfg["final_call"],
                            chars_per_token=acfg["chars_per_token"], retry=acfg.get("retries"),
                            history_max_tokens=acfg.get("history_max_tokens"))), flush=True)

    print("loading the search index ...", flush=True)
    warm_up()
    print(f"model {llm.model} | prompt {args.prompt} | tools {', '.join(registry) or 'none'}"
          f" | max_steps {limits['max_steps']} | autonomy {args.autonomy}"
          + (f" | FAULTS {os.environ['FAULTS']}" if os.environ.get("FAULTS") else ""))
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
        if mcp is not None:
            ensure_alive(mcp)
        ask(q)


if __name__ == "__main__":
    main()
