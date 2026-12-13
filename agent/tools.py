"""Tool registry for the agent loop: build_registry(session) gives the tools of one agent session.

A registry maps a tool name to Tool(args, out, fn, meta):
    args - Pydantic model of the arguments (subclass of Args: extra fields are rejected)
    out  - Pydantic model of the result (extra="forbid" too): the loop (agent.loop.execute) validates every
           return value against it, so a changed or missing field is a "schema" error in the trace, never a
           silent None in the answer. The tool itself returns a plain dict (or a model) and does not validate.
    fn   - callable(args_model) -> dict | BaseModel
    meta - {"safe": bool, "side_effect": bool, "idempotent": bool, "brief": callable | None, and for side-effect
           tools "ask_user", "taint_fields", "key_fields" (tuples of argument names, see agent.guard)}:
           safe = no side effects, may be retried; idempotent = a repeat with the same arguments does not
           repeat the effect (the write tool), so it may be retried too; side_effect = goes through the guard.
           Retries (agent.loop.execute) are only for safe or idempotent tools, only on transient errors
           (timeout, 503, 429, ConnectionError).
           brief(result_dict, chars) -> list[str]: one line per item of a result (label, title, ... and at most
           `chars` characters of text), for the partial answer when a limit stops the agent. Without it the
           loop shows the result JSON cut to `chars`.
           ask_user: parameters only the user can give: missing -> "missing_param", the model asks the user;
           taint_fields: values that must come from the user's words (agent.guard taint check);
           key_fields: normalized arguments that identify the logical call (idempotency key, confirmation cache).
           finalize(result, check) -> validated result: optional; runs in the loop's thread on the result of
           the attempt that is returned to the model (never on an abandoned, timed-out one) and must call
           check(result) (the output contract); search_docs gives its [Sn] labels here.
           model_view(text) -> text: optional (HW4 C5); the text the MODEL gets of an ok result (after redact,
           before doc_check); the trace's tool_calls keep the full result (search_docs compact format).
           agent.faults.wrap_registry adds meta["faults"] (the injected faults) when FAULTS is set.
           guarded: the tool is not a side effect (nobody confirms it) but still goes through the guard, and does
           not run without one (remember_fact: agent.guard.Guard.memory_check); memory_write: its calls go to
           trace["memory_writes"]; taint_text_fields: free-text arguments in which every named ticker / company
           must come from the user's own messages.

Tool descriptions the model sees are NOT here: they live in prompts/tools-<version>.json (local tools) and
prompts/mcp-tools-<version>.json (MCP tools; the same file the server serves).
meta["mcp"] = True marks the tools served by the MCP server (agent.mcp_tools); the trace copies it per call.
"""
from typing import Callable, NamedTuple

from pydantic import BaseModel, ConfigDict


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Out(BaseModel):
    """Base of tool result models: an unexpected field is an error, as a missing one is."""
    model_config = ConfigDict(extra="forbid")


class Tool(NamedTuple):
    args: type[Args]
    out: type[BaseModel]
    fn: Callable
    meta: dict


Registry = dict[str, Tool]
SEARCH_FORMATS = ("full", "compact")    # config agent.search_format / the eval runner's --search-format (HW4 C5)


def make_tool(args: type[Args], out: type[BaseModel], fn: Callable, *, safe: bool = True,
              side_effect: bool = False, idempotent: bool = False, brief: Callable | None = None,
              **extra) -> Tool:
    """Input AND output schema are required (CLAUDE.md: Pydantic on both sides of every tool).
    extra: further meta (ask_user, taint_fields, key_fields for side-effect tools)."""
    if safe and side_effect:
        raise ValueError("a tool with a side effect is not safe")
    return Tool(args, out, fn, {"safe": safe, "side_effect": side_effect, "idempotent": idempotent, "brief": brief,
                                **extra})


def retryable(tool: Tool) -> bool:
    """Retried on transient errors: no side effects, or a repeat does not repeat the effect."""
    return bool(tool.meta.get("safe") or tool.meta.get("idempotent"))


def side_effects(registry: Registry) -> set[str]:
    return {name for name, t in registry.items() if t.meta.get("side_effect")}


def build_registry(session=None, faults: dict | None = None, watchlist_db=None, mcp=None,
                   mcp_timeout: float | None = None, search_format: str = "full") -> Registry:
    """Tools of one conversation (agent.session.Session). State that must not leak between sessions (eval
    tasks), such as the [Sn] labels and the idempotency key's session_id / user_turn_id, lives in `session`;
    heavy shared state (the search index) is per process.

    watchlist_db: SQLite file of add_to_watchlist; None = config agent.watchlist_db (evals pass a temp file).
    remember_fact is added when session.memory holds an agent.memory.MemoryStore (the CLI: config agent.memory.db;
    evals: a temp file per task); a session without memory has no such tool (older prompt/tool versions).
    Every tool goes through agent.faults.wrap_registry (env FAULTS; `faults` = config agent.faults settings
    hang_s / retry_after_s), so the MCP tools get the same fault injection.

    mcp: a started agent.mcp_client.MCPClient (or agent.mcp_tools.OfflineMCP for a registry that is only
    inspected): adds list_sources, get_opinions, get_post (agent.mcp_tools); None = no MCP tools.
    mcp_timeout: how long one MCP call waits; None = config tool_timeout_s + agent.mcp.call_timeout_margin_s.
    Pass the tool timeout you give the loop + the margin when it differs (an eval task's tool_timeout_s).
    search_format (config agent.search_format; HW4 C5): "full" = the model gets the search_docs result as the trace
    keeps it; "compact" = search_docs gets meta["model_view"] = agent.search_tool.compact_view (the model's copy
    without doc_id / chunk_id / section / url; the trace keeps the full result). Anything else: ValueError."""
    from agent.faults import wrap_registry
    from agent.search_tool import SearchArgs, SearchResult, brief_hits, compact_view, label_hits, search_docs
    from agent.session import Session
    from agent.watchlist import KEY_FIELDS, WatchlistArgs, WatchlistResult, add_to_watchlist, brief_watchlist

    if search_format not in SEARCH_FORMATS:
        raise ValueError(f"search_format {search_format!r} is not one of {', '.join(SEARCH_FORMATS)}")
    view = {"model_view": compact_view} if search_format == "compact" else {}
    session = session if session is not None else Session()
    if watchlist_db is None:
        from pathlib import Path

        from agent.llm import agent_config
        watchlist_db = Path(__file__).resolve().parent.parent / agent_config()["watchlist_db"]
    registry = {
        "search_docs": make_tool(SearchArgs, SearchResult, search_docs, safe=True, side_effect=False,
                                 brief=brief_hits, finalize=lambda r, check: label_hits(r, session, check),
                                 **view),
        "add_to_watchlist": make_tool(WatchlistArgs, WatchlistResult,
                                      lambda a: add_to_watchlist(a, session, watchlist_db),
                                      safe=False, side_effect=True, idempotent=True, brief=brief_watchlist,
                                      ask_user=("ticker",), taint_fields=("ticker",), key_fields=KEY_FIELDS),
    }
    if session.memory is not None:              # long-term memory (agent.memory): a write, guarded, not confirmed
        from agent.memory_tool import RememberArgs, RememberResult, brief_memory, remember_fact
        registry["remember_fact"] = make_tool(RememberArgs, RememberResult, lambda a: remember_fact(a, session),
                                              safe=False, side_effect=False, idempotent=False, brief=brief_memory,
                                              guarded=True, memory_write=True, taint_text_fields=("text", "key"))
    if mcp is not None:
        from agent.llm import agent_config
        from agent.mcp_tools import mcp_config, mcp_registry
        if mcp_timeout is None:
            acfg = agent_config()
            mcp_timeout = acfg["tool_timeout_s"] + mcp_config(acfg)["call_timeout_margin_s"]
        registry.update(mcp_registry(mcp, session, mcp_timeout))
    return wrap_registry(registry, **(faults or {}))
