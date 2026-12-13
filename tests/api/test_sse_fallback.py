"""HW4 3c (carried from 3b review N8; plan §2.7 item 4 + pause 2 variant A): the SSE fallback after the primary's
first streamed piece.

With variant A the server buffers the final text, checks it whole and only then sends `token` events, so a piece
the PRIMARY model streamed to the server never reached the client. A primary stream that breaks with a TRANSIENT
error after its first piece therefore switches to the backup run (the primary's partial text is discarded), like a
failure before the first piece; the client contract is unchanged:
    meta -> step... -> token... (only the backup's checked text; joined == done.answer) -> done (fallback=backup)
    both runs fail                    -> event: error {model_unavailable, retry_after}, no done
    non-transient error after a piece -> no switch (the backup would refuse the same request) -> event: error
ae_llm_fallback_total{from,to} counts the switch as for /v1/ask. Real wiring (api.deps.get_llm's FallbackLLM over a
MockTransport upstream, tests/api/test_fallback.py); no network.
"""
import re

import pytest

from apifix import *  # noqa: F401,F403  (fixtures and helpers)
from test_fallback import MSG, base_cfg, fallback_app, make_settings, parse_sse, stream, upstream  # noqa: F401

pytestmark = pytest.mark.anyio


def fallback_count(metrics_text: str) -> float:
    m = re.search(r'^ae_llm_fallback_total\{[^}]*\} (\S+)$', metrics_text, re.M)
    return float(m.group(1)) if m else 0.0


async def test_stream_break_after_first_piece_switches_to_backup(upstream, base_cfg, tmp_path, redis_fake):
    upstream.mode["primary"] = "stream_break"
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        r = await stream(client, no_cache=True)
        metrics = (await client.get("/metrics")).text
    assert r.status_code == 200, r.text
    events = parse_sse(r.text)
    names = [n for n, _ in events]
    assert names[0] == "meta" and names[-1] == "done", names
    assert "error" not in names
    first_token = names.index("token")
    assert all(n == "step" for n in names[1:first_token])            # meta -> step... -> token... -> done
    assert all(n == "token" for n in names[first_token:-1])
    done = events[-1][1]
    assert done["fallback"] == "backup" and done["degraded"] is False
    assert done["answer"] == "Відповідь моделі backup."
    text = "".join(d["text"] for n, d in events if n == "token")
    assert text == done["answer"]
    assert "primary" not in r.text                                    # the primary's partial text never went out
    assert upstream.seen == {"primary": 1, "backup": 1}
    assert fallback_count(metrics) == 1


async def test_stream_both_break_after_first_piece_error_event(upstream, base_cfg, tmp_path, redis_fake):
    upstream.mode["primary"] = upstream.mode["backup"] = "stream_break"
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        r = await stream(client, no_cache=True)
    assert r.status_code == 200, r.text
    events = parse_sse(r.text)
    assert events[0][0] == "meta" and events[-1][0] == "error", events
    assert events[-1][1] == {"error": "model_unavailable", "message": MSG, "retry_after": 30}
    assert not any(n in ("done", "token") for n, _ in events)
    assert upstream.seen == {"primary": 1, "backup": 1}


async def test_stream_non_transient_error_after_first_piece_no_switch(upstream, base_cfg, tmp_path, redis_fake):
    upstream.mode["primary"] = "stream_apierror"
    s = make_settings(base_cfg, tmp_path)
    async with running(fallback_app(s, redis_fake)) as client:
        r = await stream(client, no_cache=True)
        metrics = (await client.get("/metrics")).text
    assert r.status_code == 200, r.text
    events = parse_sse(r.text)
    assert events[-1][0] == "error", events
    assert events[-1][1]["error"] == "model_unavailable"
    assert not any(n in ("done", "token") for n, _ in events)
    assert upstream.seen == {"primary": 1, "backup": 0}
    assert fallback_count(metrics) == 0
