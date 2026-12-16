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
import threading
import time
from pathlib import Path
from typing import Callable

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


CLOSED = "the MCP server is closed"
MAX_CAUSE_CHARS = 300


def one_line(e: BaseException) -> str:
    """An exception for a log line: its type and the start of its text, without line breaks."""
    return f"{type(e).__name__}: {' '.join(str(e).split())[:MAX_CAUSE_CHARS]}"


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


def start_mcp(acfg: dict, group: str | None = None,
              on_create: Callable[[MCPClient], None] | None = None) -> MCPClient:
    """ensure_db, then a started client (the server's stderr goes to agent.mcp.server_log) whose tools/list was
    checked against the registry models (check_tools). group: None = mcp_group(acfg) (env > config).
    on_create: gets the client before its process is spawned, so another thread can close() it during the start
    (McpServer.close); raising there cancels the start."""
    from mcp_server.build_db import ensure_db
    m = mcp_config(acfg)
    db = ensure_db(ROOT / m["db"])
    client = MCPClient(group or mcp_group(acfg), env={"MCP_DB_PATH": str(db), "MCP_TOOLS_VERSION": m["tools_version"]},
                       start_timeout=m["start_timeout_s"], errlog_path=ROOT / m["server_log"])
    if on_create is not None:
        on_create(client)
    client.start()
    check_tools(client)
    return client


class McpServer:
    """A restartable MCP client for the CLI REPL, the eval runner and the long-running API / worker processes:
    started by get() on first use, and restarted by get() when it no longer answers a ping (the server process
    died). The registry may be bound to the McpServer itself (call() goes to the current client), so a restart
    needs no new registry.

    acall (the async path): on MCPConnectionError ONE restart (get() in a thread) and ONE retry. The restart is
    single-flight: it runs as its own task, which every caller that failed on the same dead client awaits (a caller
    that finds a newer client just retries on it), so a caller cancelled by its tool timeout neither loses the outcome
    of the start nor lets a second one run next to it. After a failed restart client is None
    (api.runtime.AgentRuntime.status: "mcp: unavailable") and restarts back off (RESTART_BACKOFF_S, doubling up to
    RESTART_BACKOFF_MAX_S): within the backoff a call fails at once instead of spawning again.

    supervised=True (api.runtime: the API and the worker): after a failed restart a background task goes on restarting
    the server with the same backoff until it is up. No request is needed: while the server is down the API answers
    503 before a request could reach acall. close() is then final: no restart after it. Without `supervised`
    (the CLI and the eval runner call get() before each turn / task and report its error themselves) nothing runs in
    the background, and get() after close() starts the server again.

    close() may come from any thread, also while get() starts a server or closes a dead one: the start is aborted, and
    the server processes of both are gone when close() returns."""

    RESTART_BACKOFF_S = 1.0
    RESTART_BACKOFF_MAX_S = 30.0
    RECOVERY_MIN_PAUSE_S = 0.5              # between two background tries, whatever the next-try time says

    def __init__(self, acfg: dict, notice=print, message: str = "MCP server does not answer: restarting it",
                 group: str | None = None, supervised: bool = False):
        """group: the access group to start the server with; None = mcp_group(acfg) (env > config, the CLI).
        supervised: recover in the background after a failed restart (class docstring)."""
        self.acfg, self.client, self.starts, self.group = acfg, None, 0, group
        self.notice, self.message, self.supervised = notice, message, supervised
        self._mutex = threading.Lock()          # client / _busy / _closes: get() and close() run in threads
        self._busy: list[MCPClient] = []        # the clients get() is starting or closing now: close() closes them too
        self._closes = 0                        # close() calls so far: a start that began before one is void
        self._attempt: asyncio.Task | None = None       # the restart in flight (single-flight)
        self._recovery: asyncio.Task | None = None      # supervised: the background restarts
        self._failed_restarts = 0
        self._next_restart = 0.0                # time.monotonic() before which no new restart is tried

    def get(self) -> MCPClient:
        """The running client; raises what start_mcp raises (MCPConnectionError, a DB build error), and
        MCPConnectionError when close() came during the start (or, supervised, before it)."""
        with self._mutex:
            closes, client = self._closes, self.client
            if self.supervised and closes:
                raise MCPConnectionError(CLOSED)
        if client is not None:
            if client.ping(timeout=5):
                return client
            self.notice(self.message)
            with self._mutex:
                if self.client is client:
                    self.client = None
                self._busy.append(client)
            self._discard(client)
        created: list[MCPClient] = []

        def on_create(new: MCPClient) -> None:
            with self._mutex:
                if self._closes != closes:
                    raise MCPConnectionError(CLOSED)
                created.append(new)
                self._busy.append(new)

        try:
            client = start_mcp(self.acfg, on_create=on_create, **({"group": self.group} if self.group else {}))
        except BaseException:                   # start_mcp has closed the client
            with self._mutex:
                self._forget(*created)
            raise
        with self._mutex:
            self._forget(*created)
            if self._closes == closes:
                self.client = client
                self.starts += 1
                return client
            self._busy.append(client)           # close() came at the very end of the start
        self._discard(client)
        raise MCPConnectionError(CLOSED)

    def _forget(self, *clients) -> None:
        """Out of _busy (the caller holds the mutex)."""
        self._busy = [c for c in self._busy if not any(c is x for x in clients)]

    def _discard(self, client: MCPClient) -> None:
        """Close a client of _busy; it stays there until its server is gone, so close() does not miss it."""
        try:
            client.close()
        finally:
            with self._mutex:
                self._forget(client)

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

    @staticmethod
    def _active(task: asyncio.Task | None) -> bool:
        """The task still runs on this event loop (one left on a closed loop never ends: not active)."""
        return task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()

    async def _restart(self, failed) -> MCPClient:
        """Single-flight restart after `failed` (the client that raised, or None) -> the client to retry on."""
        if self.client is not None and self.client is not failed:
            return self.client                                  # another caller restarted it meanwhile
        if not self._active(self._attempt):
            if time.monotonic() < self._next_restart:
                raise MCPConnectionError("the MCP server is not running (restart backing off)")
            self._attempt = asyncio.create_task(self._try_restart(), name="mcp-restart")
            # read the exception: when every caller was cancelled nobody else does
            self._attempt.add_done_callback(lambda t: t.cancelled() or t.exception())
        return await asyncio.shield(self._attempt)              # a cancelled caller does not cancel the restart

    async def _try_restart(self) -> MCPClient:
        closes = self._closes
        try:
            client = await asyncio.to_thread(self.get)          # ping -> close -> start_mcp (blocking)
        except Exception as e:
            if self._closes == closes:                          # a start aborted by close() is not a failure
                self._failed_restarts += 1
                # the exponent is capped: after ~1000 failures 2 ** n no longer fits a float (OverflowError)
                factor = 2 ** min(self._failed_restarts - 1, 30)
                delay = min(self.RESTART_BACKOFF_MAX_S, self.RESTART_BACKOFF_S * factor)
                self._next_restart = time.monotonic() + delay
                if self.supervised and not self._active(self._recovery):
                    self._recovery = asyncio.create_task(self._recover(), name="mcp-recovery")
                self.notice(f"MCP server restart failed ({one_line(e)}); next try in {delay:.0f} s or later")
            raise
        self._failed_restarts, self._next_restart = 0, 0.0
        return client

    async def _recover(self) -> None:
        """Restart the server until it is up, one try per backoff (shared with the restarts requests trigger).
        Ends when a restart succeeded (its own or a request's) or at close()."""
        while self.client is None and not self._closes:
            await asyncio.sleep(max(self.RECOVERY_MIN_PAUSE_S, self._next_restart - time.monotonic()))
            try:
                await self._restart(None)
            except Exception:                                   # noqa: BLE001 - counted and logged in _try_restart
                continue
            self.notice("MCP server is up again")

    def close(self) -> None:
        with self._mutex:
            self._closes += 1
            clients, self.client = [self.client, *self._busy], None
            recovery = self._recovery
        if recovery is not None and not recovery.done():
            try:
                recovery.get_loop().call_soon_threadsafe(recovery.cancel)
            except RuntimeError:                # its event loop is closed
                pass
        for c in clients:
            if c is not None:
                c.close()                       # idempotent, and it waits for a close() under way in another thread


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
