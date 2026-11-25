"""Access rules of the MCP server, in one place: source -> group, the client's group (env only), the 403.

A group may read the sources of its own level and below: basic < premium. The client's group is read from the env
MCP_CLIENT_GROUP once at server startup, never from a tool argument.
"""
import os

GROUPS = ("basic", "premium")                   # in order of access: a group reads its level and the ones before
DEFAULT_GROUP = "basic"

# THE source -> group map. build_db copies it into the DB's `sources` table; the server refuses to start when
# the DB's table differs from it (a stale DB), so the map and the DB cannot disagree silently.
SOURCE_GROUPS = {
    "telegram/ch1": "basic",
    "reddit/r/stocks": "basic",
    "reddit/r/investing": "premium",
    "telegram/ch2": "premium",
}


class Forbidden(PermissionError):
    """403: the client's group may not read this source. The message names only the source and the group."""


def client_group(env=os.environ) -> str:
    """The access group of the client, from the env only. An unknown value stops the server (fail closed)."""
    group = env.get("MCP_CLIENT_GROUP", DEFAULT_GROUP).strip() or DEFAULT_GROUP
    if group not in GROUPS:
        raise SystemExit(f"mcp_server: MCP_CLIENT_GROUP={group!r} is not one of {', '.join(GROUPS)}")
    return group


def readable_groups(group: str) -> tuple[str, ...]:
    """Source groups the client's group may read (for SQL: `grp IN (...)`)."""
    return GROUPS[:GROUPS.index(group) + 1]


def can_read(group: str, source_group: str) -> bool:
    return source_group in readable_groups(group)


def forbid(source: str, group: str) -> Forbidden:
    """The one 403 of every tool. Raise the result: `raise forbid(source, group)`."""
    return Forbidden(f"403 forbidden: source {source} is restricted for group {group}. This client has no access "
                     f"to its posts or opinions, and there is no other way to get them.")
