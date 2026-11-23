"""Agent CLI.

    python -m agent.cli --ask "Что пишут про NVDA?"   # one question: steps + answer
    python -m agent.cli                               # REPL: one session, each line is a new user turn
                                                      # (history = questions + answers, [Sn] labels and the taint check span the turns)
    python -m agent.cli --max-steps 2 --prompt agent_v1
    python -m agent.cli --autonomy read_only          # side effects: read_only | confirm (default) | auto
    echo y | python -m agent.cli --ask "Добавь NVDA в watchlist"   # the confirmation reads stdin (default: no)
    FAULTS=503 python -m agent.cli --ask "..."        # fault injection (agent/faults.py, config agent.faults)
"""
import argparse
import os

from agent.llm import LLM, agent_config, today
from agent.guard import AUTONOMY, Guard, stdin_confirm
from agent.loop import load_descriptions, load_system_prompt, run_turn, show, tool_specs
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
    args = p.parse_args()

    session = Session(user_id=acfg.get("user_id", "local"))      # one session for the whole REPL
    registry = build_registry(session, faults=acfg.get("faults"), watchlist_db=args.db)
    guard = Guard(session, registry, args.autonomy, stdin_confirm)
    specs = tool_specs(load_descriptions(args.tools), registry) if registry else []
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
        ask(q)


if __name__ == "__main__":
    main()
