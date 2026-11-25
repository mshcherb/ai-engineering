"""The MCP server's tools over the opinions DB: list_sources, get_opinions, get_post. All read-only.

Each tool is ServerTool(args model, output model, fn(args, ctx) -> dict); both models forbid unknown fields and
the server (mcp_server.server.build_server) validates input and output of every call. ctx (Context) holds the
client's group (from env at startup) and the DB path; no argument can change either.

Access: a source whose group the client may not read is "restricted". Every path to its content raises the one
403 of mcp_server.access.forbid: get_opinions with that source, get_post of its post. get_opinions without a
source returns only readable sources plus `hidden`, the number of opinions about the ticker in restricted
sources (any date: a count per ticker is all a restricted client learns, not dates or content). list_sources
lists restricted sources by name only, without counts. Errors carry no content of restricted posts.
Accepted leak (by design): get_post checks existence before access, so a restricted post id answers 403 (with its
source name) and an unknown one 404: a basic client learns that the id exists and in which source, never its
content. Ids are sequential (t001...) anyway.

SQL: fixed statements with ? parameters; the only assembled parts are fixed fragments and a list of "?" for the
group list. Arguments are validated before any query (ticker / date / source / post id formats, limit range).
"""
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Callable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from mcp_server.access import can_read, forbid, readable_groups
from mcp_server.db import reader

TEXT_CAP = 3000          # characters of a post's text in get_post (longest post now: 2038)
FIELD_CAP = 500          # characters of quote / reasoning / summary (longest now: 173 / 114 / ~300)
LIMIT_MAX = 20

# Explicit ASCII classes, never \w / \d: pydantic's (Rust) regex engine makes those Unicode-aware, so "t١٢٣" or
# "ＮＶＤＡ" would pass a \d / \w pattern.
TICKER_RE = r"^[A-Za-z0-9]{1,6}(\.[A-Za-z]{1,2})?$"     # NVDA, nvda (upper-cased), 005930, EVO.ST
SOURCE_RE = r"^[a-z0-9_]+(/[a-z0-9_]+){1,3}$"            # telegram/ch1, reddit/r/investing
POST_RE = r"^t[0-9]{3}$"                                   # ASCII digits only (no \d: Unicode)


class Model(BaseModel):
    """Base of every tool input and output model: an unknown field is an error."""
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Context:
    """What a tool may know about its caller: fixed at server startup, never taken from tool arguments."""
    group: str
    db: Path | None = None


@dataclass(frozen=True)
class ServerTool:
    args: type[Model]
    out: type[Model]
    fn: Callable[[Model, Context], dict | Model]     # sync; runs in a worker thread (server call_tool)


def cap(text: str | None, n: int = FIELD_CAP) -> str | None:
    if text is None or len(text) <= n:
        return text
    return text[:n].rstrip() + "…"


def label(post_id: str) -> str:
    return f"P:{post_id}"


Ticker = Annotated[str, Field(pattern=TICKER_RE), AfterValidator(str.upper)]
Source = Annotated[str, Field(max_length=64, pattern=SOURCE_RE)]
PostId = Annotated[str, Field(pattern=POST_RE)]


class BadRequest(ValueError):
    """A tool's own check of an argument value (beyond the input model), e.g. an unknown source: the server
    answers 400. Any other exception of a tool is a 500 (our bug), even a ValueError."""


def source_group(con, source: str) -> str:
    """The group of a known source; BadRequest for an unknown one (the known names are public: list_sources)."""
    row = con.execute("SELECT grp FROM sources WHERE source = ?", (source,)).fetchone()
    if row is None:
        known = ", ".join(r[0] for r in con.execute("SELECT source FROM sources ORDER BY source"))
        raise BadRequest(f"unknown source {source!r}; known sources: {known}")
    return row[0]


def in_list(values) -> str:
    return "(" + ", ".join("?" for _ in values) + ")"


# ---------------------------------------------------------------- list_sources

class ListSourcesArgs(Model):
    pass


class SourceInfo(Model):
    source: str
    restricted: bool
    posts: int | None          # None for a restricted source: no counts of what the client cannot read
    opinions: int | None


class ListSourcesOut(Model):
    client_group: str
    sources: list[SourceInfo]
    note: str


def list_sources(args: ListSourcesArgs, ctx: Context) -> dict:
    with reader(ctx.db) as con:
        rows = con.execute(
            "SELECT s.source, s.grp, "
            "  (SELECT COUNT(*) FROM posts p WHERE p.source = s.source), "
            "  (SELECT COUNT(*) FROM opinions o JOIN posts p ON p.post_id = o.post_id "
            "   WHERE p.source = s.source AND o.ticker IS NOT NULL) "
            "FROM sources s ORDER BY s.source").fetchall()
    sources = []
    for source, grp, n_posts, n_ops in rows:
        ok = can_read(ctx.group, grp)
        sources.append({"source": source, "restricted": not ok, "posts": n_posts if ok else None,
                        "opinions": n_ops if ok else None})
    n = sum(s["restricted"] for s in sources)
    note = (f"{n} source(s) are restricted for group {ctx.group}: no access to their posts or opinions."
            if n else f"All sources are readable for group {ctx.group}.")
    return {"client_group": ctx.group, "sources": sources, "note": note}


# ---------------------------------------------------------------- get_opinions

class GetOpinionsArgs(Model):
    ticker: Ticker
    since: date | None = None
    source: Source | None = None
    limit: int = Field(10, ge=1, le=LIMIT_MAX)


class Opinion(Model):
    label: str                 # citation id "P:<post_id>"
    post_id: str
    source: str
    date: str
    ticker: str
    company: str | None
    sentiment: str | None
    horizon: str | None
    price_target: float | None
    reasoning: str | None
    text: str | None           # the quote from the post the opinion is based on


class GetOpinionsOut(Model):
    ticker: str
    since: str | None
    source: str | None
    opinions: list[Opinion]
    total: int                 # matching opinions in readable sources (before `limit`)
    hidden: int                # opinions about the ticker in restricted sources (any date); 0 with `source`
    note: str


OPINION_COLS = ("o.post_id, p.source, p.date, o.ticker, o.company, o.sentiment, o.horizon, o.price_target, "
                "o.reasoning, o.quote")
OPINION_FROM = ("FROM opinions o JOIN posts p ON p.post_id = o.post_id JOIN sources s ON s.source = p.source "
                "WHERE o.ticker = ?")


def get_opinions(args: GetOpinionsArgs, ctx: Context) -> dict:
    groups = readable_groups(ctx.group)
    since = args.since.isoformat() if args.since else None
    with reader(ctx.db) as con:
        if args.source is not None and not can_read(ctx.group, source_group(con, args.source)):
            raise forbid(args.source, ctx.group)        # before anything about the ticker is looked up
        where, params = OPINION_FROM + f" AND s.grp IN {in_list(groups)}", [args.ticker, *groups]
        if since:
            where, params = where + " AND p.date >= ?", params + [since]
        if args.source is not None:
            where, params = where + " AND p.source = ?", params + [args.source]
        total = con.execute(f"SELECT COUNT(*) {where}", params).fetchone()[0]
        rows = con.execute(f"SELECT {OPINION_COLS} {where} ORDER BY p.date DESC, o.post_id DESC, o.idx LIMIT ?",
                           params + [args.limit]).fetchall()
        hidden = 0
        if args.source is None:
            hidden = con.execute(f"SELECT COUNT(*) {OPINION_FROM} AND s.grp NOT IN {in_list(groups)}",
                                 [args.ticker, *groups]).fetchone()[0]
    opinions = [{"label": label(r["post_id"]), "post_id": r["post_id"], "source": r["source"], "date": r["date"],
                 "ticker": r["ticker"], "company": r["company"], "sentiment": r["sentiment"],
                 "horizon": r["horizon"], "price_target": r["price_target"], "reasoning": cap(r["reasoning"]),
                 "text": cap(r["quote"])} for r in rows]
    scope = f" in {args.source}" if args.source else " in the readable sources"
    scope += f" since {since}" if since else ""
    notes = [f"{len(opinions)} of {total} opinion(s) about {args.ticker}{scope}." if total
             else f"No opinions about {args.ticker}{scope}. Opinions are indexed by ticker: posts about companies "
                  f"without a ticker (in this data e.g. private companies) are not found by ticker, so no opinions "
                  f"with ticker {args.ticker} does not mean the company is never mentioned."]
    if hidden:
        notes.append(f"{hidden} opinion(s) about {args.ticker} from restricted sources hidden "
                     f"(any date, `since` not applied; no access for group {ctx.group}).")
    return {"ticker": args.ticker, "since": since, "source": args.source, "opinions": opinions, "total": total,
            "hidden": hidden, "note": " ".join(notes)}


# ---------------------------------------------------------------- get_post

class GetPostArgs(Model):
    post_id: PostId


class Mention(Model):
    ticker: str | None
    company: str | None
    sentiment: str | None


class GetPostOut(Model):
    label: str
    post_id: str
    source: str
    date: str
    text: str
    truncated: bool
    summary: str | None
    extraction_status: str
    mentions: list[Mention]


class NotFound(LookupError):
    pass


def get_post(args: GetPostArgs, ctx: Context) -> dict:
    with reader(ctx.db) as con:
        row = con.execute("SELECT p.post_id, p.source, p.date, p.text, p.summary, p.extraction_status, s.grp "
                          "FROM posts p JOIN sources s ON s.source = p.source WHERE p.post_id = ?",
                          (args.post_id,)).fetchone()
        if row is None:
            raise NotFound(f"404 not found: no post {args.post_id}")
        if not can_read(ctx.group, row["grp"]):
            raise forbid(row["source"], ctx.group)
        mentions = con.execute("SELECT ticker, company, sentiment FROM opinions WHERE post_id = ? ORDER BY idx",
                               (args.post_id,)).fetchall()
    return {"label": label(row["post_id"]), "post_id": row["post_id"], "source": row["source"], "date": row["date"],
            "text": cap(row["text"], TEXT_CAP), "truncated": len(row["text"]) > TEXT_CAP,
            "summary": cap(row["summary"]), "extraction_status": row["extraction_status"],
            "mentions": [dict(m) for m in mentions]}


TOOLS: dict[str, ServerTool] = {
    "list_sources": ServerTool(ListSourcesArgs, ListSourcesOut, list_sources),
    "get_opinions": ServerTool(GetOpinionsArgs, GetOpinionsOut, get_opinions),
    "get_post": ServerTool(GetPostArgs, GetPostOut, get_post),
}
