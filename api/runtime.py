"""AgentRuntime: what one API (or, later, worker) process shares across requests.

Built once in the lifespan, the same pieces agent.cli assembles for a CLI process:
- the config, the system prompt template and the tool descriptions (read once, not per request);
- one McpServer per process (D15), started off the event loop when Settings.start_mcp;
- one long-term memory store (SQLite file, rows keyed by user_id = key_id; Q5);
- optional warm-up of the search index + reranker (Settings.warm_index), in a thread; /readyz is 503 until done.
Per request: new_session(key_id) and registry(session) -> agent.tools.build_registry, as in agent.cli.arun.
"""
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from agent.llm import agent_config
from agent.loop import load_descriptions, load_system_prompt, tool_specs
from agent.mcp_tools import mcp_config
from agent.session import Session
from agent.tools import build_registry

log = logging.getLogger("api.runtime")
TODAY = "{today}"           # placeholder of the prompt files, filled per turn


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
                                 group=settings.mcp_client_group)
        self.memory = None
        if settings.memory:
            from agent.memory import MemoryStore
            self.memory = MemoryStore.from_config(self.acfg, settings.memory_db, today=self.today)
        self.limits = dict(self.acfg["limits"])
        self.mcp_timeout = self.acfg["tool_timeout_s"] + self.mcfg["call_timeout_margin_s"]
        self.ready = asyncio.Event()
        self.error: str | None = None       # why the runtime is not ready (a failed start), None while fine
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Start what the process needs before answering: in a background task, so /healthz answers during the
        warm-up and /readyz says 503 until it is done. Nothing to do (tests) -> ready at once."""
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
            await asyncio.to_thread(self.mcp.close)

    def status(self) -> tuple[bool, str]:
        if self.error:
            return False, f"start failed: {self.error}"
        if not self.ready.is_set():
            return False, "warming up"
        return True, "ok"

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
                              mcp=self.mcp, mcp_timeout=self.mcp_timeout)

    def specs(self, registry) -> list[dict]:
        return tool_specs(self.descriptions, registry)

    def turn_kwargs(self) -> dict:
        """arun_turn keyword arguments from config agent: (as agent.cli.arun passes them)."""
        a = self.acfg
        return dict(tool_timeout=a["tool_timeout_s"], final=a["final_call"], chars_per_token=a["chars_per_token"],
                    retry=a.get("retries"), history_max_tokens=a.get("history_max_tokens"),
                    history_summary_chars=a.get("history_summary_max_chars"))
