"""The MCP server of a long-running process (api, worker) comes back by itself after a failed restart.

A failed restart leaves McpServer.client None: /readyz and every /v1 route answer 503 before anything could reach
McpServer.acall, so a restart that only a request can trigger never happens again. The process retries in the
background with the restart backoff instead, single-flight with the restarts requests trigger; close() ends that
and leaves no server process behind. The sync users (CLI, eval runner) keep their own get() before each turn.

The server is built the way the processes build it (AgentRuntime with Settings.start_mcp); only start_mcp is a
scripted Starter, except in the test of close() during a start, which spawns a real process.
"""
import asyncio
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from test_actions import confirm, pending_keys, pending_script, rows, tools  # noqa: F401  (tools: a fixture)
from conftest import FakeLLM
from agent.mcp_tools import start_mcp as REAL_START_MCP     # imported before any test patches it

pytestmark = pytest.mark.anyio

FAKE_SERVER = Path(__file__).resolve().parents[1] / "mcp_fake_server.py"
SECRET = "/srv/private/opinions.sqlite"
DOWN = "mcp: unavailable"


class ScriptedClient:
    """An MCPClient stand-in: answers until kill()."""

    def __init__(self):
        self.alive, self.closed, self.group = True, 0, "basic"

    def kill(self):
        self.alive = False

    def ping(self, timeout=5):
        return self.alive

    def close(self):
        self.alive = False
        self.closed += 1

    async def acall(self, name, args, timeout):
        from agent.mcp_client import MCPConnectionError
        await asyncio.sleep(0)
        if not self.alive:
            raise MCPConnectionError("server process gone")
        return {"ok": name}


class Starter:
    """Replaces agent.mcp_tools.start_mcp: .fail = the next starts fail (with the text .error), .delay = how long a
    start takes."""

    def __init__(self):
        self.fail, self.delay, self.error = False, 0.0, f"spawn failed: {SECRET}"
        self.at, self.clients = [], []
        self.active = self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, acfg, group=None, **kwargs):
        from agent.mcp_client import MCPConnectionError
        with self._lock:
            self.at.append(time.monotonic())
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(self.delay)
            if self.fail:
                raise MCPConnectionError(self.error)
            self.clients.append(ScriptedClient())
            return self.clients[-1]
        finally:
            with self._lock:
                self.active -= 1


@pytest.fixture
def starter(monkeypatch):
    import agent.mcp_tools
    s = Starter()
    monkeypatch.setattr(agent.mcp_tools, "start_mcp", s)
    monkeypatch.setattr(agent.mcp_tools.McpServer, "RESTART_BACKOFF_S", 0.05)
    monkeypatch.setattr(agent.mcp_tools.McpServer, "RESTART_BACKOFF_MAX_S", 0.2)
    monkeypatch.setattr(agent.mcp_tools.McpServer, "RECOVERY_MIN_PAUSE_S", 0.01, raising=False)
    return s


@pytest.fixture
def mcp_settings(openai_fake, tmp_path):
    from api.settings import Settings
    return Settings.load(start_mcp=True, warm_index=False, watchlist_db=str(tmp_path / "watchlist.sqlite"),
                         memory_db=str(tmp_path / "memory.sqlite"))


async def until(condition, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return bool(condition())


async def break_server(runtime, starter) -> None:
    """The server process dies and the restart that the next tool call triggers fails."""
    from agent.mcp_client import MCPConnectionError
    starter.fail = True
    runtime.mcp.client.kill()
    with pytest.raises(MCPConnectionError):
        await runtime.mcp.acall("list_sources", {}, 5)
    assert runtime.mcp.client is None and runtime.status() == (False, DOWN)


async def test_api_recovers_without_a_request(mcp_settings, redis_fake, llm, starter, auth):
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app) as c:
        rt = app.state.runtime
        assert (await rt.wait_ready())[0] and (await c.get("/readyz")).status_code == 200
        await break_server(rt, starter)
        for r in (await c.get("/readyz"), await c.post("/v1/ask", json={"question": "Hi?"}, headers=auth)):
            assert r.status_code == 503 and r.headers["Retry-After"] and DOWN in r.json()["message"], r.text
            assert SECRET not in r.text and "MCPConnectionError" not in r.text
        starter.fail = False                                    # the cause is gone; nobody sends a request
        assert await until(lambda: rt.status()[0]), "the process did not recover by itself"
        assert (await c.get("/readyz")).status_code == 200
        r = await c.post("/v1/ask", json={"question": "Hi?"}, headers=auth)
        assert r.status_code == 200, r.text
        assert await rt.mcp.acall("list_sources", {}, 5) == {"ok": "list_sources"}


async def test_recovery_backoff_grows_to_the_maximum_and_resets(mcp_settings, redis_fake, llm, starter):
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        assert await until(lambda: len(starter.at) >= 7), starter.at
        t = starter.at[1:]                                      # [0] = the start of the process
        gaps = [b - a for a, b in zip(t, t[1:])]
        for gap, expected in zip(gaps, (0.05, 0.1, 0.2, 0.2, 0.2)):
            assert expected * 0.95 <= gap < expected + 1.0, gaps
        starter.fail = False
        assert await until(lambda: rt.status()[0])
        rt.mcp.RESTART_BACKOFF_S, rt.mcp.RESTART_BACKOFF_MAX_S = 60.0, 6000.0
        await break_server(rt, starter)                         # a new outage starts from the first delay again
        assert 0 < rt.mcp._next_restart - time.monotonic() <= 60.0      # the second delay would be 120 s


async def test_recovery_backoff_holds_after_thousands_of_failures(mcp_settings, redis_fake, llm, starter, caplog):
    """2 ** 2000 does not fit a float: a long outage must end up at the largest delay, not in a busy loop."""
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        rt.mcp._failed_restarts = 2000
        n = len(starter.at)
        caplog.clear()
        await asyncio.sleep(1.0)
        assert 1 <= len(starter.at) - n <= 7, len(starter.at) - n        # one per 0.2 s
        assert rt.mcp._failed_restarts > 2000
        assert [r for r in caplog.records if "restart failed" in r.getMessage()], "the failures are not logged"
        starter.fail = False
        assert await until(lambda: rt.status()[0])


async def test_recovery_never_spins(mcp_settings, redis_fake, llm, starter):
    """Whatever goes wrong before the next-try time is set, the background loop still pauses between its tries."""
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        tries = []

        async def broken():
            tries.append(1)
            raise RuntimeError("not counted, no next-try time")
        await break_server(rt, starter)
        rt.mcp.RECOVERY_MIN_PAUSE_S = 0.2
        rt.mcp._try_restart, rt.mcp._next_restart = broken, 0.0
        await asyncio.sleep(1.0)
        assert 1 <= len(tries) <= 7, len(tries)


async def test_failed_restart_logs_its_cause_on_one_line(mcp_settings, redis_fake, llm, starter, caplog):
    """The operator finds the reason in the log (masked like every record); clients never see it
    (test_api_recovers_without_a_request)."""
    caplog.set_level(logging.WARNING)
    starter.error = f"spawn failed:\n  {SECRET}\n  owner ivan.petrenko@example.com " + "x" * 2000
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        assert await until(lambda: len([r for r in caplog.records if "restart failed" in r.getMessage()]) >= 2)
    for line in [r.getMessage() for r in caplog.records if "restart failed" in r.getMessage()]:
        assert f"MCPConnectionError: spawn failed: {SECRET}" in line and "\n" not in line and len(line) < 500, line
        assert "ivan.petrenko" not in line


async def test_recovery_is_single_flight_with_requests(mcp_settings, redis_fake, llm, starter):
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        starter.fail, starter.delay = False, 0.3
        n = len(starter.at)
        assert await until(lambda: len(starter.at) > n), "no background restart"
        outs = await asyncio.gather(*(rt.mcp.acall("get_post", {}, 5) for _ in range(5)))
        assert outs == [{"ok": "get_post"}] * 5
        assert len(starter.at) == n + 1 and starter.max_active == 1


async def test_recovery_after_the_request_gave_up_on_a_slow_restart(mcp_settings, redis_fake, llm, starter):
    """The tool timeout cancels the call while the start still runs in its thread: the outcome of that start still
    counts (its failure starts the recovery), and no second start runs next to it."""
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        starter.fail, starter.delay = True, 2.0                  # both callers below give up long before it ends
        rt.mcp.client.kill()
        for _ in range(2):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(rt.mcp.acall("list_sources", {}, 5), 0.1)
        assert len(starter.at) == 2 and starter.max_active == 1
        assert await until(lambda: starter.active == 0)
        starter.fail, starter.delay = False, 0.0
        assert await until(lambda: rt.status()[0]), "the failed start was forgotten"
        assert starter.max_active == 1


async def test_close_stops_a_waiting_recovery(mcp_settings, redis_fake, llm, starter):
    """The recovery sleeps out a long backoff when the process shuts down: close() cancels it, nobody waits for it."""
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        rt.mcp.RESTART_BACKOFF_S = rt.mcp.RESTART_BACKOFF_MAX_S = 600.0
        await break_server(rt, starter)
        recovery, n = rt.mcp._recovery, len(starter.at)
        await asyncio.sleep(0.05)
        assert recovery is not None and not recovery.done()
        await asyncio.to_thread(rt.mcp.close)
        await asyncio.wait({recovery}, timeout=5)
        assert recovery.done() and recovery.cancelled(), "close() left the recovery task waiting"
    assert len(starter.at) == n and rt.mcp.client is None


def children_with(marker: str) -> list[str]:
    """Pids of the live processes whose command line holds `marker`."""
    found = []
    for p in Path("/proc").iterdir():
        try:
            if p.name.isdigit() and marker in (p / "cmdline").read_text(errors="replace") \
                    and (p / "stat").read_text().rpartition(")")[2].split()[0] != "Z":
                found.append(p.name)
        except OSError:                                         # the process has just ended
            continue
    return found


async def test_close_during_a_start_leaves_no_process(mcp_settings, redis_fake, llm, starter, monkeypatch, tmp_path):
    """The recovery is in the middle of a real start (a server that never answers) when the process shuts down."""
    import agent.mcp_tools as mt
    import mcp_server.build_db as bd
    marker = f"never-answers-{tmp_path.name}-{time.monotonic_ns()}"

    class SilentServer(mt.MCPClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **{**kwargs, "command": sys.executable, "close_timeout": 0.5,
                                       "args": ["-c", "import time; time.sleep(60)", marker]})
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        monkeypatch.setattr(mt, "MCPClient", SilentServer)
        monkeypatch.setattr(bd, "ensure_db", lambda p: tmp_path / "x.sqlite")
        monkeypatch.setattr(mt, "start_mcp", REAL_START_MCP)
        assert await until(lambda: children_with(marker)), "no background restart"
        t0 = time.monotonic()
    assert time.monotonic() - t0 < 10                           # not the 30 s start timeout
    assert children_with(marker) == [] and rt.mcp.client is None
    await asyncio.sleep(0.3)
    assert children_with(marker) == []


async def test_close_waits_for_a_client_that_get_is_closing(starter):
    """get() found the old server hung and is still closing it in its own thread (a stopped process ends only by
    SIGKILL, after the close timeout) when the process shuts down: the server is gone when close() returns."""
    from agent.mcp_client import MCPClient, MCPConnectionError
    from agent.mcp_tools import McpServer
    closing = threading.Event()

    class Hung(MCPClient):
        def ping(self, timeout=5):
            return False

        def close(self):
            closing.set()
            super().close()
    server = McpServer({}, notice=lambda m: None, supervised=True)
    server.client = client = Hung("basic", close_timeout=1.0, args=[str(FAKE_SERVER)])
    await asyncio.to_thread(client.start)
    [pid] = client._pids
    os.kill(pid, signal.SIGSTOP)
    restart = asyncio.create_task(asyncio.to_thread(server.get))
    try:
        assert await until(closing.is_set) and server.client is None
        await asyncio.to_thread(server.close)
        assert not Path(f"/proc/{pid}").exists(), "close() returned while the old server was still alive"
        assert server.client is None
    finally:
        with pytest.raises(MCPConnectionError):
            await restart


async def test_a_start_that_ends_after_close_is_closed(mcp_settings, redis_fake, llm, starter):
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
        await break_server(rt, starter)
        starter.fail, starter.delay = False, 0.3
        assert await until(lambda: starter.active == 1), "no background restart"
    assert await until(lambda: len(starter.clients) == 2)
    assert await until(lambda: starter.clients[-1].closed == 1), "the late client was left running"
    assert rt.mcp.client is None


async def test_no_restart_after_close(mcp_settings, redis_fake, llm, starter):
    """A straggler (a detached turn, a thread) cannot bring the server of a closed process back."""
    from agent.mcp_client import MCPConnectionError
    app = make_app(mcp_settings, redis=redis_fake, llm=llm)
    async with running(app):
        rt = app.state.runtime
        await rt.wait_ready()
    n = len(starter.at)
    with pytest.raises(MCPConnectionError):
        await rt.mcp.acall("list_sources", {}, 5)
    with pytest.raises(MCPConnectionError):
        await asyncio.to_thread(rt.mcp.get)
    assert len(starter.at) == n and rt.mcp.client is None


async def test_confirm_works_again_after_recovery(mcp_settings, redis_fake, tools, starter):  # noqa: F811
    app = make_app(mcp_settings, redis=redis_fake, llm=FakeLLM(pending_script()))
    async with running(app) as c:
        rt = app.state.runtime
        await rt.wait_ready()
        r = await c.post("/v1/ask", json={"question": "Додай NVDA у мій watchlist, будь ласка."},
                         headers={"X-API-Key": API_KEY})
        action_id = r.json()["pending_action"]["action_id"]
        await break_server(rt, starter)
        r = await confirm(c, action_id)
        assert r.status_code == 503 and DOWN in r.json()["message"] and SECRET not in r.text, r.text
        assert len(await pending_keys(redis_fake)) == 1 and rows(mcp_settings) == []    # the action is kept
        starter.fail = False
        assert await until(lambda: rt.status()[0]), "the process did not recover by itself"
        r = await confirm(c, action_id)
        assert r.status_code == 200 and r.json()["status"] == "done", r.text
        assert len(rows(mcp_settings)) == 1


async def test_worker_recovers_without_a_job(mcp_settings, starter):
    import api.worker
    ctx = {"settings": mcp_settings}
    await api.worker.startup(ctx)
    try:
        rt = ctx["runtime"]
        await break_server(rt, starter)
        starter.fail = False
        assert await until(lambda: rt.status()[0]), "the worker did not recover by itself"
    finally:
        await api.worker.shutdown(ctx)
    assert all(c.closed for c in starter.clients)


async def test_sync_users_get_no_background_restarts(starter):
    """The CLI and the eval runner (McpServer without `supervised`): a failed restart is not retried behind their
    back, and get() after close() starts the server again, as before."""
    from agent.mcp_client import MCPConnectionError
    from agent.mcp_tools import McpServer
    server = McpServer({}, notice=lambda m: None)
    server.get().kill()
    starter.fail = True
    with pytest.raises(MCPConnectionError):
        await server.acall("list_sources", {}, 5)
    n = len(starter.at)
    await asyncio.sleep(0.3)
    assert len(starter.at) == n and server.client is None
    server.close()
    starter.fail = False
    assert server.get().alive and server.client is not None
    server.close()
