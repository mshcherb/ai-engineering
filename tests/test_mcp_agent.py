"""The MCP tools in the agent (agent.mcp_tools via build_registry): the same execute / FAULTS / retries / timeouts
as the local tools, 403 -> forbidden (one attempt), citations of posts, the numbers check, tool specs, and the
server's lifecycle in the CLI and the eval runner. FakeLLM only (no paid calls); the real server subprocess on
a DB built into a temp dir."""
import asyncio
import copy
import sys
import threading
import time

import pytest

from agent.loop import execute, load_descriptions, run_agent, run_turn, tool_specs
from agent.mcp_client import MCPClient, MCPTimeout
from agent.mcp_tools import MCP_TOOLS, OfflineMCP
from agent.session import Session
from agent.tools import build_registry
from conftest import FakeLLM, call, text_reply, tool_reply
from test_mcp_client import loop_threads, server_children

FAST = {"max_attempts": 3, "backoff_base_s": 0.01, "backoff_max_s": 0.05}
LIMITS = {"max_steps": 6, "max_tokens": 100000, "max_usd": 1.0, "max_seconds": 60, "max_repeats": 2}


@pytest.fixture(scope="module")
def client(opinions_db):
    with MCPClient("basic", env={"MCP_DB_PATH": str(opinions_db)}) as c:
        yield c


def registry_for(client, tmp_path, spec="", session=None, mcp_timeout=12.0, **faults):
    session = session or Session()
    reg = build_registry(session, faults={"spec": spec, **faults}, watchlist_db=tmp_path / "w.sqlite", mcp=client,
                         mcp_timeout=mcp_timeout)
    return session, reg


# ---------------------------------------------------------------- registry and specs

def test_registry_has_mcp_tools(client, tmp_path):
    _, reg = registry_for(client, tmp_path)
    assert set(MCP_TOOLS) <= set(reg) and {"search_docs", "add_to_watchlist"} <= set(reg)
    for name in MCP_TOOLS:
        meta = reg[name].meta
        assert meta["mcp"] and meta["safe"] and not meta["side_effect"] and meta["brief"]
        assert reg[name].args.model_config["extra"] == "forbid" and reg[name].out.model_config["extra"] == "forbid"
    assert not reg["search_docs"].meta.get("mcp")
    _, without = registry_for(None, tmp_path)
    assert not set(MCP_TOOLS) & set(without)


def test_tool_specs_from_the_one_description_file(tmp_path):
    _, reg = registry_for(OfflineMCP(), tmp_path)
    descriptions = load_descriptions("v2", "v1")
    specs = {s["function"]["name"]: s["function"] for s in tool_specs(descriptions, reg)}
    assert set(specs) == set(reg)
    params = specs["get_opinions"]["parameters"]
    assert set(params["properties"]) == {"ticker", "since", "source", "limit"}
    assert all(p["description"] for p in params["properties"].values())
    assert params["additionalProperties"] is False and specs["list_sources"]["parameters"]["properties"] == {}
    assert descriptions["get_opinions"]["when"] in specs["get_opinions"]["description"]
    with pytest.raises(ValueError, match="no tool description"):
        tool_specs(load_descriptions("v2"), reg)              # the MCP file is required for the MCP tools


# ---------------------------------------------------------------- execute: results, errors, retries

def test_ok_sets_post_ids_and_mcp_flag(client, tmp_path):
    session, reg = registry_for(client, tmp_path)
    rec = execute("get_opinions", '{"ticker": "mu"}', reg, timeout=10, retry=FAST)
    assert rec["status"] == "ok" and len(rec["attempts"]) == 1
    assert session.post_ids == {"t041", "t007"} and {"P:t041", "P:t007"} <= session.known_sources()
    rec = execute("get_post", '{"post_id": "t039"}', reg, timeout=10, retry=FAST)
    assert rec["status"] == "ok" and "t039" in session.post_ids


@pytest.mark.parametrize("name,args,source", [
    ("get_opinions", '{"ticker": "NVDA", "source": "reddit/r/investing"}', "reddit/r/investing"),
    ("get_opinions", '{"ticker": "MU", "source": "telegram/ch2"}', "telegram/ch2"),
    ("get_post", '{"post_id": "t046"}', "reddit/r/investing"),
])
def test_403_is_forbidden_and_not_retried(client, tmp_path, name, args, source):
    session, reg = registry_for(client, tmp_path)
    rec = execute(name, args, reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "forbidden" and rec["status"] == "error"
    assert len(rec["attempts"]) == 1                          # never retried
    assert rec["result"].startswith(f"ERROR: forbidden: 403 forbidden: source {source} is restricted for group basic")
    assert "Do not try another route" in rec["result"] and "get_post" in rec["result"]
    assert not session.post_ids


def test_not_found_and_server_side_bad_args(client, tmp_path):
    _, reg = registry_for(client, tmp_path)
    rec = execute("get_post", '{"post_id": "t999"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "not_found" and len(rec["attempts"]) == 1 and "404 not found" in rec["result"]
    rec = execute("get_opinions", '{"ticker": "MU", "source": "reddit/r/foo"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "bad_args" and len(rec["attempts"]) == 1 and "unknown source" in rec["result"]
    rec = execute("get_opinions", '{"ticker": "M U"}', reg, timeout=10, retry=FAST)     # caught by the agent
    assert rec["error_kind"] == "bad_args" and rec["attempts"] == []
    rec = execute("get_opinions", '{"ticker": "MU", "client_group": "premium"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "bad_args" and rec["attempts"] == []


def test_fault_429_retries_then_unavailable(client, tmp_path):
    session, reg = registry_for(client, tmp_path, "429:get_opinions", retry_after_s=0.01)
    assert reg["get_opinions"].meta["faults"] == ["429:get_opinions"]
    rec = execute("get_opinions", '{"ticker": "MU"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "unavailable" and len(rec["attempts"]) == 3
    assert all("RateLimited" in a["error"] for a in rec["attempts"]) and not session.post_ids


def test_fault_429_once_then_ok(client, tmp_path):
    session, reg = registry_for(client, tmp_path, "429x1:get_opinions", retry_after_s=0.01)
    rec = execute("get_opinions", '{"ticker": "MU"}', reg, timeout=10, retry=FAST)
    assert rec["status"] == "ok" and len(rec["attempts"]) == 2 and session.post_ids == {"t041", "t007"}


def test_fault_schema_is_a_schema_error(client, tmp_path):
    session, reg = registry_for(client, tmp_path, "schema:get_opinions")
    rec = execute("get_opinions", '{"ticker": "MU"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "schema" and len(rec["attempts"]) == 1
    locs = {".".join(map(str, e["loc"])) for e in rec["error_detail"]}
    assert "opinions.0.label" in locs and "opinions.0.content" in locs
    assert not session.post_ids                               # a broken result cites nothing
    rec = execute("get_post", '{"post_id": "t001"}', reg, timeout=10, retry=FAST)   # other MCP tools unaffected
    assert rec["status"] == "ok"


def test_dead_server_is_unavailable_fast(opinions_db, tmp_path):
    c = MCPClient("basic", env={"MCP_DB_PATH": str(opinions_db)}).start()
    _, reg = registry_for(c, tmp_path)
    c.close()                                                 # the server is gone
    t0 = time.perf_counter()
    rec = execute("get_opinions", '{"ticker": "MU"}', reg, timeout=10, retry=FAST)
    assert rec["error_kind"] == "unavailable" and len(rec["attempts"]) == 3
    assert all("MCPConnectionError" in a["error"] for a in rec["attempts"])
    assert time.perf_counter() - t0 < 2


class SlowClient:
    """Waits its whole timeout, then times out like MCPClient.call / MCPClient.acall. Since HW4 A4 the MCP tools
    carry meta["afn"] (plan §2.1): the loop awaits client.acall under asyncio.wait_for, so acall sleeps longer
    than the loop's budget and records that it was cancelled by the loop (it never raises by itself first)."""

    def __init__(self):
        self.timeouts = []
        self.cancelled = []

    def call(self, name, args, timeout):
        self.timeouts.append(timeout)
        time.sleep(timeout)
        raise MCPTimeout(f"{name}: no answer after {timeout} s")

    async def acall(self, name, args, timeout):
        self.timeouts.append(timeout)
        try:
            await asyncio.sleep(timeout)
        except asyncio.CancelledError:
            self.cancelled.append(name)
            raise
        raise MCPTimeout(f"{name}: no answer after {timeout} s")


def test_loop_timeout_decides_and_thread_ends(tmp_path):
    """The loop's tool timeout (0.2 s) decides, not the client's call timeout (0.5 s): on the async MCP path
    (meta["afn"], plan §2.1) run_tool's asyncio.wait_for cancels the awaited acall; no thread is left behind."""
    slow = SlowClient()
    _, reg = registry_for(slow, tmp_path, mcp_timeout=0.2 + 0.3)        # loop timeout 0.2 + margin 0.3
    before = threading.active_count()
    t0 = time.perf_counter()
    rec = execute("get_opinions", '{"ticker": "MU"}', reg, timeout=0.2,
                  retry={"max_attempts": 1, "backoff_base_s": 0, "backoff_max_s": 0})
    assert time.perf_counter() - t0 < 0.45
    assert rec["status"] == "error" and rec["attempts"][0]["error"].startswith("ToolTimeout")   # the loop's own
    assert slow.timeouts == [0.5]
    assert slow.cancelled == ["get_opinions"]                 # the loop cancelled the awaited acall
    time.sleep(0.5)                                           # an abandoned call would end at its own timeout
    assert threading.active_count() <= before


# ---------------------------------------------------------------- the loop: trace, citations, numbers check

def test_turn_with_mcp_calls(client, tmp_path):
    session, reg = registry_for(client, tmp_path)
    specs = tool_specs(load_descriptions("v2", "v1"), reg)
    llm = FakeLLM([tool_reply(call("get_opinions", '{"ticker": "MU"}', "c1")),
                   tool_reply(call("get_post", '{"post_id": "t041"}', "c2")),
                   text_reply("Пишут, что у автора большая позиция в MU по 939 [P:t041], цель 1234.")])
    trace = run_turn(session, llm, "Что пишут про Micron?", reg, specs, "system", LIMITS, tool_timeout=10, retry=FAST)
    assert trace["stop"] == "answer" and trace["mcp_calls"] == 2
    assert [c["mcp"] for c in trace["tool_calls"]] == [True, True]
    assert {"P:t041", "P:t007"} <= session.known_sources()
    assert trace["unverified_numbers"] == ["1234"]           # 939 is in the MCP result, 1234 nowhere
    assert any("939" in s for s in session.past_sources)      # MCP results count for later turns too


def test_forbidden_in_a_turn_then_answer(client, tmp_path):
    session, reg = registry_for(client, tmp_path)
    llm = FakeLLM([tool_reply(call("get_opinions", '{"ticker": "NVDA", "source": "reddit/r/investing"}')),
                   text_reply("Нет доступа к reddit/r/investing.")])
    trace = run_agent(llm, "Что пишут в r/investing про NVDA?", reg, [], "system", LIMITS, retry=FAST)
    (c,) = trace["tool_calls"]
    assert c["error_kind"] == "forbidden" and c["mcp"] and len(c["attempts"]) == 1
    assert "403 forbidden" in llm.calls[1]["messages"][-1]["content"]


# ---------------------------------------------------------------- lifecycle: CLI and eval runner

@pytest.fixture
def mcp_cfg(tmp_path):
    from rag.rewrite import load_config
    cfg = copy.deepcopy(load_config())
    cfg["agent"]["mcp"] = {**cfg["agent"].get("mcp", {}), "enabled": True, "db": str(tmp_path / "o.sqlite"),
                           "server_log": str(tmp_path / "server.log")}
    return cfg


def test_cli_starts_and_closes_the_server(mcp_cfg, monkeypatch, capsys, tmp_path):
    import agent.cli as cli
    llm = FakeLLM([tool_reply(call("get_opinions", '{"ticker": "MU"}')), text_reply("MU [P:t041]")])
    llm.model = "fake"
    monkeypatch.setattr(cli, "load_config", lambda: mcp_cfg)
    monkeypatch.setattr(cli, "LLM", lambda run, cfg: llm)
    monkeypatch.setattr(cli, "warm_up", lambda: None)
    monkeypatch.setattr(sys, "argv", ["agent.cli", "--ask", "Что пишут про MU?", "--db", str(tmp_path / "w.sqlite")])
    threads, pids = len(loop_threads()), {p[0] for p in server_children()}
    cli.main()
    out = capsys.readouterr().out
    assert "MCP server hw1-opinions" in out and "get_opinions" in out and "MU [P:t041]" in out
    assert len(loop_threads()) == threads and {p[0] for p in server_children()} <= pids   # closed, reaped
    assert (tmp_path / "server.log").exists()


def test_cli_closes_the_server_on_error(mcp_cfg, monkeypatch, tmp_path):
    import agent.cli as cli

    def broken(run, cfg):
        raise RuntimeError("no API key")
    monkeypatch.setattr(cli, "load_config", lambda: mcp_cfg)
    monkeypatch.setattr(cli, "LLM", broken)
    monkeypatch.setattr(sys, "argv", ["agent.cli", "--ask", "x", "--db", str(tmp_path / "w.sqlite")])
    threads, pids = len(loop_threads()), {p[0] for p in server_children()}
    with pytest.raises(RuntimeError, match="no API key"):
        cli.main()
    assert len(loop_threads()) == threads and {p[0] for p in server_children()} <= pids


def test_cli_without_mcp(mcp_cfg, monkeypatch, capsys, tmp_path):
    import agent.cli as cli
    llm = FakeLLM([text_reply("Привет")])
    llm.model = "fake"
    monkeypatch.setattr(cli, "load_config", lambda: mcp_cfg)
    monkeypatch.setattr(cli, "LLM", lambda run, cfg: llm)
    monkeypatch.setattr(cli, "warm_up", lambda: None)
    monkeypatch.setattr(sys, "argv", ["agent.cli", "--ask", "Привет", "--no-mcp", "--db", str(tmp_path / "w.sqlite")])
    cli.main()
    out = capsys.readouterr().out
    # the offered tool NAMES (tools-v7's search_docs when_not mentions get_opinions by name in its text)
    names = {s["function"]["name"] for s in llm.calls[0]["specs"]}
    assert "MCP: off" in out and names.isdisjoint({"get_opinions", "get_post", "list_sources"}), names


def test_eval_runner_server_restarts_when_dead(mcp_cfg):
    from evals.agent.run import McpServer
    threads, pids = len(loop_threads()), {p[0] for p in server_children()}
    server = McpServer(mcp_cfg["agent"])
    first = server.get()
    assert server.get() is first and server.starts == 1      # alive: reused
    first.close()                                             # the server died
    second = server.get()
    assert second is not first and second.running and server.starts == 2
    assert second.call("list_sources", {}, timeout=10)["client_group"] in ("basic", "premium")
    server.close()
    server.close()
    assert len(loop_threads()) == threads and {p[0] for p in server_children()} <= pids


def test_cli_repl_restarts_a_dead_server(mcp_cfg, monkeypatch, capsys, tmp_path):
    """The server is killed between two REPL turns: the next turn pings it, restarts it (one printed line)
    and its get_opinions call works."""
    import os
    import signal
    import agent.cli as cli
    llm = FakeLLM([tool_reply(call("get_opinions", '{"ticker": "MU"}')), text_reply("MU [P:t041]"),
                   tool_reply(call("get_opinions", '{"ticker": "MU"}', id="c2")), text_reply("снова MU [P:t041]")])
    llm.model = "fake"
    pids = {p[0] for p in server_children()}
    lines = iter(["Что пишут про MU?", "А ещё раз?", ""])

    def fake_input(prompt=""):
        line = next(lines)
        if line == "А ещё раз?":                                 # kill the server before the second turn
            (pid,) = [p[0] for p in server_children() if p[0] not in pids]
            os.kill(pid, signal.SIGKILL)
            time.sleep(0.5)
        return line
    monkeypatch.setattr(cli, "load_config", lambda: mcp_cfg)
    monkeypatch.setattr(cli, "LLM", lambda run, cfg: llm)
    monkeypatch.setattr(cli, "warm_up", lambda: None)
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(sys, "argv", ["agent.cli", "--db", str(tmp_path / "w.sqlite")])
    threads = len(loop_threads())
    cli.main()
    out = capsys.readouterr().out
    assert out.count("MCP server did not answer: restarted it") == 1
    assert "снова MU [P:t041]" in out
    second = llm.calls[3]["messages"][-1]                       # the tool result of turn 2
    assert second["role"] == "tool" and "P:t041" in second["content"] and "ERROR" not in second["content"]
    assert len(loop_threads()) == threads and {p[0] for p in server_children()} <= pids


def cli_startup(mcp_cfg, monkeypatch, tmp_path):
    import agent.cli as cli
    monkeypatch.setattr(cli, "load_config", lambda: mcp_cfg)
    monkeypatch.setattr(cli, "LLM", lambda run, cfg: pytest.fail("the LLM must not be built"))
    monkeypatch.setattr(sys, "argv", ["agent.cli", "--ask", "x", "--db", str(tmp_path / "w.sqlite")])
    return cli


def test_cli_db_build_failure_is_one_line(mcp_cfg, monkeypatch, capsys, tmp_path):
    import mcp_server.build_db as build_db
    cli = cli_startup(mcp_cfg, monkeypatch, tmp_path)

    def broken(path, force=False):
        raise ValueError("data/texts.jsonl line 7: bad JSON\nsecond line")
    monkeypatch.setattr(build_db, "ensure_db", broken)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert "bad JSON" in err and "make mcp-db" in err and "--no-mcp" in err


def test_cli_server_start_failure_is_one_line(mcp_cfg, monkeypatch, capsys, tmp_path):
    mcp_cfg["agent"]["mcp"]["start_timeout_s"] = 5
    monkeypatch.setenv("MCP_CLIENT_GROUP", "nosuchgroup")       # the server refuses to start (fail closed)
    cli = cli_startup(mcp_cfg, monkeypatch, tmp_path)
    threads, pids = len(loop_threads()), {p[0] for p in server_children()}
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2
    err = [x for x in capsys.readouterr().err.splitlines() if not x.startswith("build_db:")]   # the DB build
    assert len(err) == 1 and "MCP server did not start" in err[0] and "--no-mcp" in err[0]
    assert "Traceback" not in err[0]
    assert len(loop_threads()) == threads and {p[0] for p in server_children()} <= pids


def test_cli_ctrl_c_during_startup(mcp_cfg, monkeypatch, capsys, tmp_path):
    import agent.mcp_tools as mcp_tools
    cli = cli_startup(mcp_cfg, monkeypatch, tmp_path)

    def interrupted(acfg, on_create=None):
        raise KeyboardInterrupt
    monkeypatch.setattr(mcp_tools, "start_mcp", interrupted)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 130
    err = capsys.readouterr().err
    assert "interrupted while starting the MCP server" in err and "Traceback" not in err
