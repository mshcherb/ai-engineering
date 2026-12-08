"""make alert-demo (HW4 B7, plan §2.6): the `llm_provider_degraded` alert fires, at $0.

Runs inside the api container, IN-PROCESS: api.app.create_app with its own Settings (no .env change, the running
api / worker are not touched or restarted):
  - LLM_FAULTS=503 on both runs (primary and backup): every model call attempt fails BEFORE anything is sent;
  - the model client class is replaced by a guard that refuses any real request (no paid call is possible; the
    demo checks that it was never asked);
  - a demo API key made up here (random, never printed) is the only key of this app (`demo`); the rate limit is
    api.rate_limit.per_minute (>= 30 > the requests sent, so no 429);
  - its own Redis database (REDIS_URL with db ALERT_DEMO_REDIS_DB, default 15), FLUSHED at the start: the real
    metrics, sessions, budgets and alert de-duplication in db 0 are not touched; the demo db only ever holds demo data;
  - its own files: logs/alert-demo/alerts.jsonl (ALERTS_PATH) and logs/alert-demo/trace.jsonl (TRACE_PATH); no webhook
    (ALERT_WEBHOOK_URL is ignored here: a demo never pages anyone);
  - throwaway watchlist / memory SQLite files in a temp dir; no MCP server, no index warm-up (not needed: the model
    fails before any tool).
Then REQUESTS concurrent POST /v1/ask with no_cache=true (each: 2 primary attempts, then the backup with its
retries) -> 503 model_unavailable; after each request the alert rule is evaluated, it fires once the primary run
has >= 10 failed calls in 5 minutes. Prints the status codes, the relevant /metrics lines and the ALERT line(s).
Exit 0 only when every answer was 503, an ALERT line was written and no model request was attempted.
"""
import asyncio
import hashlib
import json
import logging
import os
import secrets
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

REQUESTS = 12
DEMO_DIR = ROOT / "logs" / "alert-demo"
QUESTION = "What did NVIDIA report as revenue in its latest annual filing?"
METRIC_PREFIXES = ("ae_llm_responses_total", "ae_llm_fallback_total", "ae_answers_total", "ae_http_errors_total",
                   "ae_requests_total")


class NoPaidCalls:
    """Stands in for openai.AsyncOpenAI in this process: any real request is refused and counted."""
    attempts = 0

    def __init__(self, *args, **kwargs):
        self.chat = type("Chat", (), {"completions": self})()

    def with_options(self, **kwargs):
        return self

    async def create(self, **kwargs):
        type(self).attempts += 1
        raise RuntimeError("alert-demo: a real model request was attempted")

    async def close(self):
        return None


def demo_redis_url(url: str, db: int) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db}", parts.query, parts.fragment))


async def main() -> int:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    alerts_file, trace_file = DEMO_DIR / "alerts.jsonl", DEMO_DIR / "trace.jsonl"
    for f in (alerts_file, trace_file):                     # the demo's own files: this run only
        f.unlink(missing_ok=True)
    os.environ.update(ALERTS_PATH=str(alerts_file), TRACE_PATH=str(trace_file), TRACE_STDOUT="0")
    os.environ.setdefault("OPENROUTER_API_KEY", "alert-demo-no-real-key")     # the guard client never sends it
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s: %(message)s")

    import httpx
    import redis.asyncio as aioredis

    import agent.llm
    from api.app import create_app
    from api.settings import DEFAULT_REDIS_URL, Settings

    agent.llm.AsyncOpenAI = NoPaidCalls                     # in this process only
    db = int(os.environ.get("ALERT_DEMO_REDIS_DB", "15"))
    redis_url = demo_redis_url(os.environ.get("REDIS_URL") or DEFAULT_REDIS_URL, db)
    if urlsplit(redis_url).path == urlsplit(os.environ.get("REDIS_URL") or DEFAULT_REDIS_URL).path:
        print(f"alert-demo: refusing to run on the service's own Redis db ({urlsplit(redis_url).path})",
              file=sys.stderr)        # the path only: the URL may hold REDIS_PASSWORD
        return 2
    key = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix="alert-demo-") as tmp:
        settings = Settings.load(start_mcp=False, warm_index=False, memory=False, redis_url=redis_url,
                                 watchlist_db=str(Path(tmp) / "watchlist.sqlite"),
                                 memory_db=str(Path(tmp) / "memory.sqlite"), llm_faults="503",
                                 api_keys={hashlib.sha256(key.encode()).hexdigest(): "demo"},
                                 alert_webhook_url=None)
        per_minute = settings.rate_limit.per_minute
        if per_minute <= REQUESTS:
            print(f"alert-demo: api.rate_limit.per_minute={per_minute} <= {REQUESTS} requests", file=sys.stderr)
            return 2
        rds = aioredis.from_url(redis_url, decode_responses=True)
        await rds.flushdb()                                 # the demo's own db only
        await rds.aclose()
        primary, backup = settings.cfg["agent"]["run"], settings.cfg["agent"]["fallback_run"]
        print(f"alert-demo: LLM_FAULTS=503 (both runs: {primary}, {backup}), {REQUESTS} concurrent POST /v1/ask "
              f"no_cache=true, key 'demo' (rate limit {per_minute}/min), Redis db {db} (flushed), "
              f"alerts -> {alerts_file.relative_to(ROOT)}")
        app = create_app(settings)
        t0 = time.perf_counter()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://alert-demo", timeout=120) as c:
                async def ask(i: int):
                    r = await c.post("/v1/ask", json={"question": QUESTION, "no_cache": True},
                                     headers={"X-API-Key": key})
                    return r.status_code, r.json().get("error"), r.headers.get("Retry-After")
                results = await asyncio.gather(*(ask(i) for i in range(REQUESTS)))
                metrics_text = (await c.get("/metrics")).text
    took = time.perf_counter() - t0
    codes = Counter(f"{code} {err}" for code, err, _ in results)
    print(f"\nresponses ({took:.1f} s): {dict(codes)}; Retry-After: {sorted({ra for *_, ra in results})}")
    print("\n/metrics (demo db):")
    for line in metrics_text.splitlines():
        if line.startswith(METRIC_PREFIXES):
            print("  " + line)
    lines = alerts_file.read_text(encoding="utf-8").splitlines() if alerts_file.exists() else []
    fired = [json.loads(x) for x in lines if x.strip()]
    print(f"\nALERT lines in {alerts_file.relative_to(ROOT)} (this run): {len(fired)}")
    for a in fired:
        print("  " + json.dumps(a, ensure_ascii=False))
    print(f"real model requests attempted: {NoPaidCalls.attempts} (cost $0)")
    ok = all(code == 503 for code, *_ in results) and fired and NoPaidCalls.attempts == 0
    print("alert-demo: OK" if ok else "alert-demo: FAILED", file=sys.stderr if not ok else sys.stdout)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
