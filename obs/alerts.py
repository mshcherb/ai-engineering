"""One actionable alert (HW4 B7, plan §2.6, Q9): `llm_provider_degraded`.

Rule: in the last WINDOW_MIN minutes, on the PRIMARY run (config agent.run), the failed model call attempts
(status 5xx, 429, timeout, conn, 401, 402, 403; obs.metrics.FAILED_STATUSES) are >= 20 % of all attempts, with
>= MIN_CALLS attempts. Other errors (a 400: our own request) count as attempts, never as failed. Read from the
alert window of obs.metrics (ae:m:w:llm:{run}:{epoch_min}, the last 5 minute keys).
Evaluated after each request / job (obs.metrics.finish, plan §1.2). At most once per DEDUP_S (15 min):
ae:alert:{rule}:fired SET NX EX.
For whom: the service owner / on-call. Channel: one JSON line {"level": "ALERT", "rule", "run", window numbers,
"runbook"} appended to ALERTS_PATH (env; default logs/alerts.jsonl, gitignored) and a `level=ALERT ...` line on
stderr, both PII-masked (guardrails.pii; the alert holds no user text anyway); when ALERT_WEBHOOK_URL is set, the
same JSON is POSTed there (httpx.AsyncClient, WEBHOOK_TIMEOUT_S). The webhook URL is a secret: it is never logged
(a failure logs the error class only), and a failing webhook never breaks the request that evaluated the rule.
What to do: RUNBOOK (README, section "Runbook: llm_provider_degraded").
"""
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import httpx

from guardrails.pii import mask_obj, mask_text
from obs import metrics

log = logging.getLogger("obs.alerts")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "logs" / "alerts.jsonl"
RULE = "llm_provider_degraded"
WINDOW_MIN = 5
MIN_CALLS = 10
THRESHOLD_PCT = 20
DEDUP_S = 900
WEBHOOK_TIMEOUT_S = 5.0
FIRED_KEY = "ae:alert:{}:fired"
RUNBOOK = ("README.md, 'Runbook: llm_provider_degraded': 1) /metrics ae_llm_responses_total by status + OpenRouter "
           "status page; 2) by status: 429: check credits and key limits, reduce traffic; 401: the key is invalid or "
           "revoked, put a new one into .env; 402: credits are exhausted, top up; 403: no access, or the provider's "
           "moderation refused the text of one client: check the key limits and model access, if other requests pass "
           "find the refused one in logs/trace.jsonl; 5xx/timeout/conn: check that ae_llm_fallback_total grows and "
           "answers stay 200 (no fallback for 401/402/403: the key is the same); 3) apply: a new key in .env: docker "
           "compose up -d --force-recreate api worker (restart does not re-read .env); if clients get 503 on 5xx, "
           "switch agent.run / agent.fallback_run in config.yaml and docker compose restart api worker; 4) after "
           "recovery: no new alerts")
_lock = threading.Lock()


def alerts_path() -> Path:
    return Path(os.environ.get("ALERTS_PATH") or DEFAULT_PATH)


async def window(redis, run: str) -> tuple[int, int]:
    """(calls, failed) of `run` in the last WINDOW_MIN minutes (this minute included)."""
    minute = int(metrics.now()) // 60
    name = f"llm:{metrics.label_value(run)}"
    async with redis.pipeline(transaction=False) as pipe:
        for m in range(minute - WINDOW_MIN + 1, minute + 1):
            pipe.hmget(metrics.W_KEY.format(name, m), "calls", "failed")
        rows = await pipe.execute()
    calls = sum(int(c or 0) for c, _ in rows)
    failed = sum(int(f or 0) for _, f in rows)
    return calls, failed


def stderr_line(alert: dict) -> str:
    return (f"level=ALERT rule={alert['rule']} run={alert['run']} window={alert['window_s'] // 60}m "
            f"calls={alert['calls']} failed={alert['failed']} ratio={alert['ratio']:.2f} "
            f"threshold={alert['threshold']:.2f} min_calls={alert['min_calls']} trace_id={alert.get('trace_id')} "
            f"runbook=\"{alert['runbook']}\"")


def emit(alert: dict) -> None:
    """The ALERT line into the alerts file and onto stderr (masked); a write error is logged, not raised."""
    alert = mask_obj(alert)
    line = json.dumps(alert, ensure_ascii=False)
    try:
        path = alerts_path()
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError as e:
        log.error("alert line not written to the alerts file: %s", type(e).__name__)
    sys.stderr.write(mask_text(stderr_line(alert)) + "\n")
    sys.stderr.flush()


async def post_webhook(url, alert: dict) -> bool:
    """POST the alert to the webhook; False (logged without the URL) on any failure."""
    secret = url.get_secret_value() if hasattr(url, "get_secret_value") else str(url)
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_S) as client:
            r = await client.post(secret, json=mask_obj(alert))
            r.raise_for_status()
        return True
    except Exception as e:                          # noqa: BLE001 - the alert stays in the file and on stderr
        log.warning("alert webhook POST failed: %s (the alert is in the alerts file)", type(e).__name__)
        return False


async def evaluate(redis, run: str, webhook_url=None, trace_id: str | None = None) -> dict | None:
    """Check the rule for the primary `run`; fire (file, stderr, webhook) when it holds and did not fire in the
    last DEDUP_S. -> the alert fired now, else None."""
    calls, failed = await window(redis, run)
    if calls < MIN_CALLS or failed * 100 < THRESHOLD_PCT * calls:
        return None
    if not await redis.set(FIRED_KEY.format(RULE), str(int(time.time())), nx=True, ex=DEDUP_S):
        return None                                 # fired within the last 15 minutes
    alert = {"ts": round(time.time(), 3), "level": "ALERT", "rule": RULE, "run": run,
             "window_s": WINDOW_MIN * 60, "calls": calls, "failed": failed, "ratio": round(failed / calls, 4),
             "threshold": THRESHOLD_PCT / 100, "min_calls": MIN_CALLS, "dedup_s": DEDUP_S,
             "trace_id": trace_id, "runbook": RUNBOOK}
    emit(alert)
    if webhook_url:
        alert["webhook"] = await post_webhook(webhook_url, alert)
    return alert
