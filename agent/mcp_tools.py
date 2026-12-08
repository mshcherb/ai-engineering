"""The MCP server's tools in the agent's registry, and the server's lifecycle for the CLI and the eval runner.

    client = start_mcp(acfg)                                   # ensure_db + spawn the server (config agent.mcp)
    registry = build_registry(session, ..., mcp=client)        # + list_sources, get_opinions, get_post
    ...
    client.close()

The tools are ordinary registry entries (agent.tools.Tool): the same agent.loop.execute (input validation,
the output check, retries for safe tools only, timeouts, the request deadline, max_repeats) and the same
agent.faults.wrap_registry (FAULTS=429:get_opinions, schema:get_opinions) as search_docs. Only the function
differs: it sends the validated arguments to the server through agent.mcp_client.MCPClient. Each MCP tool has a
sync fn (MCPClient.call) and an async meta["afn"] (MCPClient.acall); agent.loop.run_tool awaits afn on its own
event loop (no executor thread), and agent.faults wraps both.

Models: the agent uses the server's own Pydantic models (mcp_server.tools: input AND output, extra="forbid").
Server and agent are one repo, so importing them is one source of truth that cannot drift; building models from
the advertised JSON schemas at runtime would only re-create the same models less precisely (no date type, no
upper-casing of tickers). The agent checks every result against the output model itself (execute), so a
FAULTS=schema result is a "schema" error in the trace, whatever the transport did.

Descriptions: prompts/mcp-tools-<agent.mcp.tools_version>.json, the same file the server serves (the client
starts the server with MCP_TOOLS_VERSION set to that version), merged into the specs by agent.loop.load_descriptions.

Timeouts: the tool function waits call_timeout = the loop's tool timeout + call_timeout_margin_s, so the loop's
ToolTimeout (asyncio.wait_for in agent.loop.run_tool) always decides. For afn the loop's timeout cancels the
awaiting coroutine and with it the request in the client's loop; a sync fn in a worker thread ends at most the
margin later (MCPTimeout cancels the request), so threads do not pile up.

Errors (agent.mcp_client): MCPForbidden -> error_kind "forbidden" (never retried), MCPNotFound -> "not_found",
MCPBadRequest -> "bad_args", MCPTimeout / MCPConnectionError -> transient: retried, then "unavailable".
"""
import asyncio
import os
import time
from pathlib import Path

from agent.mcp_client import MCPClient, MCPConnectionError
from agent.tools import Tool, make_tool
from mcp_server.tools import (GetOpinionsArgs, GetOpinionsOut, GetPostArgs, GetPostOut, ListSourcesArgs,
                              ListSourcesOut)

ROOT = Path(__file__).resolve().parent.parent
MCP_TOOLS = ("list_sources", "get_opinions", "get_post")
MCP_ARGS = {"list_sources": ListSourcesArgs, "get_opinions": GetOpinionsArgs, "get_post": GetPostArgs}
DEFAULTS = {"enabled": True, "tools_version": "v1", "group": "basic", "db": "data/mcp/opinions.sqlite",
            "server_log": "data/mcp/server.log", "start_timeout_s": 30, "call_timeout_margin_s": 2}


def mcp_config(acfg: dict) -> dict:
    return {**DEFAULTS, **(acfg.get("mcp") or {})}


def mcp_group(acfg: dict, use_env: bool = True) -> str:
    """The server's access group. The CLI (use_env=True): env MCP_CLIENT_GROUP of this process, else config
    agent.mcp.group. The eval runner and lint (use_env=False): config agent.mcp.group only, so a shell variable
    cannot change what an eval measures (like FAULTS, which the runner also takes only from the task)."""
    return (os.environ.get("MCP_CLIENT_GROUP") if use_env else None) or mcp_config(acfg)["group"]


def config_group(acfg: dict, notice=print, who: str = "eval") -> str:
    """mcp_group(acfg, use_env=False), with a one-line notice when the env MCP_CLIENT_GROUP is set and differs."""
    group = mcp_group(acfg, use_env=False)
    env = os.environ.get("MCP_CLIENT_GROUP")
    if env and env != group:
        notice(f"{who}: env MCP_CLIENT_GROUP={env!r} ignored, the MCP group comes from config agent.mcp.group "
               f"({group!r})")
    return group


class MCPToolsMismatch(MCPConnectionError):
    """The server's tools/list does not match the agent's registry models (names or input schemas): a server of
    another version, or a model changed on one side only. A startup error, never a silent drift."""


def strip_descriptions(schema):
    """A JSON schema without "description" texts (the server adds the argument descriptions of the JSON file;
    the agent's models have none), so only the structure is compared."""
    if isinstance(schema, dict):
        return {k: strip_descriptions(v) for k, v in schema.items() if not (k == "description" and isinstance(v, str))}
    if isinstance(schema, list):
        return [strip_descriptions(v) for v in schema]
    return schema


def tools_mismatch(server_tools: list[dict]) -> list[str]:
    """Differences between the server's tools/list and the local registry models (MCP_ARGS): names, input
    schemas. Empty = they match."""
    got = {t["name"]: t for t in server_tools}
    problems = []
    if set(got) != set(MCP_ARGS):
        problems.append(f"tools {sorted(got)} != expected {sorted(MCP_ARGS)}")
    for name, model in MCP_ARGS.items():
        if name in got and strip_descriptions(got[name]["input_schema"]) != \
                strip_descriptions(model.model_json_schema()):
            problems.append(f"{name}: inputSchema differs from {model.__name__}")
    return problems


def check_tools(client: MCPClient) -> None:
    """After start: the server's tools must be the ones the registry models describe (else close, raise)."""
    try:
        problems = tools_mismatch(client.list_tools(timeout=10))
    except BaseException:
        client.close()
        raise
    if problems:
        client.close()
        raise MCPToolsMismatch("MCP server did not start: its tools/list does not match the agent's models: "
                               + "; ".join(problems))


def start_mcp(acfg: dict, group: str | None = None) -> MCPClient:
    """ensure_db, then a started client (the server's stderr goes to agent.mcp.server_log) whose tools/list was
    checked against the registry models (check_tools). group: None = mcp_group(acfg) (env > config)."""
    from mcp_server.build_db import ensure_db
    m = mcp_config(acfg)
    db = ensure_db(ROOT / m["db"])
    client = MCPClient(group or mcp_group(acfg), env={"MCP_DB_PATH": str(db), "MCP_TOOLS_VERSION": m["tools_version"]},
                       start_timeout=m["start_timeout_s"], errlog_path=ROOT / m["server_log"])
    client.start()
    check_tools(client)
    return client


class McpServer:
    """A restartable MCP client for the CLI REPL, the eval runner and the long-running API / worker processes:
    started by get() on first use, and restarted by get() when it no longer answers a ping (the server process
    died). The registry may be bound to the McpServer itself (call() goes to the current client), so a restart
    needs no new registry.

    acall (the async path of the API and the worker): on MCPConnectionError ONE restart (get() in a thread) and ONE
    retry. The restart is single-flight (an asyncio.Lock: callers that failed on the same dead client share one
    restart, a caller that finds a newer client just retries on it) and backs off after a failed restart
    (RESTART_BACKOFF_S, doubling up to RESTART_BACKOFF_MAX_S): within the backoff a call fails at once instead
    of spawning again. A failed restart leaves client None (api.runtime.AgentRuntime.status: "mcp: unavailable")."""

    RESTART_BACKOFF_S = 1.0
    RESTART_BACKOFF_MAX_S = 30.0

    def __init__(self, acfg: dict, notice=print, message: str = "MCP server does not answer: restarting it",
                 group: str | None = None):
        """group: the access group to start the server with; None = mcp_group(acfg) (env > config, the CLI)."""
        self.acfg, self.client, self.starts, self.group = acfg, None, 0, group
        self.notice, self.message = notice, message
        self._locks: dict = {}                  # event loop -> asyncio.Lock (a Lock must not cross loops)
        self._failed_restarts = 0
        self._next_restart = 0.0                # time.monotonic() before which no new restart is tried

    def get(self) -> MCPClient:
        """The running client; raises what start_mcp raises (MCPConnectionError, a DB build error)."""
        if self.client is not None and not self.client.ping(timeout=5):
            self.notice(self.message)
            self.client.close()
            self.client = None
        if self.client is None:
            self.client = start_mcp(self.acfg, **({"group": self.group} if self.group else {}))
            self.starts += 1
        return self.client

    def call(self, name: str, args: dict, timeout: float) -> dict:
        if self.client is None:
            raise MCPConnectionError("the MCP server is not running (its restart failed)")
        return self.client.call(name, args, timeout)

    async def acall(self, name: str, args: dict, timeout: float) -> dict:
        client = self.client
        if client is not None:
            try:
                return await client.acall(name, args, timeout)
            except MCPConnectionError:
                pass                            # the server is gone: one restart, one retry
        client = await self._restart(client)
        return await client.acall(name, args, timeout)

    def _lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            self._locks = {loop: (lock := asyncio.Lock())}      # the old loops are gone (one loop per process)
        return lock

    async def _restart(self, failed) -> MCPClient:
        """Single-flight restart after `failed` (the client that raised, or None) -> the client to retry on."""
        async with self._lock():
            if self.client is not None and self.client is not failed:
                return self.client                              # another caller restarted it meanwhile
            if time.monotonic() < self._next_restart:
                raise MCPConnectionError("the MCP server is not running (restart backing off)")
            try:
                client = await asyncio.to_thread(self.get)      # ping -> close -> start_mcp (blocking)
            except Exception:
                self._failed_restarts += 1
                delay = min(self.RESTART_BACKOFF_MAX_S, self.RESTART_BACKOFF_S * 2 ** (self._failed_restarts - 1))
                self._next_restart = time.monotonic() + delay
                self.notice(f"MCP server restart failed; next try in {delay:.0f} s or later")
                raise
            self._failed_restarts, self._next_restart = 0, 0.0
            return client

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None


class OfflineMCP:
    """A client stand-in without a server: the registry gets the MCP tools (lint, `requires` of the eval runner,
    tool specs), every call fails like a dead server. Never used to answer a question."""

    def call(self, name: str, args: dict, timeout: float) -> dict:
        raise MCPConnectionError("the MCP server is not started (offline registry)")

    async def acall(self, name: str, args: dict, timeout: float) -> dict:
        raise MCPConnectionError("the MCP server is not started (offline registry)")


# ---------------------------------------------------------------- citations and partial answers

def opinions_finalize(session):
    """meta["finalize"] of get_opinions: check the output contract, then remember the returned posts (only for
    the attempt the model gets: a schema error remembers none)."""
    def finalize(result, check):
        checked = check(result)
        with session.lock:
            session.post_ids.update(o["post_id"] for o in checked["opinions"])
        return checked
    return finalize


def post_finalize(session):
    def finalize(result, check):
        checked = check(result)
        with session.lock:
            session.post_ids.add(checked["post_id"])
        return checked
    return finalize


def brief_opinions(result: dict, chars: int) -> list[str]:
    lines = []
    for o in result.get("opinions", []):
        head = f"[{o['label']}] {o['source']} {o['date']} {o['ticker']} {o['sentiment'] or '-'}"
        text = " ".join((o.get("text") or "").split())[:chars] if chars > 0 else ""
        lines.append(f"{head}: {text}" if text else head)
    if result.get("hidden"):
        lines.append(f"{result['hidden']} opinion(s) from restricted sources hidden")
    return lines or [f"no opinions about {result.get('ticker')}"]


def brief_post(result: dict, chars: int) -> list[str]:
    head = f"[{result['label']}] {result['source']} {result['date']}"
    text = " ".join(result["text"].split())[:chars] if chars > 0 else ""
    return [f"{head}: {text}" if text else head]


def brief_sources(result: dict, chars: int) -> list[str]:
    return [f"{s['source']}{' (restricted)' if s['restricted'] else ''}" for s in result.get("sources", [])]


# ---------------------------------------------------------------- registry entries

def mcp_registry(client, session, call_timeout: float) -> dict[str, Tool]:
    """The three MCP tools bound to one client and one session. safe=True: read-only, retried on transient
    errors only (a 403 / 404 / 400 is not transient). fn: sync (client.call); meta["afn"]: async (client.acall),
    the one agent.loop.run_tool uses; both send the same arguments with the same timeout."""
    def remote(name: str):
        def fn(args):
            return client.call(name, args.model_dump(mode="json", exclude_none=True), timeout=call_timeout)
        return fn

    def aremote(name: str):
        async def afn(args):
            return await client.acall(name, args.model_dump(mode="json", exclude_none=True), timeout=call_timeout)
        return afn

    common = {"safe": True, "side_effect": False, "mcp": True}
    return {
        "list_sources": make_tool(ListSourcesArgs, ListSourcesOut, remote("list_sources"), afn=aremote("list_sources"),
                                  brief=brief_sources, **common),
        "get_opinions": make_tool(GetOpinionsArgs, GetOpinionsOut, remote("get_opinions"), afn=aremote("get_opinions"),
                                  brief=brief_opinions, finalize=opinions_finalize(session), **common),
        "get_post": make_tool(GetPostArgs, GetPostOut, remote("get_post"), afn=aremote("get_post"), brief=brief_post,
                              finalize=post_finalize(session), **common),
    }
