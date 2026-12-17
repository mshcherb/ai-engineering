"""AgentRuntime: what one API (or, later, worker) process shares across requests.

Built once in the lifespan, the same pieces agent.cli assembles for a CLI process:
- the config, the system prompt template and the tool descriptions (read once, not per request);
- one McpServer per process (D15), started off the event loop when Settings.start_mcp; supervised: after a failed
  restart it recovers in the background (agent.mcp_tools.McpServer), and status() is ready again without a request;
- one long-term memory store (SQLite file, rows keyed by user_id = key_id; Q5);
- optional warm-up of the search index + reranker (Settings.warm_index), in a thread; /readyz is 503 until done.
- the per-process parts of the response cache key (cache_digests, A9): prompt / tool descriptions / partial-answer
  prompt (version + sha256), run, model, sampling, limits, MCP group, autonomy, guardrails version and the corpus
  digest; computed off the event loop at start(), the corpus hash memoized per process.
Per request: new_session(key_id) and registry(session) -> agent.tools.build_registry, as in agent.cli.arun.
"""
import asyncio
import functools
import hashlib
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from agent.llm import agent_config
from agent.loop import load_descriptions, load_system_prompt, tool_specs
from agent.mcp_tools import mcp_config
from agent.session import Session
from agent.tools import build_registry

log = logging.getLogger("api.runtime")
TODAY = "{today}"           # placeholder of the prompt files, filled per turn
ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / "prompts"
# What the answers are made from (plan §2.2 `corpus`): the HW2 chunks, the HW3 synthetic documents and the HW1
# texts the MCP opinions DB is built from.
CORPUS_FILES = (ROOT / "data" / "corpus" / "chunks.jsonl", ROOT / "data" / "texts.jsonl")
SYNTHETIC_DIR = ROOT / "data" / "corpus" / "synthetic"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _stamp(path: Path) -> tuple:
    st = path.stat()
    return str(path), st.st_size, st.st_mtime_ns


@functools.lru_cache(maxsize=8)
def _corpus_digest(stamps: tuple) -> str:
    h = hashlib.sha256()
    for name, *_ in stamps:
        path = Path(name)
        h.update(f"{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}\0".encode())
        h.update(file_sha256(path).encode())
    return h.hexdigest()


def corpus_digest() -> str:
    """sha256 over the corpus files (name + content sha256), memoized per process by (path, size, mtime): ~20 MB
    are hashed once, not per app / request. A missing file is part of the digest as "missing". Blocking: call it
    in a thread."""
    files = [*CORPUS_FILES, *(sorted(p for p in SYNTHETIC_DIR.iterdir() if p.is_file())
                              if SYNTHETIC_DIR.is_dir() else [])]
    present = tuple(_stamp(p) for p in files if p.is_file())
    missing = sorted(str(p.relative_to(ROOT)) for p in files if not p.is_file())
    return hashlib.sha256((_corpus_digest(present) + "|missing:" + ",".join(missing)).encode()).hexdigest()


def descriptions_sha256(descriptions: dict) -> str:
    """= evals.agent.run.descriptions_sha256: sha256 of the merged tool descriptions as canonical JSON."""
    from api.cache import canonical_json, sha256_text
    return sha256_text(canonical_json(descriptions))


class AgentRuntime:
    def __init__(self, settings):
        self.settings = settings
        self.cfg = settings.cfg
        self.acfg = agent_config(self.cfg)
        self.mcfg = mcp_config(self.acfg)
        self.tz = ZoneInfo(settings.timezone)
        self.prompt_version = self.acfg["prompt_version"]
        self.tools_version = self.acfg["tools_version"]
        self.use_mcp = bool(settings.start_mcp and self.mcfg["enabled"])
        # load_system_prompt with the placeholder itself = the template; filled per turn by system_prompt()
        self.prompt_template = load_system_prompt(self.prompt_version, TODAY)
        self.descriptions = load_descriptions(self.tools_version, self.mcfg["tools_version"] if self.use_mcp else None)
        self.mcp = None
        if self.use_mcp:
            from agent.mcp_tools import McpServer
            self.mcp = McpServer(self.acfg, notice=log.warning, message="MCP server did not answer: restarted it",
                                 group=settings.mcp_client_group, supervised=True)
        self.memory = None
        if settings.memory:
            from agent.memory import MemoryStore
            self.memory = MemoryStore.from_config(self.acfg, settings.memory_db, today=self.today)
        self.limits = dict(self.acfg["limits"])
        self.mcp_timeout = self.acfg["tool_timeout_s"] + self.mcfg["call_timeout_margin_s"]
        self.cache_digests: dict | None = None     # the per-process parts of the cache key, set in start()
        self.ready = asyncio.Event()
        self.error: str | None = None       # why the runtime is not ready (a failed start), None while fine
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start what the process needs before answering: in a background task, so /healthz answers during the
        warm-up and /readyz says 503 until it is done. Nothing to do (tests) -> ready at once.
        The cache digests come first (in a thread: the corpus is ~20 MB), before anything can answer."""
        self.cache_digests = await asyncio.to_thread(self.compute_cache_digests)
        if not (self.mcp is not None or self.settings.warm_index):
            self.ready.set()
            return
        self._task = asyncio.create_task(self._warm(), name="runtime-warm-up")

    async def _warm(self) -> None:
        try:
            if self.mcp is not None:
                await asyncio.to_thread(self.mcp.get)           # spawn + initialize (~2 s), blocking client API
                log.info("MCP server started (group %s)", self.mcp.client.group)
            if self.settings.warm_index:
                from agent.search_tool import warm_up
                await asyncio.to_thread(warm_up)                # CPU-bound index + reranker load (~8 s)
                log.info("search index warmed up")
            self.ready.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:                  # noqa: BLE001 - any start failure: not ready, said in /readyz
            self.error = f"{type(e).__name__}: {' '.join(str(e).split())[:300]}"
            log.error("runtime start failed: %s", self.error)

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()                 # the thread of a running warm-up finishes on its own
            try:
                await self._task
            except (asyncio.CancelledError, Exception):     # noqa: BLE001
                pass
        if self.mcp is not None:
            await asyncio.to_thread(self.mcp.close)         # also ends its background recovery and a start in flight

    async def wait_ready(self) -> tuple[bool, str]:
        """Wait for the start (MCP server, index warm-up) to finish, ok or not -> status(). The worker awaits this
        before it takes a job."""
        task = self._task
        if task is not None and not task.done():
            await asyncio.shield(task)          # a cancelled waiter does not cancel the warm-up itself
        return self.status()

    def status(self) -> tuple[bool, str]:
        """(ready, a GENERIC reason): what /readyz and the 503 of every /v1 route say. The details of a failed start are
        only in the log (self.error), never in a response. "mcp: unavailable" is temporary: the McpServer restarts the
        server in the background until it is up."""
        if self.error:
            return False, "runtime: start failed"
        if not self.ready.is_set():
            return False, "runtime: warming up"
        if self.mcp is not None and self.mcp.client is None:     # being restarted, or a restart failed
            return False, "mcp: unavailable"
        return True, "ok"

    def compute_cache_digests(self) -> dict:
        """The parts of the response cache key that are fixed for the process (api.cache.PART_FIELDS minus q,
        today and schema). Blocking (file reads and hashes)."""
        cfg, a = self.cfg, self.acfg
        run = a["run"]
        rcfg = cfg["runs"][run]
        final_prompt = a["final_call"]["prompt"]
        mcp_tools = self.mcfg["tools_version"] if self.use_mcp else None
        return {
            "run": run, "model": rcfg["model"], "temperature": rcfg.get("temperature"), "top_p": rcfg.get("top_p"),
            "prompt": f"{self.prompt_version}:{file_sha256(PROMPTS / f'{self.prompt_version}.md')}",
            # the search_docs format the model reads is part of its input (HW4 C5); "full" keeps the old key
            "tools": f"{self.tools_version}+{mcp_tools or 'no-mcp'}"
                     + ("" if a.get("search_format", "full") == "full" else f"+{a['search_format']}")
                     + f":{descriptions_sha256(self.descriptions)}",
            "final_call": f"{final_prompt}:{file_sha256(PROMPTS / f'{final_prompt}.md')}",
            "limits": dict(self.limits),
            "mcp_group": self.settings.mcp_client_group or self.mcfg["group"],
            "autonomy": self.settings.autonomy,
            "corpus": corpus_digest(),
            "guardrails": str((cfg.get("guardrails") or {}).get("version", 0)),
        }

    # ------------------------------------------------------------ per request

    def today(self) -> str:
        """The agent's real date in the API's time zone (config api.timezone, Q13), read per call."""
        return datetime.now(self.tz).date().isoformat()

    def system_prompt(self, today: str) -> str:
        return self.prompt_template.replace(TODAY, today)

    def new_session(self, key_id: str) -> Session:
        """A fresh session of one API key (memory and today as api.sessions.SessionStore.load reconnects them)."""
        return Session(user_id=key_id, memory=self.memory, today=self.today)

    def registry(self, session: Session):
        """The tools of one session, bound to the process's one McpServer (D15)."""
        return build_registry(session, faults=self.acfg.get("faults"), watchlist_db=self.settings.watchlist_db,
                              mcp=self.mcp, mcp_timeout=self.mcp_timeout,
                              search_format=self.acfg.get("search_format", "full"))

    def specs(self, registry) -> list[dict]:
        return tool_specs(self.descriptions, registry)

    def turn_kwargs(self) -> dict:
        """arun_turn keyword arguments from config agent: (as agent.cli.arun passes them)."""
        a = self.acfg
        return dict(tool_timeout=a["tool_timeout_s"], final=a["final_call"], chars_per_token=a["chars_per_token"],
                    retry=a.get("retries"), history_max_tokens=a.get("history_max_tokens"),
                    history_summary_chars=a.get("history_summary_max_chars"))
