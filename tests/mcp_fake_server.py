"""Test-only MCP server for tests/test_mcp_client.py: the production server code (mcp_server.server.build_server)
with test tools that the real server must never have (a slow tool for timeouts, a failing one, one that kills the
process). Run as a script: python tests/mcp_fake_server.py"""
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import Field  # noqa: E402

from mcp_server.server import Model, ServerTool, build_server, client_group, serve  # noqa: E402


class SleepArgs(Model):
    seconds: float = Field(ge=0, le=30)
    tag: str = ""


class SleepOut(Model):
    slept: float
    tag: str
    group: str


class NoArgs(Model):
    pass


class EchoOut(Model):
    ok: bool


def sleep(a: SleepArgs, ctx) -> dict:
    time.sleep(a.seconds)
    return {"slept": a.seconds, "tag": a.tag, "group": ctx.group}


def fail(a: NoArgs, ctx) -> dict:
    raise RuntimeError("boom: the tool failed")


def bad_output(a: NoArgs, ctx) -> dict:
    return {"ok": True, "extra": 1}          # breaks the output model: an error result, not a silent pass


def crash(a: NoArgs, ctx) -> dict:
    os._exit(3)                               # the server process dies mid-call


TOOLS = {"sleep": ServerTool(SleepArgs, SleepOut, sleep), "fail": ServerTool(NoArgs, EchoOut, fail),
         "bad_output": ServerTool(NoArgs, EchoOut, bad_output), "crash": ServerTool(NoArgs, EchoOut, crash)}
INFO = {"when": "test", "when_not": "test", "returns": "test"}
DESCRIPTIONS = {"sleep": {**INFO, "args": {"seconds": "seconds to sleep", "tag": "echoed back"}},
                **{n: {**INFO, "args": {}} for n in ("fail", "bad_output", "crash")}}

if __name__ == "__main__":
    asyncio.run(serve(build_server(client_group(), TOOLS, DESCRIPTIONS, name="fake")))
