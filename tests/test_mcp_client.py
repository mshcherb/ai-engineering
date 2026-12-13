"""agent.mcp_client against real server subprocesses (no LLM): the production server (mcp_server.server, on a
DB built into a temp dir) and a test server with slow / failing tools (tests/mcp_fake_server.py)."""
import asyncio
import inspect
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.mcp_client import (MCPClient, MCPConnectionError, MCPError, MCPTimeout, MCPToolError)
from mcp_server.server import client_group, load_descriptions

FAKE = [str(Path(__file__).resolve().parent / "mcp_fake_server.py")]


def fake_client(**kw) -> MCPClient:
    return MCPClient(args=FAKE, **kw)


def children() -> list[tuple[int, str, str]]:
    """(pid, state, cmdline) of this process's child processes (Linux /proc), zombies included."""
    out = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        fields = stat[stat.rindex(")") + 2:].split()
        if int(fields[1]) == os.getpid():
            out.append((int(d.name), fields[0], cmd))
    return out


def server_children() -> list:
    return [c for c in children() if "mcp_server" in c[2] or "mcp_fake_server" in c[2]]


def loop_threads() -> list:
    return [t for t in threading.enumerate() if t.name == "mcp-client-loop" and t.is_alive()]


@pytest.fixture(scope="module")
def real(opinions_db):
    with MCPClient("basic", env={"MCP_DB_PATH": str(opinions_db)}) as c:
        yield c


@pytest.fixture(scope="module")
def fake():
    with fake_client(group="premium") as c:
        yield c


# ---------------------------------------------------------------- the production server, end to end

def test_list_tools_from_description_file(real):
    tools = {t["name"]: t for t in real.list_tools()}
    assert set(tools) == {"list_sources", "get_opinions", "get_post"}
    info = load_descriptions()["list_sources"]
    assert info["when"] in tools["list_sources"]["description"]
    assert info["when_not"] in tools["list_sources"]["description"]
    assert tools["list_sources"]["input_schema"]["additionalProperties"] is False
    assert tools["list_sources"]["output_schema"]["additionalProperties"] is False


def test_call_returns_structured_result_with_env_group(real):
    r = real.call("list_sources", {}, timeout=10)
    assert r["client_group"] == "basic"
    restricted = {s["source"] for s in r["sources"] if s["restricted"]}
    assert restricted == {"reddit/r/investing", "telegram/ch2"}


def test_premium_group_from_env_sees_all(opinions_db):
    with MCPClient("premium", env={"MCP_DB_PATH": str(opinions_db)}) as c:
        r = c.call("list_sources", {}, timeout=10)
    assert r["client_group"] == "premium"
    assert not any(s["restricted"] for s in r["sources"])


def test_group_is_not_an_argument(real):
    with pytest.raises(MCPToolError, match="client_group"):
        real.call("list_sources", {"client_group": "premium"}, timeout=10)
    assert real.call("list_sources", {}, timeout=10)["client_group"] == "basic"   # still usable


def test_unknown_tool_is_an_error(real):
    with pytest.raises(MCPToolError):
        real.call("run_sql", {"q": "select 1"}, timeout=10)


def test_unknown_group_stops_the_server(opinions_db):
    with pytest.raises(SystemExit):
        client_group({"MCP_CLIENT_GROUP": "admin"})
    before = len(loop_threads())
    with pytest.raises(MCPConnectionError, match="did not start"):
        MCPClient("admin", env={"MCP_DB_PATH": str(opinions_db)}, start_timeout=10).start()
    assert len(loop_threads()) == before


# ---------------------------------------------------------------- errors, timeout, concurrency (test server)

def test_tool_errors_are_exceptions(fake):
    with pytest.raises(MCPToolError, match="500 internal error in fail"):     # details: server stderr only
        fake.call("fail", {}, timeout=10)
    with pytest.raises(MCPToolError, match="500 internal error in bad_output"):   # output model violated
        fake.call("bad_output", {}, timeout=10)
    with pytest.raises(MCPToolError):                         # input model violated
        fake.call("sleep", {"seconds": -1}, timeout=10)


def test_timeout_raises_and_does_not_wedge(fake):
    t0 = time.perf_counter()
    with pytest.raises(MCPTimeout) as e:
        fake.call("sleep", {"seconds": 3, "tag": "slow"}, timeout=0.3)
    assert isinstance(e.value, TimeoutError)                  # transient for agent.loop's retries
    assert time.perf_counter() - t0 < 1.5
    r = fake.call("sleep", {"seconds": 0, "tag": "next"}, timeout=5)   # the late answer of "slow" is dropped
    assert r == {"slept": 0, "tag": "next", "group": "premium"}


def test_concurrent_calls_from_threads(fake):
    n = 8

    def one(i):
        return fake.call("sleep", {"seconds": 0.5, "tag": f"t{i}"}, timeout=10)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(n) as ex:
        results = list(ex.map(one, range(n)))
    elapsed = time.perf_counter() - t0
    assert [r["tag"] for r in results] == [f"t{i}" for i in range(n)]   # every caller gets its own answer
    assert elapsed < n * 0.5 / 2, elapsed                                  # served concurrently, not one by one


def test_concurrent_calls_mixed_with_timeouts(fake):
    def one(i):
        try:
            return fake.call("sleep", {"seconds": 2 if i % 2 else 0.05, "tag": f"t{i}"}, timeout=0.5)["tag"]
        except MCPTimeout:
            return "timeout"

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(one, range(6)))
    assert results == ["t0", "timeout", "t2", "timeout", "t4", "timeout"]
    assert fake.call("sleep", {"seconds": 0, "tag": "after"}, timeout=5)["tag"] == "after"


# ---------------------------------------------------------------- lifecycle

def test_close_is_idempotent_and_leaves_nothing():
    threads, pids = len(loop_threads()), {p[0] for p in server_children()}
    c = fake_client()
    c.start()
    new = [p for p in server_children() if p[0] not in pids]
    assert c.running and len(new) == 1 and len(loop_threads()) == threads + 1
    c.close()
    c.close()
    assert not c.running
    assert len(loop_threads()) == threads                     # the loop thread ended
    assert new[0][0] not in {p[0] for p in children()}        # the server exited and was reaped (no zombie)
    with pytest.raises(MCPConnectionError):
        c.call("sleep", {"seconds": 0}, timeout=5)
    with pytest.raises(MCPConnectionError):
        c.start()                                             # a closed client is not restarted


def test_close_during_call_unblocks_the_caller():
    c = fake_client().start()
    box = {}

    def caller():
        try:
            c.call("sleep", {"seconds": 10}, timeout=20)
        except MCPError as e:
            box["error"] = e

    t = threading.Thread(target=caller)
    t.start()
    time.sleep(0.3)
    t0 = time.perf_counter()
    c.close()
    t.join(5)
    assert not t.is_alive()
    assert isinstance(box.get("error"), MCPConnectionError)
    assert time.perf_counter() - t0 < 5                       # stdin closed -> the server exits, no 10 s wait


def test_server_crash_is_a_connection_error():
    with fake_client() as c:
        with pytest.raises(MCPConnectionError):
            c.call("crash", {}, timeout=10)
        t0 = time.perf_counter()
        with pytest.raises(MCPConnectionError):
            c.call("sleep", {"seconds": 0}, timeout=10)
        assert time.perf_counter() - t0 < 5                   # fails fast, does not wait for the timeout


def test_server_death_turns_running_false():
    """The server process exits by itself (no call in flight afterwards): the client notices at EOF."""
    with fake_client() as c:
        with pytest.raises(MCPConnectionError, match="exited"):
            c.call("crash", {}, timeout=10)
        deadline = time.perf_counter() + 5
        while c.running and time.perf_counter() < deadline:
            time.sleep(0.05)
        assert not c.running and not c.ping(timeout=2)


def test_log_handle_closed_on_stuck_startup(tmp_path):
    """A server that never answers initialize: start() fails after start_timeout and the log file the client
    opened is closed, even with a close timeout too short for the loop thread to finish."""
    c = MCPClient(command=sys.executable, args=["-c", "import time; time.sleep(30)"], start_timeout=1,
                  close_timeout=0.01, errlog_path=tmp_path / "server.log")
    with pytest.raises(MCPConnectionError, match="did not start"):
        c.start()
    assert c._own_log is None and c.errlog.closed
    c.close()


def test_ctrl_c_while_starting_closes_everything(monkeypatch, tmp_path):
    threads = len(loop_threads())
    c = fake_client(errlog_path=tmp_path / "server.log")

    def interrupted(timeout=None):
        raise KeyboardInterrupt
    monkeypatch.setattr(c._ready, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        c.start()
    assert not c.running and c.errlog.closed
    deadline = time.perf_counter() + 10
    while len(loop_threads()) > threads and time.perf_counter() < deadline:
        time.sleep(0.05)
    assert len(loop_threads()) == threads


def test_start_failure_is_reported():
    c = MCPClient(command=sys.executable, args=["-c", "import sys; sys.exit(1)"], start_timeout=10)
    t0 = time.perf_counter()
    with pytest.raises(MCPConnectionError, match="did not start"):
        c.start()
    assert time.perf_counter() - t0 < 10
    assert not c.running
    c.close()                                                 # still idempotent


# ---------------------------------------------------------------- async acall (HW4 A4): same errors as call()

async def ticker(stop: asyncio.Event, box: list) -> None:
    """Counts loop turns while another coroutine awaits: a blocked event loop would leave it near zero."""
    while not stop.is_set():
        box.append(time.perf_counter())
        await asyncio.sleep(0.01)


@pytest.mark.anyio
async def test_acall_ok(fake):
    r = await fake.acall("sleep", {"seconds": 0, "tag": "async"}, timeout=5)
    assert r == {"slept": 0, "tag": "async", "group": "premium"}
    with pytest.raises(MCPToolError, match="500 internal error in fail"):      # mapped like the sync call
        await fake.acall("fail", {}, timeout=10)
    # concurrent awaits over one session: every caller gets its own answer, served in parallel
    t0 = time.perf_counter()
    results = await asyncio.gather(*(fake.acall("sleep", {"seconds": 0.5, "tag": f"a{i}"}, timeout=10)
                                     for i in range(6)))
    assert [x["tag"] for x in results] == [f"a{i}" for i in range(6)]
    assert time.perf_counter() - t0 < 6 * 0.5 / 2


@pytest.mark.anyio
async def test_acall_timeout(fake):
    stop, ticks = asyncio.Event(), []
    tick_task = asyncio.create_task(ticker(stop, ticks))
    t0 = time.perf_counter()
    try:
        with pytest.raises(MCPTimeout) as e:
            await fake.acall("sleep", {"seconds": 3, "tag": "slow"}, timeout=0.3)
    finally:
        stop.set()
        await tick_task
    assert isinstance(e.value, TimeoutError)                  # transient, as for the sync call
    assert time.perf_counter() - t0 < 1.5
    assert len(ticks) >= 10                                   # the calling loop kept running while waiting
    r = await fake.acall("sleep", {"seconds": 0, "tag": "next"}, timeout=5)    # the late answer is dropped
    assert r == {"slept": 0, "tag": "next", "group": "premium"}


@pytest.mark.anyio
async def test_acall_server_gone():
    c = fake_client().start()
    try:
        with pytest.raises(MCPConnectionError, match="exited"):           # same as the sync call
            await c.acall("crash", {}, timeout=10)
        t0 = time.perf_counter()
        with pytest.raises(MCPConnectionError):
            await c.acall("sleep", {"seconds": 0}, timeout=10)
        assert time.perf_counter() - t0 < 5                   # fails fast, does not wait for the timeout
    finally:
        c.close()
    with pytest.raises(MCPConnectionError):                   # a closed client
        await c.acall("sleep", {"seconds": 0}, timeout=5)


@pytest.mark.anyio
async def test_mcp_tools_get_async_fn():
    """agent.mcp_tools: every MCP tool has meta["afn"], an async function that awaits client.acall with the
    validated arguments dumped like the sync fn, and the same call timeout."""
    from agent.mcp_tools import MCP_TOOLS, mcp_registry
    from mcp_server.tools import GetPostArgs

    class StubClient:
        def __init__(self):
            self.calls = []

        async def acall(self, name, args, timeout):
            self.calls.append((name, args, timeout))
            return {"stub": name}

        def call(self, name, args, timeout):
            raise AssertionError("the sync path must not be used by afn")

    client = StubClient()
    session = SimpleNamespace(lock=threading.Lock(), post_ids=set())
    reg = mcp_registry(client, session, call_timeout=7)
    for name in MCP_TOOLS:
        assert inspect.iscoroutinefunction(reg[name].meta["afn"]), name
    args = GetPostArgs(post_id="t001")
    assert await reg["get_post"].meta["afn"](args) == {"stub": "get_post"}
    assert client.calls == [("get_post", {"post_id": "t001"}, 7)]
