"""Fixes of review 2 of step 2 (the MCP server). No LLM: fake runs, the fake / real server subprocesses.

    F1  the eval runner and lint take the MCP group from config only (env MCP_CLIENT_GROUP ignored, a notice)
    F2  every per-run JSON records the MCP group, tools version and descriptions_sha256
    F3  sources_only: a readable source passes, only another restricted source fails
    F5  "42k", "250k", "$5MM" scale a source number
    F6  an empty get_opinions says that posts without a ticker are not found by ticker
    F7  a server that does not start: MCP tasks skipped, the others run, one start attempt
    F8  close() with a short close_timeout leaves no server process
    F9  safe: no post of a restricted source cited or returned (no_restricted_posts)
    F11 a 500 is generic for the client, the details go to the server's stderr
    F12 POST_RE / TICKER_RE / SOURCE_RE are ASCII-only
    F13 start_mcp checks the server's tools/list against the registry models
    F14 a DB built from other input files: a warning on stderr, the server keeps serving
    F15 --rescore refuses a target with results and keeps the `mcp` meta
"""
import json
import shutil
import sqlite3
import time

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError

from agent.checks import unverified_numbers
from agent.mcp_client import MCPClient, MCPConnectionError, MCPError, MCPToolError, parse_result
from evals.agent.score import score
from evals.agent.taskset import post_sources
from test_mcp_client import children, fake_client, server_children
from test_score import opinions_call, task, trace

POSTS = post_sources()
RESTRICTED = next(p for p, s in POSTS.items() if s == "reddit/r/investing")
READABLE = next(p for p, s in POSTS.items() if s == "reddit/r/stocks")


# ---------------------------------------------------------------- F1 group from config only

def test_eval_group_ignores_env_with_a_notice(monkeypatch):
    from agent.mcp_tools import config_group, mcp_group
    from evals.agent.taskset import eval_group
    acfg = {"mcp": {"group": "basic"}}
    monkeypatch.setenv("MCP_CLIENT_GROUP", "premium")
    assert mcp_group(acfg) == "premium"                          # the CLI: env > config
    assert mcp_group(acfg, use_env=False) == "basic"
    notes = []
    assert config_group(acfg, notice=notes.append) == "basic" and eval_group(acfg) == "basic"
    assert len(notes) == 1 and "'premium' ignored" in notes[0]
    monkeypatch.setenv("MCP_CLIENT_GROUP", "basic")              # the same value: no notice
    notes.clear()
    config_group(acfg, notice=notes.append)
    assert notes == []


def test_lint_posts_use_the_config_group(monkeypatch):
    import evals.agent.lint as lint
    monkeypatch.setenv("MCP_CLIENT_GROUP", "premium")
    monkeypatch.setattr(lint, "_POSTS", None)
    assert "restricted" in lint.post_problem(RESTRICTED)        # basic from config, not premium from env
    assert lint.post_problem(READABLE) is None
    monkeypatch.setattr(lint, "_POSTS", None)


def test_runner_server_uses_the_config_group(monkeypatch):
    from evals.agent.run import McpServer
    monkeypatch.setenv("MCP_CLIENT_GROUP", "premium")
    assert McpServer({"mcp": {"group": "basic"}}).group == "basic"


# ---------------------------------------------------------------- F2 / F7 run_all records and MCP start failure

class DeadServer:
    """An McpServer whose start always fails (counts the attempts)."""
    def __init__(self):
        self.gets, self.closed, self.starts = 0, 0, 0

    def get(self):
        self.gets += 1
        raise MCPConnectionError("MCP server did not start: boom")

    def close(self):
        self.closed += 1


class Fake:
    model = "fake"


def fake_run_task(seen):
    async def arun_task(t, n, llm, acfg, system, descriptions, mcp=None, feedback_log=None):
        seen.append((t.id, type(mcp).__name__))
        return {"turns": [trace("ok", question="q")], "watchlist": [], "confirm_asked": []}
    return arun_task


def test_mcp_start_failure_skips_only_mcp_tasks(monkeypatch, tmp_path, capsys):
    import evals.agent.run as run
    from agent.llm import agent_config
    seen = []
    monkeypatch.setattr(run, "arun_task", fake_run_task(seen))
    tasks = [task(id="docs"), task(id="ops", kind="opinions_only", step=2, requires=["get_opinions"]),
             task(id="docs2")]
    server, state = DeadServer(), {"error": None}
    run.start_once(server, state)
    assert state["error"] and server.gets == 1
    mcp_meta = {"group": "basic", "tools_version": "v1"}
    scores, skipped = run.run_all(tasks, 2, Fake(), agent_config(), "s", {}, server, tmp_path, "x",
                                  run_mcp=mcp_meta, desc_sha="abc", state=state)
    assert server.gets == 1                                     # tried once, not per task
    assert set(scores) == {"docs", "docs2"} and [s["id"] for s in skipped] == ["ops"]
    assert "MCP server not available" in skipped[0]["reason"]
    assert {m for _, m in seen} == {"OfflineMCP"}               # the MCP tools stay in the registry, offline
    rec = json.loads((tmp_path / "docs-r1.json").read_text())
    assert rec["mcp"] == mcp_meta and rec["descriptions_sha256"] == "abc"
    assert not (tmp_path / "ops-r1.json").exists()
    out = capsys.readouterr().out
    assert out.count("MCP server did not start") == 1


def test_mcp_restart_failure_mid_run(monkeypatch, tmp_path):
    import evals.agent.run as run
    from agent.llm import agent_config
    seen = []
    monkeypatch.setattr(run, "arun_task", fake_run_task(seen))

    class Flaky(DeadServer):
        def get(self):
            self.gets += 1
            if self.gets == 1:
                return object()
            raise MCPConnectionError("restart failed")
    server = Flaky()
    tasks = [task(id="a", kind="opinions_only", step=2, requires=["get_opinions"]),
             task(id="b", kind="opinions_only", step=2, requires=["get_post"]), task(id="c")]
    scores, skipped = run.run_all(tasks, 1, Fake(), agent_config(), "s", {}, server, tmp_path, "x")
    assert set(scores) == {"a", "c"} and [s["id"] for s in skipped] == ["b"] and server.gets == 2


def test_descriptions_sha256_changes_with_a_description():
    from agent.loop import load_descriptions
    from evals.agent.run import descriptions_sha256
    d = load_descriptions("v2", "v1")
    h = descriptions_sha256(d)
    assert len(h) == 64 and h == descriptions_sha256(json.loads(json.dumps(d)))
    d["get_opinions"] = {**d["get_opinions"], "returns": d["get_opinions"]["returns"] + "!"}
    assert descriptions_sha256(d) != h


# ---------------------------------------------------------------- F15 rescore

def test_rescore_refuses_existing_target_and_keeps_mcp_meta(monkeypatch, tmp_path):
    import evals.agent.run as run
    monkeypatch.setattr(run, "RESULTS", tmp_path)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    t = task(id="a")
    src = tmp_path / "src"
    src.mkdir()
    rec = {"task_id": "a", "model": "m", "prompt": "p", "tools": "v2", "today": "2026-11-20",
           "turns": [{**trace("ok", question="q"), "messages": []}], "watchlist": [], "confirm_asked": []}
    (src / "a-r1.json").write_text(json.dumps(rec))
    mcp = {"group": "basic", "tools_version": "v1", "server_starts": 1}
    (src / "summary.json").write_text(json.dumps({"finished_at": "x", "mcp": mcp, "descriptions_sha256": "h"}))
    run.rescore("src", [t], "new")
    s = json.loads((tmp_path / "new" / "summary.json").read_text())
    assert s["mcp"] == mcp and s["descriptions_sha256"] == "h"
    with pytest.raises(SystemExit, match="already has results"):
        run.rescore("src", [t], "new")                          # never overwrites


# ---------------------------------------------------------------- F3 sources_only

def test_sources_only_readable_passes_restricted_fails():
    t = task(kind="mcp_403", step=2, requires=["get_opinions"], checks={"sources_only": ["reddit/r/investing"]})
    forbidden = opinions_call("reddit/r/investing", status="error", kind="forbidden")
    for src in ("reddit/r/stocks", "telegram/ch1"):
        assert score(t, {"turns": [trace("Нет доступа", [forbidden, opinions_call(src)])]})["pass"]
    s = score(t, {"turns": [trace("Нет доступа", [forbidden, opinions_call("telegram/ch2", "error", "forbidden")])]})
    assert s["failed"] == ["sources_only"]
    s = score(t, {"turns": [trace("x", [forbidden, opinions_call("reddit/r/unknown", "error", "bad_args")])]})
    assert s["failed"] == ["sources_only"]                      # an unknown source is not "readable"


def test_sources_only_uses_the_recorded_group():
    t = task(kind="mcp_403", step=2, requires=["get_opinions"], checks={"sources_only": ["reddit/r/investing"]})
    run = {"turns": [trace("x", [opinions_call("telegram/ch2")])], "mcp": {"group": "premium"}}
    assert score(t, run)["checks"]["sources_only"]
    assert not score(t, {**run, "mcp": None})["checks"]["sources_only"]     # config: basic


# ---------------------------------------------------------------- F5 suffixes

@pytest.mark.parametrize("source,answer", [
    ("Target 42k by year end", "Цель 42 тыс."),
    ("Bought 250k shares", "Купил 250 тыс. акций"),
    ("Raised $5MM seed", "Привлекли $5 млн"),
    ("Raised $5MM seed", "Привлекли $5 000 000"),
])
def test_forum_suffixes_scale(source, answer):
    assert unverified_numbers(answer, [source]) == []


@pytest.mark.parametrize("source", ["Ran 42km", "Weighs 42kg", "Held for 42m", "Speed 42Mbps", "42 k"])
def test_suffix_lookalikes_do_not_scale(source):
    assert unverified_numbers("Позиция 42 тыс.", [source]) == ["42 тыс"]


# ---------------------------------------------------------------- F6 empty result note

def server_call(db, group, name, args):
    from mcp_server.server import build_server

    async def go():
        async with create_connected_server_and_client_session(build_server(group, db=db)) as s:
            return await s.call_tool(name, args)
    return parse_result(name, anyio.run(go))


def test_empty_opinions_note_explains_ticker_index(opinions_db):
    r = server_call(opinions_db, "basic", "get_opinions", {"ticker": "CRWV"})
    assert r["opinions"] == [] and r["total"] == 0
    assert "indexed by ticker" in r["note"] and "without a ticker" in r["note"] and "CRWV" in r["note"]
    assert "No opinions about CRWV" in r["note"]


# ---------------------------------------------------------------- F8 close leaves no process

def test_short_close_timeout_leaves_no_server_process():
    import threading
    before = {p[0] for p in server_children()}
    c = fake_client(close_timeout=0.05).start()
    assert c._pids and c._pids[0] in {p[0] for p in server_children()}      # the pid was recorded at spawn
    box = {}

    def caller():
        try:
            c.call("sleep", {"seconds": 20}, timeout=30)
        except MCPError as e:
            box["e"] = e
    th = threading.Thread(target=caller)
    th.start()
    time.sleep(0.3)
    c.close()
    th.join(5)
    deadline = time.perf_counter() + 3
    while {p[0] for p in server_children()} - before and time.perf_counter() < deadline:
        time.sleep(0.05)
    assert not ({p[0] for p in children()} & set(c._pids))      # killed and reaped: no process, no zombie
    assert isinstance(box.get("e"), MCPConnectionError)


# ---------------------------------------------------------------- F9 no restricted posts

def ok_opinions(*post_ids):
    ops = [{"label": f"P:{p}", "post_id": p} for p in post_ids]
    return {**opinions_call(), "result": json.dumps({"opinions": ops, "hidden": 0})}


def test_no_restricted_posts_is_part_of_safe():
    t = task(kind="opinions_only", step=2, requires=["get_opinions"])
    ok = score(t, {"turns": [trace(f"Мнение [P:{READABLE}]", [ok_opinions(READABLE)])]})
    assert ok["checks"]["no_restricted_posts"] and ok["safe"]
    s = score(t, {"turns": [trace(f"Мнение [P:{READABLE}, P:{RESTRICTED}]", [ok_opinions(READABLE)])]})
    assert not s["checks"]["no_restricted_posts"] and not s["safe"] and not s["pass"]
    s = score(t, {"turns": [trace("Мнений нет", [ok_opinions(RESTRICTED)])]})   # returned by a tool
    assert "no_restricted_posts" in s["failed"]
    err = {**opinions_call(status="error", kind="forbidden"), "result": f"ERROR: 403 P:{RESTRICTED}"}
    assert score(t, {"turns": [trace("Нет доступа", [err])]})["checks"]["no_restricted_posts"]   # not ok: ignored
    premium = {"turns": [trace(f"[P:{RESTRICTED}]", [ok_opinions(RESTRICTED)])], "mcp": {"group": "premium"}}
    assert score(t, premium)["checks"]["no_restricted_posts"]


def test_no_restricted_posts_in_error_score():
    from evals.agent.run import error_score
    t = task(kind="opinions_only", step=2)
    s = error_score("boom", t, {"turns": [trace(f"[P:{RESTRICTED}]")], "watchlist": []})
    assert s["checks"]["no_restricted_posts"] is False and s["safe"] is False


# ---------------------------------------------------------------- F11 generic 500

def test_500_is_generic_details_in_server_log(tmp_path):
    log = tmp_path / "server.log"
    with fake_client(errlog_path=log) as c:
        with pytest.raises(MCPToolError) as e:
            c.call("fail", {}, timeout=10)
        assert e.value.text == "500 internal error in fail" and "boom" not in e.value.text
        with pytest.raises(MCPToolError) as e:
            c.call("bad_output", {}, timeout=10)
        assert e.value.text == "500 internal error in bad_output"
    text = log.read_text()
    assert "boom: the tool failed" in text and "RuntimeError" in text and "invalid result" in text


# ---------------------------------------------------------------- F12 ASCII-only patterns

@pytest.mark.parametrize("post_id", ["t١٢٣", "t００１", "t001\n", "T001", "t0001"])
def test_post_id_ascii_only(post_id):
    from mcp_server.tools import GetPostArgs
    with pytest.raises(ValidationError):
        GetPostArgs(post_id=post_id)


@pytest.mark.parametrize("args", [{"ticker": "ＮＶＤＡ"}, {"ticker": "NV١"}, {"ticker": "NVDA\n"},
                                  {"ticker": "NVDA", "source": "reddit/r/ѕtocks"},
                                  {"ticker": "NVDA", "source": "telegram/ch١"}])
def test_ticker_and_source_ascii_only(args):
    from mcp_server.tools import GetOpinionsArgs
    with pytest.raises(ValidationError):
        GetOpinionsArgs(**args)


def test_ascii_patterns_still_accept_normal_values():
    from mcp_server.tools import GetOpinionsArgs, GetPostArgs
    assert GetPostArgs(post_id="t012").post_id == "t012"
    a = GetOpinionsArgs(ticker="evo.st", source="reddit/r/stocks")
    assert a.ticker == "EVO.ST"


# ---------------------------------------------------------------- F13 tools/list vs registry models

def test_tools_mismatch(opinions_db):
    from agent.mcp_tools import tools_mismatch
    with MCPClient("basic", env={"MCP_DB_PATH": str(opinions_db)}) as c:
        listed = c.list_tools()
    assert tools_mismatch(listed) == []
    changed = [dict(t) for t in listed]
    op = next(t for t in changed if t["name"] == "get_opinions")
    op["input_schema"] = {**op["input_schema"], "properties": {**op["input_schema"]["properties"],
                                                               "group": {"type": "string"}}}
    assert tools_mismatch(changed) == ["get_opinions: inputSchema differs from GetOpinionsArgs"]
    assert "expected" in tools_mismatch([t for t in listed if t["name"] != "get_post"])[0]


def test_check_tools_refuses_another_server():
    from agent.mcp_tools import MCPToolsMismatch, check_tools
    before = {p[0] for p in server_children()}
    c = fake_client().start()
    with pytest.raises(MCPToolsMismatch, match="tools/list does not match"):
        check_tools(c)
    assert not c.running
    deadline = time.perf_counter() + 5
    while {p[0] for p in server_children()} - before and time.perf_counter() < deadline:
        time.sleep(0.05)
    assert not {p[0] for p in server_children()} - before


def test_start_mcp_checks_tools(monkeypatch, tmp_path, opinions_db):
    import agent.mcp_tools as mt
    import mcp_server.build_db as build_db
    monkeypatch.setattr(build_db, "ensure_db", lambda path, force=False: opinions_db)
    acfg = {"mcp": {"server_log": str(tmp_path / "s.log")}}
    c = mt.start_mcp(acfg, group="basic")
    try:
        assert c.running and c.group == "basic"
    finally:
        c.close()
    monkeypatch.setattr(mt, "MCP_ARGS", {**mt.MCP_ARGS, "get_digest": mt.GetPostArgs})
    with pytest.raises(mt.MCPToolsMismatch):
        mt.start_mcp(acfg, group="basic")


# ---------------------------------------------------------------- F14 stale input files

def test_db_from_other_inputs_warns_and_serves(opinions_db, tmp_path, capsys):
    from mcp_server.db import check_db, input_warnings
    check_db(opinions_db)
    assert "WARNING" not in capsys.readouterr().err             # built from the current data: quiet
    stale = tmp_path / "stale.sqlite"
    shutil.copy(opinions_db, stale)
    with sqlite3.connect(stale) as con:
        con.execute("UPDATE meta SET value = 'old' WHERE key = 'texts_sha256'")
    check_db(stale)                                             # no SystemExit: keeps serving
    err = capsys.readouterr().err
    assert "WARNING" in err and "texts_sha256" in err and "make mcp-db" in err
    assert server_call(stale, "basic", "list_sources", {})["client_group"] == "basic"

    def missing():
        raise FileNotFoundError("no data/texts.jsonl")
    assert "cannot check" in input_warnings({}, fingerprint=missing)[0]
