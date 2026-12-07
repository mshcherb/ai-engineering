"""Read-only access to the opinions DB (built by mcp_server.build_db; the server never writes).

Every connection is opened with the URI `file:<path>?mode=ro` plus PRAGMA query_only: a write through it fails
with sqlite3.OperationalError. One short connection per tool call (tools run in worker threads; an sqlite3
connection must not be shared between threads), closed when the call ends. Only parameterized queries.
"""
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from mcp_server.access import SOURCE_GROUPS
from mcp_server.build_db import DB_PATH, SCHEMA_VERSION

TABLES = {"meta", "sources", "posts", "opinions"}


def db_path(env=os.environ) -> Path:
    """The DB file: env MCP_DB_PATH (deployment config, e.g. a test DB), else data/mcp/opinions.sqlite."""
    return Path(env.get("MCP_DB_PATH") or DB_PATH)


def connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only = ON")
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def reader(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(connect_ro(path)) as con:
        yield con


def check_db(path: Path) -> None:
    """At server startup: the DB exists, has the expected schema and the same source -> group map as
    mcp_server.access.SOURCE_GROUPS. Otherwise SystemExit with what to do (fail closed: no stale permissions).
    Input files changed since the build (input_warnings): only a warning on stderr, the server keeps serving."""
    hint = "build it with `make mcp-db` (python -m mcp_server.build_db)"
    if not Path(path).is_file():
        raise SystemExit(f"mcp_server: no opinions DB at {path}: {hint}")
    try:
        with reader(path) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not TABLES <= tables:
                raise SystemExit(f"mcp_server: {path} is not an opinions DB (tables {sorted(tables)}): {hint}")
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
            groups = dict(con.execute("SELECT source, grp FROM sources").fetchall())
    except sqlite3.Error as e:
        raise SystemExit(f"mcp_server: cannot read {path}: {e}: {hint}") from None
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise SystemExit(f"mcp_server: {path} has schema {meta.get('schema_version')!r}, expected "
                         f"{SCHEMA_VERSION!r}: re-{hint}")
    if groups != SOURCE_GROUPS:
        raise SystemExit(f"mcp_server: the source groups in {path} differ from mcp_server.access.SOURCE_GROUPS: "
                         f"re-{hint}")
    for w in input_warnings(meta):
        print(f"mcp_server: WARNING {w}", file=sys.stderr, flush=True)


def input_warnings(meta: dict, fingerprint=None) -> list[str]:
    """The DB was built from other data files than the current ones (sha256 in meta vs data/texts.jsonl, the
    HW1 extraction and the synthetic posts): a warning, not a stop. The server never writes the DB, and the access map is checked
    strictly above; stale opinions are served until `make mcp-db` (the agent / eval runner rebuild it before they
    start the server, so this matters for a server started directly, e.g. by Claude Desktop)."""
    from mcp_server.build_db import fingerprint as current
    try:
        now = (fingerprint or current)()
    except OSError as e:
        return [f"cannot check the DB's input files ({e}); serving the DB as built"]
    keys = ("texts_sha256", "extraction", "extraction_sha256", "synthetic_sha256")
    diff = [k for k in keys if meta.get(k) != now.get(k)]
    if not diff:
        return []
    return [f"the opinions DB was built from other input files ({', '.join(diff)} differ from the current data): "
            f"it serves the old data; rebuild with `make mcp-db`"]
