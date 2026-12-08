"""HW4 A6: no blocking I/O inside `async def` (AST over api/, agent/, guardrails/, obs/) and only the
redis.asyncio client in api/. Calls in a sync function nested in an async def are not checked: such a function
runs in a thread (executor / to_thread)."""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("api", "agent", "guardrails", "obs")
# sync shims (asyncio.run inside): agent.loop run_agent / run_turn / execute / final_answer, evals run_task / run_all;
# an awaited call of the same name (e.g. `await pipe.execute()` of redis.asyncio) is async and not flagged
SYNC_LOOP = {"run_agent", "run_turn", "execute", "final_answer", "run_task", "run_all"}
SYNC_QUALIFIED = {("sqlite3", "connect")}        # blocking module.function calls (use asyncio.to_thread)
SYNC_REDIS = {"Redis", "StrictRedis"}


def files(packages=PACKAGES):
    for pkg in packages:
        d = ROOT / pkg
        if d.is_dir():
            yield from sorted(d.rglob("*.py"))


def imported_from(tree, module: str) -> set[str]:
    """Local names bound by `from <module> import name [as alias]`."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module and node.level == 0:
            names |= {a.asname or a.name for a in node.names}
    return names


def own_nodes(fn):
    """Nodes of an async def body, not descending into nested functions, lambdas or classes."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def violations(path: Path, root: Path = ROOT) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    time_sleep = {n for n in imported_from(tree, "time") if n == "sleep"}
    sync_redis = imported_from(tree, "redis") & SYNC_REDIS
    qualified = {n for mod, fname in SYNC_QUALIFIED for n in imported_from(tree, mod) if n == fname}
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        nodes = list(own_nodes(fn))
        awaited = {id(n.value) for n in nodes if isinstance(n, ast.Await)}
        for node in nodes:
            where = f"{path.relative_to(root)}:{getattr(node, 'lineno', '?')} in async def {fn.name}"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "requests":
                out.append(f"{where}: requests.{node.attr}")
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            base = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
            if (base == "time" and name == "sleep") or (isinstance(f, ast.Name) and name in time_sleep):
                out.append(f"{where}: time.sleep")
            elif name == "OpenAI":
                out.append(f"{where}: sync OpenAI(")
            elif (base == "redis" and name in SYNC_REDIS) or (isinstance(f, ast.Name) and name in sync_redis):
                out.append(f"{where}: sync redis.{name}(")
            elif (base, name) in SYNC_QUALIFIED or (isinstance(f, ast.Name) and name in qualified):
                out.append(f"{where}: blocking {base or ''}{'.' if base else ''}{name}( (use asyncio.to_thread)")
            elif name in SYNC_LOOP and id(node) not in awaited:
                out.append(f"{where}: sync {name}( (use await a{name})")
    return out


def test_scanned_packages_exist():
    assert (ROOT / "agent").is_dir()
    assert (ROOT / "api").is_dir(), "api/ package missing"
    # a regular package: tests/api/ on sys.path would otherwise merge into a namespace package `api`
    assert (ROOT / "api" / "__init__.py").is_file(), "api/__init__.py missing"


def test_no_sync_io_in_async_def():
    found = [v for p in files() for v in violations(p)]
    assert not found, "blocking calls inside async def:\n" + "\n".join(found)


ALLOWED_REDIS = ("redis.asyncio", "redis.exceptions")


def redis_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if (a.name == "redis" or a.name.startswith("redis.")) and not a.name.startswith(ALLOWED_REDIS):
                    bad.append(f"{path.relative_to(ROOT)}:{node.lineno}: import {a.name}")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            m = node.module
            if m == "redis":
                bad += [f"{path.relative_to(ROOT)}:{node.lineno}: from redis import {a.name}"
                        for a in node.names if a.name not in ("asyncio", "exceptions")]
            elif m.startswith("redis.") and not m.startswith(ALLOWED_REDIS):
                bad.append(f"{path.relative_to(ROOT)}:{node.lineno}: from {m} import ...")
    return bad


def test_api_uses_only_redis_asyncio():
    found = [b for p in files(("api",)) for b in redis_imports(p)]
    assert not found, "api/ must use only redis.asyncio (and redis.exceptions):\n" + "\n".join(found)


@pytest.mark.parametrize("src,bad", [
    ("import time\nasync def f():\n    time.sleep(1)\n", True),
    ("from time import sleep\nasync def f():\n    sleep(1)\n", True),
    ("import requests\nasync def f():\n    requests.get('x')\n", True),
    ("from openai import OpenAI\nasync def f():\n    OpenAI()\n", True),
    ("import redis\nasync def f():\n    redis.Redis()\n", True),
    ("from agent import loop\nasync def f():\n    loop.run_turn(1)\n", True),
    ("import asyncio\nasync def f():\n    await asyncio.sleep(1)\n", False),
    ("import time\nasync def f():\n    def g():\n        time.sleep(1)\n    return g\n", False),
    ("import time\ndef f():\n    time.sleep(1)\n", False),
    ("from openai import AsyncOpenAI\nasync def f():\n    AsyncOpenAI()\n", False),
    ("from agent import loop\nasync def f():\n    await loop.arun_turn(1)\n", False),
    ("import sqlite3\nasync def f():\n    sqlite3.connect('x')\n", True),
    ("from sqlite3 import connect\nasync def f():\n    connect('x')\n", True),
    ("import sqlite3\nasync def f():\n    def g():\n        return sqlite3.connect('x')\n    return g\n", False),
    ("from agent.loop import execute\nasync def f():\n    execute(1)\n", True),
    ("from agent import loop\nasync def f():\n    loop.final_answer(1)\n", True),
    ("from evals.agent import run\nasync def f():\n    run.run_task(1)\n", True),
    ("from evals.agent import run\nasync def f():\n    run.run_all(1)\n", True),
    ("async def f(pipe):\n    await pipe.execute()\n", False),
    ("from agent.loop import aexecute\nasync def f():\n    await aexecute(1)\n", False),
])
def test_checker_itself(tmp_path, src, bad):
    p = tmp_path / "probe.py"
    p.write_text(src)
    assert bool(violations(p, root=tmp_path)) is bad
