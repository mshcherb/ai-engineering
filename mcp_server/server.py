"""Own read-only MCP server over the HW1 investor opinions (stdio transport).

    python -m mcp_server.build_db                     # make mcp-db: the DB first (the server never writes it)
    python -m mcp_server.server                       # make mcp; group "basic"
    MCP_CLIENT_GROUP=premium python -m mcp_server.server

The agent starts it as a subprocess (agent.mcp_client.MCPClient); Claude Desktop / Claude Code can start it the same
way. It speaks MCP over stdin/stdout, so nothing but protocol messages may be printed to stdout.

Rules (CLAUDE.md, hard rules for HW3):
  - read-only: no tool writes anything;
  - the client's access group comes ONLY from the env MCP_CLIENT_GROUP, read once at startup; no tool has an
    argument that could change it;
  - every tool has a Pydantic input model AND output model with extra="forbid"; the server validates both;
  - tool descriptions are not in code: they are loaded from prompts/mcp-tools-<version>.json (env
    MCP_TOOLS_VERSION, else config.yaml agent.mcp.tools_version; the agent builds its tool specs from the same
    file; fields when, when_not, args, returns); a tool without a description, or with a description of a parameter it does not
    have, stops the server at startup.

Design: the low-level mcp.server.lowlevel.Server, not FastMCP. FastMCP derives the input schema from the
function signature and the description from the docstring, and ignores unknown arguments; here the schemas are
our own extra="forbid" models, the descriptions come from the JSON file, and one dispatch function (call_tool)
validates input and output for every tool. The access checks are in the tools, through one helper
(access.forbid), because only the tool knows which source a request touches.

Modules: access.py (groups, source -> group map, the 403), build_db.py (the only writer of the DB), db.py
(read-only connections, startup check), tools.py (models and tool functions). The DB path comes from the env
MCP_DB_PATH (default data/mcp/opinions.sqlite); a missing or stale DB stops the server with what to run.
"""
import asyncio
import json
import os
import re
import sys
import traceback
from pathlib import Path

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ValidationError

from mcp_server.access import Forbidden, client_group
from mcp_server.db import check_db, db_path
from mcp_server.tools import TOOLS, BadRequest, Context, Model, NotFound, ServerTool  # noqa: F401 - re-exported

ROOT = Path(__file__).resolve().parent.parent
SERVER_NAME = "hw1-opinions"
SERVER_VERSION = "0.3.0"         # 0.3.0: tools version from config.yaml (errors surface), t902
TOOLS_VERSION = "v1"            # last resort only: env MCP_TOOLS_VERSION, else config.yaml agent.mcp.tools_version, else this


# ---------------------------------------------------------------- descriptions -> MCP tool list

def config_tools_version() -> str | None:
    """agent.mcp.tools_version of config.yaml: a server started by hand (make mcp, Claude Desktop) serves the same
    descriptions as the one the agent starts (the agent passes MCP_TOOLS_VERSION from the same setting).
    No config.yaml at all -> None (the TOOLS_VERSION fallback). A config that exists but cannot be read (PyYAML
    missing, a YAML error, a wrong structure, a non-string version) stops the start with the reason on stderr:
    a silent fallback to v1 would serve other descriptions than the agent's (review 1 of step 3)."""
    path = ROOT / "config.yaml"
    if not path.is_file():
        return None
    try:
        import yaml
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        version = ((cfg.get("agent") or {}).get("mcp") or {}).get("tools_version")
    except Exception as e:                                       # noqa: BLE001 - ImportError, YAMLError, OSError, ...
        print(f"mcp_server: cannot read agent.mcp.tools_version from {path.name}: {type(e).__name__}: {e}",
              file=sys.stderr)
        raise SystemExit(f"mcp_server: {path.name} unreadable ({type(e).__name__}); fix it or set MCP_TOOLS_VERSION")
    if version is not None and not isinstance(version, str):
        print(f"mcp_server: agent.mcp.tools_version in {path.name} is not a string: {version!r}", file=sys.stderr)
        raise SystemExit(f"mcp_server: bad agent.mcp.tools_version {version!r}")
    return version


def descriptions_path(version: str | None = None) -> Path:
    """prompts/mcp-tools-<version>.json; version from the argument, else env MCP_TOOLS_VERSION, else config.yaml
    agent.mcp.tools_version, else TOOLS_VERSION."""
    version = version or os.environ.get("MCP_TOOLS_VERSION") or config_tools_version() or TOOLS_VERSION
    if not re.fullmatch(r"v\d+", version):
        raise SystemExit(f"mcp_server: MCP_TOOLS_VERSION={version!r} is not like v1")
    path = ROOT / "prompts" / f"mcp-tools-{version}.json"
    if not path.is_file():
        raise SystemExit(f"mcp_server: no tool descriptions {path.relative_to(ROOT)}")
    return path


def load_descriptions(version: str | None = None) -> dict[str, dict]:
    return json.loads(descriptions_path(version).read_text(encoding="utf-8"))


def describe(info: dict) -> str:
    """One description text for the model from the when / when_not / returns fields."""
    return f"{info['when']}\nDo NOT use it for: {info['when_not']}\nReturns: {info['returns']}"


def mcp_tool(name: str, tool: ServerTool, info: dict) -> types.Tool:
    """MCP tool definition: JSON schemas from our models, the argument descriptions from the file."""
    params = set(tool.args.model_fields)
    described = set(info.get("args") or {})
    if params != described:
        raise SystemExit(f"mcp_server: {name}: parameters {sorted(params)} but descriptions for {sorted(described)}")
    schema = tool.args.model_json_schema()
    for p, text in info["args"].items():
        schema["properties"][p]["description"] = text
    return types.Tool(name=name, description=describe(info), inputSchema=schema,
                      outputSchema=tool.out.model_json_schema())


def build_server(group: str, tools: dict[str, ServerTool] = TOOLS, descriptions: dict[str, dict] | None = None,
                 name: str = SERVER_NAME, db: Path | None = None) -> Server:
    """The server with its tools; every tool must have a description (else SystemExit at startup).
    `tools` / `descriptions` are parameters only so that tests can build a server with test tools."""
    descriptions = load_descriptions() if descriptions is None else descriptions
    missing = sorted(set(tools) - set(descriptions))
    if missing:
        raise SystemExit(f"mcp_server: no description for tool(s) {missing}")
    defs = [mcp_tool(n, t, descriptions[n]) for n, t in tools.items()]
    ctx = Context(group, db)
    server = Server(name, version=SERVER_VERSION)

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return defs

    @server.call_tool(validate_input=False)     # our Pydantic models validate (the same schema, one message format)
    async def _call_tool(tool_name: str, arguments: dict) -> dict:
        """Every error is an MCP error result (isError) whose text starts with a status code the client maps
        to an exception (agent.mcp_client): 400 bad arguments (the input model, or tools.BadRequest raised by a
        tool), 403 restricted source, 404 no such item, 500 our bug (any other exception, a plain ValueError
        too, or an output that breaks the output model: "500 internal error in <tool>", details only in the
        server's stderr). The 403 / 404 texts come from the tools (access.forbid, tools.NotFound)."""
        tool = tools.get(tool_name)
        if tool is None:
            raise ToolError(f"400 bad request: unknown tool {tool_name!r}")
        try:
            args = tool.args.model_validate(arguments or {})
        except ValidationError as e:
            raise ToolError(f"400 bad request: invalid arguments for {tool_name}: {brief_errors(e)}") from None
        try:                                    # in a worker thread: a slow tool does not block other requests
            result = await anyio.to_thread.run_sync(tool.fn, args, ctx)
        except (Forbidden, NotFound):
            raise
        except BadRequest as e:                 # a tool's check of an argument value (e.g. an unknown source)
            raise ToolError(f"400 bad request: {e}") from None
        except Exception as e:                  # noqa: BLE001 - our bug (a plain ValueError too): reported, go on
            log(f"500 in {tool_name}: {type(e).__name__}: {e}\n" + "".join(traceback.format_exception(e)))
            raise ToolError(internal_error(tool_name)) from None
        if isinstance(result, BaseModel):
            result = result.model_dump(mode="json")
        try:
            return tool.out.model_validate(result).model_dump(mode="json")
        except ValidationError as e:
            log(f"500 in {tool_name}: invalid result: {brief_errors(e)}")
            raise ToolError(internal_error(tool_name)) from None

    return server


def internal_error(tool_name: str) -> str:
    """The client's text of a 500: generic. The details (exception, message, traceback, the invalid fields)
    go to the server log only: they may hold DB content or paths, and the model cannot act on them anyway."""
    return f"500 internal error in {tool_name}"


def log(message: str) -> None:
    """The server log: stderr (stdout belongs to the MCP protocol); the agent sends it to agent.mcp.server_log."""
    print(f"mcp_server: {message}", file=sys.stderr, flush=True)


class ToolError(Exception):
    """An error result whose message starts with its status code."""


def brief_errors(e: ValidationError) -> str:
    """One line per error without pydantic's URLs: 'since: Input should be a valid date (got '2026-13-01')'."""
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or 'arguments'}: {err['msg']} (got {err.get('input')!r})"
                     for err in e.errors(include_url=False))


async def serve(server: Server) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    db = db_path()
    check_db(db)
    server = build_server(client_group(), db=db)
    asyncio.run(serve(server))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
