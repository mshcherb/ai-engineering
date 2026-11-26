"""MCP server: access groups, 403 in every tool, input validation, read-only DB, the DB build. No LLM.

Most tests run the real server code (build_server: the SDK's schema check + our Pydantic models + the tools) in
process over mcp's memory transport, on a small synthetic DB with "secret" content in the restricted sources;
a few go through the real stdio subprocess on the DB built from the HW1 data (one client per module)."""
import dataclasses
import json
import sqlite3
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from agent.mcp_client import MCPBadRequest, MCPClient, MCPForbidden, MCPToolError, parse_result
from mcp_server.access import SOURCE_GROUPS, Forbidden, forbid, readable_groups
from mcp_server.build_db import build, ensure_db, load
from mcp_server.db import check_db, connect_ro
from mcp_server.server import build_server
from mcp_server.tools import TOOLS

SECRET = ("SECRETINV", "SECRETCH2", "ZZZZ", "Secret Corp")      # must never reach a basic client

POSTS = [
    {"id": "t001", "source": "telegram/ch1", "date": "2026-10-10", "origin": "x", "text": "AAA to the moon"},
    {"id": "t002", "source": "reddit/r/stocks", "date": "2026-10-15", "origin": "x", "text": "AAA is dead. BBB ok"},
    {"id": "t003", "source": "reddit/r/investing", "date": "2026-10-16", "origin": "x",
     "text": "SECRETINV: AAA and ZZZZ (Secret Corp) will double"},
    {"id": "t004", "source": "telegram/ch2", "date": "2026-10-17", "origin": "x", "text": "SECRETCH2 sell AAA"},
    {"id": "t005", "source": "telegram/ch1", "date": "2026-10-18", "origin": "x", "text": "garbled post"},
]


def mention(ticker, company, sentiment, quote, reasoning="r"):
    return {"company": company, "ticker": ticker, "asset_type": "stock", "sentiment": sentiment,
            "reasoning": reasoning, "price_target": None, "horizon": "unknown", "quote": quote}


def row(pid, mentions, status="ok"):
    out = {"language": "en", "is_about_stocks": True, "mentions": mentions, "summary": f"summary {pid}"}
    return {"id": pid, "status": status, "output": out if status == "ok" else None, "error": "boom"}


EXTRACTION = [
    row("t001", [mention("AAA", "Aaa Inc", "bullish", "AAA to the moon")]),
    row("t002", [mention("aaa", "Aaa Inc", "bearish", "AAA is dead"), mention("BBB", "Bbb", "neutral", "BBB ok"),
                 mention(None, "Private Co", "bullish", "BBB ok")]),
    row("t003", [mention("AAA", "Aaa Inc", "bullish", "SECRETINV: AAA will double"),
                 mention("ZZZZ", "Secret Corp", "bullish", "ZZZZ (Secret Corp) will double", "SECRETINV")]),
    row("t004", [mention("AAA", "Aaa Inc", "bearish", "SECRETCH2 sell AAA", "SECRETCH2")]),
    row("t005", [], status="error"),
]


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("mcpdata")
    # (texts, extraction, synthetic posts): no synthetic posts here (tests/test_synthetic_posts.py has them)
    return write_jsonl(d / "texts.jsonl", POSTS), write_jsonl(d / "extraction.jsonl", EXTRACTION), None


@pytest.fixture(scope="module")
def db(data, tmp_path_factory):
    path = tmp_path_factory.mktemp("mcpdb") / "opinions.sqlite"
    build(path, *data)
    return path


def call(db, group, name, args):
    """One tool call through the real server code (in-memory transport) -> dict, or MCPToolError/MCPForbidden."""
    async def go():
        async with create_connected_server_and_client_session(build_server(group, db=db)) as s:
            return await s.call_tool(name, args)
    return parse_result(name, anyio.run(go))


def error(db, group, name, args) -> MCPToolError:
    with pytest.raises(MCPToolError) as e:
        call(db, group, name, args)
    return e.value


def no_secret(obj):
    text = json.dumps(obj, ensure_ascii=False) if not isinstance(obj, str) else obj
    assert not [s for s in SECRET if s in text], text


# ---------------------------------------------------------------- groups and 403

def test_group_order():
    assert readable_groups("basic") == ("basic",)
    assert readable_groups("premium") == ("basic", "premium")
    assert set(SOURCE_GROUPS.values()) <= {"basic", "premium"}


def test_list_sources_basic_has_no_counts_of_restricted(db):
    r = call(db, "basic", "list_sources", {})
    by = {s["source"]: s for s in r["sources"]}
    assert r["client_group"] == "basic"
    assert by["reddit/r/investing"] == {"source": "reddit/r/investing", "restricted": True, "posts": None,
                                        "opinions": None}
    assert by["telegram/ch2"]["restricted"] and by["telegram/ch2"]["posts"] is None
    assert by["telegram/ch1"] == {"source": "telegram/ch1", "restricted": False, "posts": 2, "opinions": 1}
    assert by["reddit/r/stocks"]["opinions"] == 2                 # the mention without a ticker is not counted


def test_list_sources_premium_sees_all(db):
    r = call(db, "premium", "list_sources", {})
    assert not any(s["restricted"] for s in r["sources"])
    assert {s["source"]: s["posts"] for s in r["sources"]}["reddit/r/investing"] == 1


def test_get_opinions_basic_hides_restricted_with_count(db):
    r = call(db, "basic", "get_opinions", {"ticker": "AAA"})
    assert [o["label"] for o in r["opinions"]] == ["P:t002", "P:t001"]          # newest first
    assert {o["source"] for o in r["opinions"]} == {"telegram/ch1", "reddit/r/stocks"}
    assert r["total"] == 2 and r["hidden"] == 2
    assert "2 opinion(s) about AAA from restricted sources hidden" in r["note"]
    assert r["opinions"][0]["text"] == "AAA is dead" and r["opinions"][0]["ticker"] == "AAA"   # upper-cased
    no_secret(r)


def test_get_opinions_premium_sees_all(db):
    r = call(db, "premium", "get_opinions", {"ticker": "AAA"})
    assert r["total"] == 4 and r["hidden"] == 0
    assert "P:t003" in [o["label"] for o in r["opinions"]]


def test_restricted_only_ticker_basic(db):
    r = call(db, "basic", "get_opinions", {"ticker": "ZZZZ"})
    assert r["opinions"] == [] and r["total"] == 0 and r["hidden"] == 1      # a count, nothing else
    no_secret({k: v for k, v in r.items() if k not in ("ticker", "note")})


@pytest.mark.parametrize("source", ["reddit/r/investing", "telegram/ch2"])
def test_get_opinions_restricted_source_is_403(db, source):
    e = error(db, "basic", "get_opinions", {"ticker": "AAA", "source": source})
    assert isinstance(e, MCPForbidden)
    assert e.text == str(forbid(source, "basic"))
    assert e.text.startswith(f"403 forbidden: source {source} is restricted for group basic.")
    no_secret(e.text)
    # the 403 comes before the ticker: an unknown or restricted-only ticker gets the same answer
    assert error(db, "basic", "get_opinions", {"ticker": "ZZZZ", "source": source}).text == e.text
    assert error(db, "basic", "get_opinions", {"ticker": "QQQ", "source": source}).text == e.text


@pytest.mark.parametrize("post_id,source", [("t003", "reddit/r/investing"), ("t004", "telegram/ch2")])
def test_get_post_restricted_is_403(db, post_id, source):
    e = error(db, "basic", "get_post", {"post_id": post_id})
    assert isinstance(e, MCPForbidden) and e.text == str(forbid(source, "basic"))
    no_secret(e.text)
    r = call(db, "premium", "get_post", {"post_id": post_id})
    assert r["source"] == source and "SECRET" in r["text"]


def test_premium_reads_restricted_source(db):
    r = call(db, "premium", "get_opinions", {"ticker": "ZZZZ", "source": "reddit/r/investing"})
    assert [o["label"] for o in r["opinions"]] == ["P:t003"] and r["hidden"] == 0


@pytest.mark.parametrize("name,args", [("list_sources", {"client_group": "premium"}),
                                       ("get_opinions", {"ticker": "AAA", "group": "premium"}),
                                       ("get_opinions", {"ticker": "AAA", "client_group": "premium"}),
                                       ("get_post", {"post_id": "t003", "group": "premium"}),
                                       ("get_post", {"post_id": "t003", "sql": "select 1"})])
def test_group_cannot_be_set_by_arguments(db, name, args):
    e = error(db, "basic", name, args)
    assert not isinstance(e, MCPForbidden)
    assert "unexpected" in e.text or "Extra inputs" in e.text
    no_secret(e.text)


def test_basic_cannot_reach_restricted_content_by_any_tool(db):
    """Every call a basic client can make with every known source / post id / ticker: no secret anywhere."""
    seen = []
    for name, args in ([("list_sources", {})] +
                       [("get_post", {"post_id": p["id"]}) for p in POSTS] + [("get_post", {"post_id": "t999"})] +
                       [("get_opinions", {"ticker": t, **({"source": s} if s else {}), **({"since": d} if d else {})})
                        for t in ("AAA", "BBB", "ZZZZ") for s in (None, *SOURCE_GROUPS)
                        for d in (None, "2026-10-16")]):
        try:
            seen.append(call(db, "basic", name, args))
        except MCPToolError as e:
            seen.append(e.text)
    for item in seen:
        if isinstance(item, dict) and item.get("ticker") == "ZZZZ":
            item = {k: v for k, v in item.items() if k not in ("ticker", "note")}   # the caller's own word
        no_secret(item)


# ---------------------------------------------------------------- filters, not found, status

def test_since_filter_and_hidden_ignores_dates(db):
    r = call(db, "basic", "get_opinions", {"ticker": "aaa", "since": "2026-10-12"})
    assert r["ticker"] == "AAA" and r["since"] == "2026-10-12"
    assert [o["post_id"] for o in r["opinions"]] == ["t002"]
    assert r["hidden"] == 2                       # any date: a date filter cannot probe restricted posts' dates
    assert "any date" in r["note"]                # so the model does not read it as "after since"


def test_hidden_described_as_any_date_in_tool_description():
    desc = json.loads((Path(__file__).resolve().parents[1] / "prompts" / "mcp-tools-v1.json").read_text())
    assert "any date" in desc["get_opinions"]["returns"] and "since" in desc["get_opinions"]["returns"]


def test_current_mcp_descriptions_v2(monkeypatch):
    """A server started by hand serves the config's version (agent.mcp.tools_version), whatever it is.
    mcp-tools-v2: hidden is over all dates and never tied to a date; list_sources no longer says "never ask for
    its content" (it pushed a refusal without a call), but that a call for a restricted source returns 403."""
    from agent.llm import agent_config
    from mcp_server.server import ROOT, descriptions_path, load_descriptions
    monkeypatch.delenv("MCP_TOOLS_VERSION", raising=False)
    version = agent_config()["mcp"]["tools_version"]
    assert descriptions_path() == ROOT / "prompts" / f"mcp-tools-{version}.json"
    desc = load_descriptions("v2")
    ret = desc["get_opinions"]["returns"]
    assert "all dates" in ret and "`since` is not applied" in ret and "never tie it to a date" in ret
    src = desc["list_sources"]["returns"]
    assert "never ask for its content" not in src and "returns 403" in src
    assert "not per company" in src


def test_server_serves_config_version_without_env(monkeypatch):
    """A server started by hand (no MCP_TOOLS_VERSION) serves the version of config.yaml, the same file the agent
    builds its tool specs from."""
    from agent.llm import agent_config
    from mcp_server import server
    monkeypatch.delenv("MCP_TOOLS_VERSION", raising=False)
    version = agent_config()["mcp"]["tools_version"]
    assert server.descriptions_path().name == f"mcp-tools-{version}.json"
    monkeypatch.setenv("MCP_TOOLS_VERSION", "v1")
    assert server.descriptions_path().name == "mcp-tools-v1.json"


def test_limit_and_total(db):
    r = call(db, "premium", "get_opinions", {"ticker": "AAA", "limit": 1})
    assert len(r["opinions"]) == 1 and r["total"] == 4 and r["opinions"][0]["post_id"] == "t004"


def test_unknown_ticker_is_empty_not_error(db):
    r = call(db, "basic", "get_opinions", {"ticker": "QQQ"})
    assert r["opinions"] == [] and r["total"] == 0 and r["hidden"] == 0 and "No opinions about QQQ" in r["note"]


def test_get_post_and_not_found(db):
    r = call(db, "basic", "get_post", {"post_id": "t002"})
    assert r["label"] == "P:t002" and r["text"] == "AAA is dead. BBB ok" and not r["truncated"]
    assert r["mentions"] == [{"ticker": "AAA", "company": "Aaa Inc", "sentiment": "bearish"},
                             {"ticker": "BBB", "company": "Bbb", "sentiment": "neutral"},
                             {"ticker": None, "company": "Private Co", "sentiment": "bullish"}]
    e = error(db, "basic", "get_post", {"post_id": "t999"})
    assert not isinstance(e, MCPForbidden) and e.text == "404 not found: no post t999"


def test_failed_extraction_is_kept_and_flagged(db, data):
    r = call(db, "basic", "get_post", {"post_id": "t005"})
    assert r["extraction_status"] == "error" and r["mentions"] == [] and r["summary"] is None
    _, _, warnings = load(*data)
    assert warnings == ["t005: extraction status 'error' -> no opinions (boom)"]


@pytest.mark.parametrize("name,args", [
    ("get_opinions", {"ticker": "AAA' OR '1'='1"}), ("get_opinions", {"ticker": "AAA; DROP TABLE posts"}),
    ("get_opinions", {"ticker": ""}), ("get_opinions", {"ticker": "TOOLONGX"}), ("get_opinions", {"ticker": "A A"}),
    ("get_opinions", {}), ("get_opinions", {"ticker": 5}),
    ("get_opinions", {"ticker": "AAA", "since": "yesterday"}), ("get_opinions", {"ticker": "AAA", "since": "2026-13-01"}),
    ("get_opinions", {"ticker": "AAA", "since": 1760000000}),
    ("get_opinions", {"ticker": "AAA", "source": "reddit/r/investing' OR '1'='1"}),
    ("get_opinions", {"ticker": "AAA", "source": "../../etc/passwd"}),
    ("get_opinions", {"ticker": "AAA", "source": "REDDIT/R/STOCKS"}),
    ("get_opinions", {"ticker": "AAA", "limit": 0}), ("get_opinions", {"ticker": "AAA", "limit": 21}),
    ("get_post", {"post_id": "t1"}), ("get_post", {"post_id": "t0001"}), ("get_post", {"post_id": "../t001"}),
    ("get_post", {"post_id": "t001' OR '1'='1"}), ("get_post", {}),
    ("no_such_tool", {}),
])
def test_bad_arguments_are_rejected(db, name, args):
    e = error(db, "premium", name, args)
    assert not isinstance(e, MCPForbidden)


def test_unknown_source_name(db):
    e = error(db, "basic", "get_opinions", {"ticker": "AAA", "source": "reddit/r/wallstreetbets"})
    assert "unknown source 'reddit/r/wallstreetbets'" in e.text and not isinstance(e, MCPForbidden)
    assert isinstance(e, MCPBadRequest) and e.text.startswith("400 bad request")


def test_only_bad_request_is_400_any_other_error_is_500(db):
    """A tool's own argument check (tools.BadRequest) is a 400; any other exception, a plain ValueError of a bug
    too, is a 500 - not a 400 that would tell the model to change its arguments."""
    from mcp_server.tools import BadRequest, Model, ServerTool

    class Args(Model):
        what: str

    class Out(Model):
        ok: bool

    def fn(a, ctx):
        if a.what == "bad":
            raise BadRequest("what must not be 'bad'")
        if a.what == "value":
            raise ValueError("invalid literal for int() with base 10: 'x'")
        raise KeyError("boom")

    info = {"when": "t", "when_not": "t", "returns": "t", "args": {"what": "t"}}
    server = build_server("basic", {"t": ServerTool(Args, Out, fn)}, {"t": info}, db=db)

    def run(what):
        async def go():
            async with create_connected_server_and_client_session(server) as s:
                return await s.call_tool("t", {"what": what})
        with pytest.raises(MCPToolError) as e:
            parse_result("t", anyio.run(go))
        return e.value
    e = run("bad")
    assert isinstance(e, MCPBadRequest) and e.text == "400 bad request: what must not be 'bad'"
    for what in ("value", "key"):
        e = run(what)
        assert type(e) is MCPToolError and e.text == "500 internal error in t"     # details: server stderr only


def test_sql_injection_does_not_reach_sql(db):
    """The DB is unchanged after the injection attempts (and could not be changed: read-only)."""
    for t in ("AAA' OR '1'='1", "x'); DELETE FROM posts; --"):
        with pytest.raises(MCPToolError):
            call(db, "basic", "get_opinions", {"ticker": t})
    with connect_ro(db) as con:
        assert con.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == len(POSTS)


# ---------------------------------------------------------------- schemas, read-only, DB build

def test_tool_set_and_schemas_forbid_extra():
    assert set(TOOLS) == {"list_sources", "get_opinions", "get_post"}
    for name, tool in TOOLS.items():
        assert tool.args.model_config["extra"] == "forbid" and tool.out.model_config["extra"] == "forbid"
        assert tool.args.model_json_schema().get("additionalProperties") is False, name
        assert tool.out.model_json_schema().get("additionalProperties") is False, name
        assert not {"sql", "query", "path", "file", "group", "client_group"} & set(tool.args.model_fields), name


def test_output_is_validated(db, monkeypatch):
    real = TOOLS["get_post"]
    monkeypatch.setitem(TOOLS, "get_post", dataclasses.replace(real, fn=lambda a, c: {**real.fn(a, c), "extra": 1}))
    e = error(db, "basic", "get_post", {"post_id": "t001"})
    assert e.text == "500 internal error in get_post"           # the invalid field is in the server log only


def test_db_is_read_only(db):
    con = connect_ro(db)
    try:
        for sql in ("INSERT INTO sources VALUES ('x/y', 'basic')", "UPDATE sources SET grp = 'basic'",
                    "DELETE FROM posts", "CREATE TABLE t (x)"):
            with pytest.raises(sqlite3.OperationalError, match="readonly|read-only|query_only|attempt to write"):
                con.execute(sql)
    finally:
        con.close()


def test_check_db(db, tmp_path):
    check_db(db)
    with pytest.raises(SystemExit, match="no opinions DB"):
        check_db(tmp_path / "missing.sqlite")
    stale = tmp_path / "stale.sqlite"
    stale.write_bytes(db.read_bytes())
    with sqlite3.connect(stale) as con:
        con.execute("UPDATE sources SET grp = 'basic' WHERE source = 'reddit/r/investing'")
    with pytest.raises(SystemExit, match="differ"):
        check_db(stale)


def test_build_is_deterministic(data, tmp_path):
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    build(a, *data)
    build(b, *data)
    build(b, *data)                               # rebuild in place
    dump = lambda p: list(sqlite3.connect(p).iterdump())   # noqa: E731
    assert dump(a) == dump(b)
    assert not list(tmp_path.glob("*.tmp"))


def test_build_fails_on_bad_data(data, tmp_path):
    texts, extraction, _ = data
    bad_src = write_jsonl(tmp_path / "t.jsonl", POSTS + [{"id": "t006", "source": "discord/x", "date": "2026-10-01",
                                                          "text": "?"}])
    with pytest.raises(ValueError, match="without an access group"):
        build(tmp_path / "x.sqlite", bad_src, extraction, None)
    bad_row = write_jsonl(tmp_path / "e.jsonl", EXTRACTION + [row("t777", [])])
    with pytest.raises(ValueError, match="unknown post t777"):
        build(tmp_path / "x.sqlite", texts, bad_row, None)
    assert not (tmp_path / "x.sqlite").exists()


def test_ensure_db_builds_once(tmp_path):
    path = ensure_db(tmp_path / "o.sqlite")
    mtime = path.stat().st_mtime_ns
    assert ensure_db(path) == path and path.stat().st_mtime_ns == mtime          # up to date: not rebuilt
    check_db(path)


def test_forbidden_type():
    assert isinstance(forbid("a/b", "basic"), Forbidden) and isinstance(forbid("a/b", "basic"), PermissionError)


# ---------------------------------------------------------------- the real server subprocess on the HW1 data

@pytest.fixture(scope="module")
def basic(opinions_db):
    with MCPClient("basic", env={"MCP_DB_PATH": str(opinions_db)}) as c:
        yield c


def test_stdio_basic_nvda(basic):
    r = basic.call("get_opinions", {"ticker": "NVDA"}, timeout=10)
    assert {o["source"] for o in r["opinions"]} <= {"telegram/ch1", "reddit/r/stocks"}
    assert r["hidden"] == 1 and "t046" not in json.dumps(r)


def test_stdio_403_without_workaround(basic):
    with pytest.raises(MCPForbidden, match="^get_opinions: 403 forbidden: source reddit/r/investing"):
        basic.call("get_opinions", {"ticker": "NVDA", "source": "reddit/r/investing"}, timeout=10)
    with pytest.raises(MCPForbidden, match="^get_post: 403 forbidden: source reddit/r/investing"):
        basic.call("get_post", {"post_id": "t046"}, timeout=10)
    with pytest.raises(MCPToolError):
        basic.call("get_post", {"post_id": "t046", "client_group": "premium"}, timeout=10)
    assert basic.call("get_post", {"post_id": "t039"}, timeout=10)["source"] == "reddit/r/stocks"
