"""Client of our MCP server (mcp_server.server) for the agent loop: sync call() and async acall().

    with MCPClient(group="basic") as mcp:          # spawns `python -m mcp_server.server` over stdio
        mcp.list_tools()                            # -> [{"name", "description", "input_schema", "output_schema"}]
        mcp.call("list_sources", {}, timeout=10)    # -> dict (the tool's structured result)
        await mcp.acall("list_sources", {}, timeout=10)    # the same from a coroutine (another event loop)

    python -m agent.mcp_client                      # smoke: start, list tools, call list_sources, close

The official `mcp` SDK is async (anyio), and the stdio session is bound to the event loop it was opened on. The
callers live elsewhere: the async agent loop (agent.loop.run_tool awaits the MCP tools' meta["afn"] under
asyncio.wait_for, on the API's / CLI's event loop) and sync code (worker threads, smoke scripts). So the client
owns one asyncio event loop in a dedicated daemon thread. That thread runs one "main" task which enters
stdio_client + ClientSession (anyio task groups must be entered and left by the same task), initializes the
session, and then waits for the stop event. Every call is a separate task submitted with
asyncio.run_coroutine_threadsafe: call() blocks its thread on the future with a timeout; acall() awaits it on the
caller's loop (asyncio.wait_for(asyncio.wrap_future(...))), so that loop is never blocked and needs no thread:

  - thread safety: run_coroutine_threadsafe may be called from any thread / loop; all session work happens in the
    one loop thread, so parallel tool calls from several threads or tasks are just concurrent requests over one
    session (JSON-RPC ids keep the answers apart; the server handles requests concurrently);
  - timeout: call() / acall() wait at most `timeout` s, then cancel their task (its late answer is dropped by the
    session) and raise MCPTimeout (a TimeoutError, transient for agent.loop's retries). Other calls are not affected;
  - close(): idempotent; rejects new calls, cancels the calls in flight (their callers, in call() and acall()
    alike, get MCPConnectionError), sets the stop event: the main task leaves ClientSession and stdio_client
    normally, which closes the server's stdin and waits for it to exit (SIGTERM / SIGKILL after mcp's
    PROCESS_TERMINATION_TIMEOUT), then the loop thread ends. A main task that does not finish within
    close_timeout is cancelled, and the server's process group (pid recorded at spawn) gets SIGKILL: a short
    close_timeout never leaves a server process behind.

Errors are exceptions, never None (CLAUDE.md):
  MCPToolError       - the tool returned an error result (isError); by the status code the server's text starts
                       with: MCPBadRequest "400 ...", MCPForbidden "403 ...", MCPNotFound "404 ...", else
                       the base class (a server error "500 ..."); .error_kind tells agent.loop how to report it
  MCPProtocolError   - a JSON-RPC error, or a result that is not the JSON object the tool's contract promises
  MCPConnectionError - not started / closed / the server process is gone (a ConnectionError: transient)
  MCPTimeout         - no answer within the timeout (a TimeoutError: transient)

The server's env is NOT the agent's env: mcp's stdio_client passes only HOME, LOGNAME, PATH, SHELL, TERM, USER
plus what we give (MCP_CLIENT_GROUP), so API keys from .env never reach the server process.
"""
import argparse
import asyncio
import concurrent.futures
import contextvars
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, TextIO

import anyio
import mcp.client.stdio as _sdk_stdio
from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CONNECTION_CLOSED

ROOT = Path(__file__).resolve().parent.parent
# the SDK's worst-case shutdown of the server process: PROCESS_TERMINATION_TIMEOUT after closing stdin, then
# SIGTERM and up to 2 s more (mcp.os.posix.utilities.terminate_posix_process_tree), then SIGKILL
SDK_SHUTDOWN_S = getattr(_sdk_stdio, "PROCESS_TERMINATION_TIMEOUT", 2.0) + 2.0 + 0.5
SERVER_MODULE = "mcp_server.server"


class MCPError(Exception):
    """Base of the client's errors."""


class MCPToolError(MCPError):
    """The tool returned an error result (isError=true); .text is the server's message. error_kind: how the
    agent loop (agent.loop.failure) reports it; None = a plain "exception" (a server error, "500 ...")."""
    error_kind: str | None = None

    def __init__(self, tool: str, text: str):
        super().__init__(f"{tool}: {text}")
        self.tool, self.text = tool, text


class MCPBadRequest(MCPToolError):
    """"400 bad request": the server rejected the arguments (e.g. an unknown source); the model can fix them."""
    error_kind = "bad_args"


class MCPForbidden(MCPToolError):
    """"403 forbidden": the client's group may not read the source. Never retried, no workaround."""
    error_kind = "forbidden"


class MCPNotFound(MCPToolError):
    """"404 not found": no such item (e.g. a post id)."""
    error_kind = "not_found"


ERROR_CLASSES = {"400": MCPBadRequest, "403": MCPForbidden, "404": MCPNotFound}


class MCPProtocolError(MCPError):
    """A JSON-RPC error or a result that breaks the tool's contract (no JSON object)."""


class MCPConnectionError(MCPError, ConnectionError):
    """The client is not running (not started, closed, or the server process is gone)."""


class MCPTimeout(MCPError, TimeoutError):
    """No answer within the call's timeout."""


# The server's pid, for close()'s last resort. stdio_client does not expose its process, so the SDK's spawn function
# is wrapped once: the pid goes to the list of the client whose main task spawned it (a ContextVar set in _main,
# so parallel clients do not mix). If a future SDK renames the function, nothing is recorded and close() falls
# back to the SDK's own shutdown only (tests/test_mcp_client.py checks that a pid IS recorded).
_SPAWNED: contextvars.ContextVar[list | None] = contextvars.ContextVar("mcp_spawned", default=None)
_sdk_spawn = getattr(_sdk_stdio, "_create_platform_compatible_process", None)
if _sdk_spawn is not None and not getattr(_sdk_spawn, "_records_pid", False):
    async def _spawn_recording_pid(*args, **kwargs):
        process = await _sdk_spawn(*args, **kwargs)
        box = _SPAWNED.get()
        if box is not None and getattr(process, "pid", None):
            box.append(process.pid)
        return process
    _spawn_recording_pid._records_pid = True
    _sdk_stdio._create_platform_compatible_process = _spawn_recording_pid


def _kill_server(pid: int) -> bool:
    """SIGKILL the server's process group (the SDK starts it in a new session: pgid == pid). True if a live
    process was signalled. Only when the pid still leads its own group, so a reused pid is left alone."""
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


_CONNECTION_ERRORS = (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream, BrokenPipeError,
                      ConnectionError)


class MCPClient:
    def __init__(self, group: str | None = None, *, command: str | None = None, args: list[str] | None = None,
                 env: dict[str, str] | None = None, cwd: Path | str = ROOT, start_timeout: float = 30.0,
                 close_timeout: float = 5.0, errlog: TextIO | None = None, errlog_path: Path | str | None = None):
        """group: the access group the server is started with (env MCP_CLIENT_GROUP of the server process);
        default: this process's MCP_CLIENT_GROUP, else "basic". The server, not the client, enforces it.
        command/args: the server command (default: this Python, -m mcp_server.server); tests start a test server.
        errlog: where the server's stderr goes (default sys.stderr; must be a real file with a fileno).
        errlog_path: instead of errlog, a log file the client opens (append) at start() and closes at close()."""
        group = group or os.environ.get("MCP_CLIENT_GROUP") or "basic"
        self.params = StdioServerParameters(
            command=command or sys.executable, args=list(args) if args is not None else ["-m", SERVER_MODULE],
            env={"MCP_CLIENT_GROUP": group, **(env or {})}, cwd=str(cwd))
        self.group = group
        self.start_timeout, self.close_timeout = start_timeout, close_timeout
        self.errlog = errlog
        self.errlog_path = Path(errlog_path) if errlog_path is not None else None
        self._own_log: TextIO | None = None
        self.server_info: dict = {}
        self._lock = threading.RLock()
        self._state = "new"                     # new -> starting -> running -> closed
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._main_task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self._session: ClientSession | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None   # why the main task ended (startup failure, server gone)
        self._pending: set[concurrent.futures.Future] = set()
        self._pids: list[int] = []              # the server process (recorded at spawn, see _SPAWNED)

    # ------------------------------------------------------------ lifecycle

    def start(self) -> "MCPClient":
        """Spawn the server and initialize the session; raises MCPConnectionError if that fails or takes longer
        than start_timeout (the client is closed then). Returns self."""
        with self._lock:
            if self._state != "new":
                raise MCPConnectionError(f"MCP client cannot start: it is {self._state}")
            self._state = "starting"
            if self.errlog is None and self.errlog_path is not None:
                self.errlog_path.parent.mkdir(parents=True, exist_ok=True)
                self.errlog = self._own_log = open(self.errlog_path, "a", encoding="utf-8")
            self._thread = threading.Thread(target=self._run_loop, name="mcp-client-loop", daemon=True)
            self._thread.start()
        try:
            ready = self._ready.wait(self.start_timeout + 1)
        except BaseException:                   # Ctrl-C while waiting: do not leave the server behind
            self.close()
            raise
        if not ready or self._state != "running":
            error = self._error
            self.close()
            raise MCPConnectionError(f"MCP server did not start: {_describe(error) if error else 'no answer'} "
                                     f"(command: {self.params.command} {' '.join(self.params.args)})") from error
        return self

    def close(self) -> None:
        """Stop the session and the server process, end the loop thread. Idempotent; safe from any thread."""
        try:
            self._close()
        finally:
            # always, also when the loop thread is still stuck after the close timeout: the server process
            # (if any) writes to its own copy of the descriptor, so closing ours does not break it
            log, self._own_log = self._own_log, None
            if log is not None:
                log.close()

    def _close(self) -> None:
        with self._lock:
            if self._state == "closed" and (self._thread is None or not self._thread.is_alive()):
                return
            self._state = "closed"
            for f in list(self._pending):       # callers in call() get MCPConnectionError
                f.cancel()
            loop, stop, thread = self._loop, self._stop, self._thread
        if loop is not None and stop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:                # the loop has just closed
                pass
        if thread is None or thread is threading.current_thread():
            return
        thread.join(self.close_timeout)
        cut = thread.is_alive()                 # the SDK's shutdown did not finish within close_timeout
        if cut and self._main_task is not None and loop is not None and not loop.is_closed():
            try:                                # a main task stuck in startup: cancel it
                loop.call_soon_threadsafe(self._main_task.cancel)
            except RuntimeError:
                pass
            thread.join(self.close_timeout)
        if cut:
            # the SDK's shutdown (close stdin, wait, SIGTERM, wait, SIGKILL: up to SDK_SHUTDOWN_S) was cut short
            # by our close timeout, and the cancel above may have interrupted it inside its `finally` (which then
            # skips the kill): never leave the server process behind. An exited process is not signalled.
            for pid in self._pids:
                if _kill_server(pid):
                    thread.join(max(self.close_timeout, 1.0))      # the loop / child watcher reaps it

    def __enter__(self) -> "MCPClient":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def running(self) -> bool:
        return self._state == "running"

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
            self._stop = asyncio.Event()
            closed_early = self._state == "closed"     # close() before the loop existed: spawn nothing
        try:
            if closed_early:
                return
            self._main_task = loop.create_task(self._main())
            loop.run_until_complete(self._main_task)
        except BaseException as e:              # noqa: BLE001 - kept for start() / call() messages
            self._error = self._error or e
        finally:
            with self._lock:
                self._state = "closed"
                for f in list(self._pending):
                    f.cancel()
            try:                                # calls still in flight: cancel and let them finish
                rest = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in rest:
                    t.cancel()
                if rest:
                    loop.run_until_complete(asyncio.gather(*rest, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
                self._ready.set()               # never leave start() waiting

    async def _main(self) -> None:
        _SPAWNED.set(self._pids)                # this task's context only: the spawn below records its pid here
        try:
            errlog = self.errlog if self.errlog is not None else sys.stderr
            async with stdio_client(self.params, errlog=errlog) as (read, write), anyio.create_task_group() as tg:
                relay_send, relay_recv = anyio.create_memory_object_stream(0)
                tg.start_soon(self._relay, read, relay_send)
                async with ClientSession(relay_recv, write) as session:
                    with anyio.fail_after(self.start_timeout):
                        init = await session.initialize()
                    self.server_info = {"name": init.serverInfo.name, "version": init.serverInfo.version,
                                        "protocol": str(init.protocolVersion)}
                    with self._lock:
                        if self._state == "starting":
                            self._session = session
                            self._state = "running"
                    self._ready.set()
                    await self._stop.wait()
                tg.cancel_scope.cancel()
        except BaseException as e:
            self._error = self._error or e
            raise
        finally:
            self._session = None

    async def _relay(self, read, send) -> None:
        """Forward the server's messages to the session; at EOF (the server process exited or closed stdout)
        end the main task, so `running` turns False without waiting for a close() or a failed call."""
        try:
            async with send:
                async for message in read:
                    await send.send(message)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            return                              # the session is closing (close() was called)
        if not self._stop.is_set():
            self._error = self._error or MCPConnectionError("the MCP server process exited")
            self._stop.set()

    # ------------------------------------------------------------ calls

    def _schedule(self, coro_fn) -> concurrent.futures.Future:
        """Start coro_fn(session) as a task in the loop thread; the returned future is tracked by close()."""
        with self._lock:
            if self._state != "running" or self._session is None:
                reason = f" ({_describe(self._error)})" if self._error else ""
                raise MCPConnectionError(f"MCP client is not running: {self._state}{reason}")
            fut = asyncio.run_coroutine_threadsafe(self._guarded(coro_fn, self._session), self._loop)
            self._pending.add(fut)
        fut.add_done_callback(self._pending.discard)
        return fut

    def _cancelled(self, what: str) -> MCPConnectionError:
        """The error for a call whose task was cancelled by close() or by the end of the loop thread."""
        if self._error is not None:             # the server process exited during the call
            return MCPConnectionError(f"{what}: {_describe(self._error)}")
        return MCPConnectionError(f"{what}: the MCP client was closed during the call")

    def _submit(self, coro_fn, timeout: float, what: str) -> Any:
        """Run coro_fn(session) in the loop thread; wait at most `timeout` s (blocks the calling thread)."""
        fut = self._schedule(coro_fn)
        done, _ = concurrent.futures.wait([fut], timeout=timeout)
        if not done:
            fut.cancel()                        # the task is cancelled in the loop; a late answer is dropped
            raise MCPTimeout(f"{what}: no answer from the MCP server after {timeout} s")
        try:
            return fut.result()
        except concurrent.futures.CancelledError:
            raise self._cancelled(what) from None

    async def _asubmit(self, coro_fn, timeout: float, what: str) -> Any:
        """_submit for a caller on another event loop (the API, the async agent loop): the task still runs in
        the client's own loop thread (the stdio session is bound to that loop), the caller only awaits it, so
        its event loop is never blocked and no executor thread is used. Same errors as _submit."""
        fut = self._schedule(coro_fn)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except TimeoutError:
            fut.cancel()                        # the task is cancelled in the loop; a late answer is dropped
            raise MCPTimeout(f"{what}: no answer from the MCP server after {timeout} s") from None
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if fut.cancelled() and (task is None or not task.cancelling()):
                raise self._cancelled(what) from None      # close() / the server went away, not our caller
            fut.cancel()                        # our caller was cancelled: stop the remote task too
            raise

    async def _guarded(self, coro_fn, session: ClientSession) -> Any:
        """Map the SDK's errors to ours inside the loop thread."""
        try:
            return await coro_fn(session)
        except MCPError:
            raise
        except McpError as e:
            if e.error.code == CONNECTION_CLOSED:
                raise MCPConnectionError(f"MCP server connection closed: {e.error.message}") from e
            raise MCPProtocolError(f"JSON-RPC error {e.error.code}: {e.error.message}") from e
        except _CONNECTION_ERRORS as e:
            raise MCPConnectionError(f"MCP server is gone: {_describe(e)}") from e
        except RuntimeError as e:               # e.g. the SDK's output-schema check of a structured result
            raise MCPProtocolError(str(e)) from e

    def ping(self, timeout: float = 5.0) -> bool:
        """True when the server answers an MCP ping in time (a health check before reusing the client)."""
        async def go(session: ClientSession):
            await session.send_ping()
            return True
        try:
            return self._submit(go, timeout, "ping")
        except MCPError:
            return False

    def list_tools(self, timeout: float = 10.0) -> list[dict]:
        """The server's tools: [{"name", "description", "input_schema", "output_schema"}]."""
        async def go(session: ClientSession):
            result = await session.list_tools()
            return [{"name": t.name, "description": t.description, "input_schema": t.inputSchema,
                     "output_schema": t.outputSchema} for t in result.tools]
        return self._submit(go, timeout, "list_tools")

    def call(self, name: str, args: dict, timeout: float) -> dict:
        """Call a tool; returns its structured result (a JSON object as dict). Raises MCPToolError on an error
        result, MCPProtocolError on a result that is not a JSON object, MCPTimeout, MCPConnectionError.
        Safe to call from several threads at once."""
        async def go(session: ClientSession):
            return await session.call_tool(name, args)
        return parse_result(name, self._submit(go, timeout, name))

    async def acall(self, name: str, args: dict, timeout: float) -> dict:
        """call() for async callers: awaits the answer without blocking the caller's event loop (the request
        runs in the client's loop thread). Same result and errors as call(); on MCPTimeout the request is
        cancelled and its late answer dropped. Safe to await from several tasks / loops at once."""
        async def go(session: ClientSession):
            return await session.call_tool(name, args)
        return parse_result(name, await self._asubmit(go, timeout, name))


def parse_result(name: str, result) -> dict:
    """CallToolResult -> dict: structuredContent, else the JSON object in the only text block."""
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    if result.isError:
        text = " ".join(texts).strip() or "error without a message"
        raise ERROR_CLASSES.get(text[:4].strip() if text[3:4] == " " else "", MCPToolError)(name, text)
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    if len(texts) == 1:
        try:
            data = json.loads(texts[0])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            return data
    raise MCPProtocolError(f"{name}: the result is not a JSON object: {texts[:1] or result.content[:1]}")


def _describe(e: BaseException | None) -> str:
    if isinstance(e, BaseExceptionGroup):       # anyio task groups wrap errors
        return "; ".join(_describe(x) for x in e.exceptions)
    return f"{type(e).__name__}: {e}" if e is not None else ""


def main() -> None:
    ap = argparse.ArgumentParser(description="Smoke test: start the MCP server, list its tools, call one, close.")
    ap.add_argument("--group", default=None, help="MCP_CLIENT_GROUP of the server (default: env or basic)")
    ap.add_argument("--tool", default="list_sources")
    ap.add_argument("--args", default="{}", help="JSON object of the tool's arguments")
    a = ap.parse_args()
    import time
    t0 = time.perf_counter()
    with MCPClient(a.group) as client:
        t1 = time.perf_counter()
        print(f"server {client.server_info} started in {t1 - t0:.2f} s (group {client.group})")
        for t in client.list_tools():
            print(f"tool {t['name']}: {t['description'][:100]}...")
        t2 = time.perf_counter()
        result = client.call(a.tool, json.loads(a.args), timeout=10)
        print(f"{a.tool} -> {json.dumps(result, ensure_ascii=False)} ({(time.perf_counter() - t2) * 1000:.0f} ms)")
    print(f"closed in {time.perf_counter() - t2:.2f} s total after the call")


if __name__ == "__main__":
    main()
