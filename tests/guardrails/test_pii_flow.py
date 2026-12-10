"""HW4 B1 (plan §2.8, §2.4): PII is masked everywhere it could be written or sent.

One question with all four PII types, first via JSON /v1/ask, then via a job (POST /v1/jobs + the arq worker). A
tool result and the model's answer carry PII too. Only the masks <PII:...> may appear in:
  - what the model got (FakeLLM.calls[*].messages);
  - the trace of the turn (AgentService.run's dict) and the span FILE obs.trace writes (TRACE_PATH under tmp_path);
  - log records (caplog) and stdout / stderr (capsys);
  - every Redis value (SCAN over all keys, any type), the arq job args in arq:job:{id} included;
  - the session and the responses (JSON body, job status).
B4: a pending action created from a request with PII (and with PII in the model's tool arguments) stores only
masks in ae:pending:{id}; the confirm response, the action.confirm trace record and the watchlist row hold masks
only (test_pending_action_masked; the action.confirm span is read from the trace file, B5).
B7: an alert forced during the PII request (the primary run's alert window seeded with failed calls before it):
the ALERTS_PATH file (logs/alerts.jsonl; under tmp_path here) holds its line, masks only.
Plus: the taint check is unaffected by masking (the masked user message still names its tickers).
"""
import asyncio
import json
import logging
import re
import sys
from pathlib import Path

import fakeredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))      # apifix lives in tests/api

from apifix import *  # noqa: E402,F401,F403  (fixtures and helpers)
from conftest import FakeLLM, call, text_reply, tool_reply  # noqa: E402
from api.jobs import ARQ_SERIALIZERS, arq_job  # noqa: E402,F401  (JSON job records, 3b)

pytestmark = pytest.mark.anyio

EMAIL, PHONE, CARD, IPN = "ivan.petrenko@example.com", "+38 (067) 123-45-67", "4111 1111 1111 1111", "3012345670"
QUESTION = f"Що пишуть про NVDA? Мій email {EMAIL}, телефон {PHONE}, картка {CARD}, ІПН {IPN}."
TOOL_PHONE, ANSWER_EMAIL = "+380501112233", "support@broker.example.org"
TOOL_TEXT = f"Автор допису залишив номер {TOOL_PHONE} для зв'язку."
ANSWER_PII = f"Про NVDA пишуть позитивно. Пишіть на {ANSWER_EMAIL}."
# the raw values (and the distinctive parts of them) that must never show up
RAW = [EMAIL, PHONE, "123-45-67", CARD, "4111", IPN, TOOL_PHONE, "1112233", ANSWER_EMAIL]
MASKS = ["<PII:EMAIL>", "<PII:PHONE>", "<PII:CARD>", "<PII:IPN>"]


# random hex ids (trace / span / session / job ids, with a letter in them) and epoch timestamps (s with a fraction,
# ms) can contain the short fragments "4111" / "1112233" by chance: removed before the search (a compact
# all-digit card number is neither, so it is still found)
NOISE = re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{16,}\b|\b1\d{9}(?:\.\d+)?\b|\b1\d{12}\b")


def leaks(blob: str) -> list[str]:
    blob = NOISE.sub(" ", blob)
    return [r for r in RAW if r in blob]


@pytest.fixture(autouse=True)
def no_redis_info(monkeypatch):
    """fakeredis has no INFO; arq's Worker.main only logs it at start-up."""
    import arq.worker

    async def quiet(*args, **kwargs):
        return None
    monkeypatch.setattr(arq.worker, "log_redis_info", quiet)


@pytest.fixture
def leak_tool(monkeypatch):
    """The session's tools = one read tool whose result holds a phone number (as a forum post may)."""
    import api.runtime
    from agent.tools import Args, Out, make_tool

    class NoArgs(Args):
        pass

    class Post(Out):
        label: str
        text: str

    tool = make_tool(NoArgs, Post, lambda a: {"label": "P1", "text": TOOL_TEXT})
    monkeypatch.setattr(api.runtime.AgentRuntime, "registry", lambda self, session: {"get_post": tool})
    monkeypatch.setattr(api.runtime.AgentRuntime, "specs", lambda self, registry: [])


@pytest.fixture
def trace_file(tmp_path, monkeypatch):
    """obs.trace writes its spans here (B5)."""
    path = tmp_path / "trace.jsonl"
    monkeypatch.setenv("TRACE_PATH", str(path))
    return path


@pytest.fixture
def traces(monkeypatch) -> list:
    """Every trace AgentService.run returns (what B5 emits)."""
    import api.service
    seen, real = [], api.service.AgentService.run

    async def spy(self, *args, **kwargs):
        trace = await real(self, *args, **kwargs)
        seen.append(trace)
        return trace
    monkeypatch.setattr(api.service.AgentService, "run", spy)
    return seen


def turn_script():
    return [tool_reply(call("get_post", "{}")), text_reply(ANSWER_PII)]


async def redis_dump(server) -> str:
    """Every key and value on the server (bytes client: arq stores pickles), decoded leniently into one blob."""
    r = fakeredis.aioredis.FakeRedis(server=server)
    parts = []
    async for key in r.scan_iter(match="*"):
        kind = (await r.type(key)).decode()
        if kind == "string":
            vals = [await r.get(key)]
        elif kind == "hash":
            vals = [b for kv in (await r.hgetall(key)).items() for b in kv]
        elif kind == "zset":
            vals = await r.zrange(key, 0, -1)
        elif kind == "list":
            vals = await r.lrange(key, 0, -1)
        elif kind == "set":
            vals = list(await r.smembers(key))
        else:
            vals = [kind.encode()]
        parts.append(key.decode("utf-8", "replace"))
        parts += [v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v) for v in vals]
    await r.aclose()
    return "\n".join(parts)


async def run_worker(pool, ctx: dict):
    from arq.worker import Worker
    from api.worker import WorkerSettings as W
    worker = Worker(functions=W.functions, redis_pool=pool, **ARQ_SERIALIZERS,
                    burst=True, handle_signals=False, poll_delay=0.01,
                    max_jobs=W.max_jobs, job_timeout=W.job_timeout, max_tries=W.max_tries,
                    keep_result=W.keep_result, ctx=ctx)
    try:
        await asyncio.wait_for(worker.main(), 20)
    finally:
        await worker.close()


async def test_pii_masked_everywhere(settings, leak_tool, traces, trace_file, caplog, capsys, tmp_path,
                                     monkeypatch):
    import api.worker
    from arq.connections import ArqRedis
    from api.deps import get_arq
    from obs import metrics
    caplog.set_level(logging.DEBUG)
    alerts_file = tmp_path / "alerts.jsonl"
    monkeypatch.setenv("ALERTS_PATH", str(alerts_file))
    server = fakeredis.FakeServer()
    rds = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    rec = metrics.Recorder()                    # force the alert: the primary run's window already failing
    with metrics.bind(rec):
        for _ in range(10):
            metrics.llm_call(settings.cfg["agent"]["run"], "5xx")
    await rec.flush(rds)
    pool = ArqRedis(connection_pool=fakeredis.aioredis.FakeRedis(server=server).connection_pool,
                    **ARQ_SERIALIZERS)
    llm = FakeLLM(turn_script() * 2)
    app = make_app(settings, redis=rds, llm=llm)
    app.dependency_overrides[get_arq] = lambda: pool
    h = {"X-API-Key": API_KEY}
    blobs: dict[str, str] = {}
    async with running(app) as client:
        r = await client.post("/v1/ask", json={"question": QUESTION}, headers=h)          # 1. JSON
        assert r.status_code == 200, r.text
        assert r.headers["X-Cache"] == "bypass"                 # a question with PII is never cached
        blobs["ask response"] = r.text
        session_id = r.json()["session_id"]
        blobs["session"] = await rds.get(f"ae:sess:{session_id}") or ""
        assert all(m in blobs["session"] for m in MASKS), blobs["session"]

        r = await client.post("/v1/jobs", json={"question": QUESTION}, headers=h)         # 2. job
        assert r.status_code == 202, r.text
        job_id = r.json()["job_id"]
        assert await rds.exists(f"arq:job:{job_id}")
        blobs["redis after enqueue (arq:job args)"] = await redis_dump(server)
        assert "<PII:CARD>" in blobs["redis after enqueue (arq:job args)"]   # the masked job args are there

        ctx = {"settings": settings}
        await api.worker.startup(ctx)
        ctx["llm"], ctx["app_redis"] = llm, rds
        try:
            await run_worker(pool, ctx)
        finally:
            await api.worker.shutdown(ctx)
        r = await client.get(f"/v1/jobs/{job_id}", headers=h)
        assert r.status_code == 200 and r.json()["status"] == "done", r.text
        blobs["job status"] = r.text
        blobs["redis after the job"] = await redis_dump(server)

    assert len(llm.calls) == 4 and len(traces) == 2
    for i, c in enumerate(llm.calls):
        msgs = json.dumps(c["messages"], ensure_ascii=False)
        blobs[f"model call {i}"] = msgs
        user = [m for m in c["messages"] if m["role"] == "user"][-1]["content"]
        assert all(m in user for m in MASKS), user
    tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert tool_msgs and "<PII:PHONE>" in tool_msgs[0]["content"], tool_msgs      # tool result masked (Q7)
    for i, t in enumerate(traces):
        blobs[f"trace {i}"] = json.dumps(t, ensure_ascii=False, default=str)
        assert "<PII:EMAIL>" in t["answer"]                     # the answer is masked (output)
        assert set(t["pii_types"]) >= {"EMAIL", "PHONE"}
    blobs["trace file"] = trace_file.read_text(encoding="utf-8")
    blobs["alerts file"] = alerts_file.read_text(encoding="utf-8")
    assert [json.loads(x)["level"] for x in blobs["alerts file"].splitlines()] == ["ALERT"]   # fired once
    spans = [json.loads(line) for line in blobs["trace file"].splitlines()]
    assert {s["stage"] for s in spans} >= {"api", "guardrail.input", "model", "tool", "request", "job.queue_wait"}
    summaries = [s["attrs"] for s in spans if s["stage"] == "request" and s["attrs"].get("stop") == "answer"]
    assert len(summaries) == 2 and all({"EMAIL", "PHONE", "CARD", "IPN"} <= set(a["pii_types"]) for a in summaries)
    blobs["caplog"] = caplog.text + "\n".join(rec.getMessage() for rec in caplog.records)
    out = capsys.readouterr()
    blobs["stdout"], blobs["stderr"] = out.out, out.err
    found = {where: leaks(blob) for where, blob in blobs.items() if leaks(blob)}
    assert found == {}, found


async def test_log_records_masked(settings, caplog, capsys):
    """PiiFilter (obs.logging) is installed by the app: a record of any logger holds masks only, in caplog and in
    a handler writing to stderr, also in its args and in the exception text."""
    from api.app import create_app
    create_app(settings)                                        # installs the PII log filter
    handler = logging.StreamHandler(sys.stderr)
    root = logging.getLogger()
    root.addHandler(handler)
    caplog.set_level(logging.INFO)
    try:
        log = logging.getLogger("some.library")
        log.info("question %s from %r", QUESTION, {"email": EMAIL})
        log.warning(f"raw f-string {PHONE} {IPN}")
        try:
            raise ValueError(f"bad card {CARD}")
        except ValueError:
            log.exception("failed")
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET",
                                                 f"/x?mail={EMAIL}", "1.1", 200)
    finally:
        root.removeHandler(handler)
    out = capsys.readouterr()
    blob = caplog.text + "\n".join(r.getMessage() for r in caplog.records) + out.err + out.out
    assert leaks(blob) == [], leaks(blob)
    assert "<PII:EMAIL>" in out.err and "<PII:CARD>" in out.err


async def test_tool_results_redacted_in_the_loop(limits):
    """agent.loop: hooks["redact"] runs on every tool result before it reaches messages and the trace; a redact
    hook that raises withholds the result (fails closed)."""
    from agent.loop import REDACT_FAILED, arun_agent
    from agent.tools import Args, Out, make_tool
    from guardrails import pii

    class NoArgs(Args):
        pass

    class Post(Out):
        label: str
        text: str

    registry = {"get_post": make_tool(NoArgs, Post, lambda a: {"label": "P1", "text": f"mail {EMAIL}"})}
    llm = FakeLLM([tool_reply(call("get_post")), text_reply("ok")])
    trace = await arun_agent(llm, "q", registry, [], "system", limits, hooks={"redact": lambda t: pii.mask(t)[0]})
    assert EMAIL not in json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
    assert "<PII:EMAIL>" in trace["tool_calls"][0]["result"]
    assert EMAIL not in json.dumps(trace["messages"], ensure_ascii=False)

    def broken(text):
        raise RuntimeError("boom")
    llm = FakeLLM([tool_reply(call("get_post")), text_reply("ok")])
    trace = await arun_agent(llm, "q", registry, [], "system", limits, hooks={"redact": broken})
    assert trace["tool_calls"][0]["result"] == REDACT_FAILED
    assert EMAIL not in json.dumps(llm.calls[1]["messages"], ensure_ascii=False)


async def test_taint_unaffected_by_masking(settings, redis_fake, tmp_path):
    """Plan §2.4: the taint check runs on masked text. The user's (masked) message still names NVDA -> the guard
    lets it through to the confirmation; TSLA, named by nobody, stays blocked_taint. Same decisions as unmasked."""
    from agent.guard import Guard
    from agent.session import Session
    from agent.tools import build_registry
    from api.sessions import SessionStore
    from guardrails import pii
    text = f"Додай NVDA у watchlist. Мій телефон {PHONE}, ІПН {IPN}"

    def decisions(user_text: str) -> dict:
        session = Session(user_id="u1")
        registry = build_registry(session, watchlist_db=tmp_path / "w.sqlite")
        session.start_turn(user_text)
        session.label("NVDA_10K#0")                              # S1: a source the model saw
        guard = Guard(session, registry, "confirm", confirm=lambda name, args: False)
        return {t: guard("add_to_watchlist", {"ticker": t, "reason": "r", "source_ids": ["S1"]}).outcome
                for t in ("NVDA", "TSLA")}

    masked = pii.mask(text)[0]
    assert PHONE not in masked and IPN not in masked
    assert decisions(masked) == decisions(text) == {"NVDA": "declined", "TSLA": "blocked_taint"}

    # through the API: the stored session holds the masked message, and the taint check on it still works
    llm = FakeLLM([text_reply("Підтвердіть додавання NVDA.")])
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask", json={"question": text}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        sid = r.json()["session_id"]
    from api.settings import key_digest
    store = SessionStore(redis_fake, 3600)
    session = await store.load(sid, key_digest(API_KEY)[:16])
    assert session.user_messages == [masked]
    guard = Guard(session, build_registry(session, watchlist_db=tmp_path / "w2.sqlite"), "confirm",
                  confirm=lambda name, args: False)
    assert guard.mentioned("NVDA") and not guard.mentioned("TSLA")


async def test_pending_action_masked(settings, redis_fake, monkeypatch, trace_file, caplog, capsys):
    """B4 (plan §2.4, §2.8): the pending action's args are masked before they are stored (the model put an e-mail
    into `reason`); the confirm response, the action.confirm span (trace file, B5) and the written row hold masks."""
    import api.runtime
    from agent.tools import Args, Out, make_tool
    from agent.watchlist import rows

    class NoArgs(Args):
        pass

    class Doc(Out):
        label: str
        text: str

    real = api.runtime.AgentRuntime.registry

    def registry(self, session):
        reg = real(self, session)
        reg.pop("search_docs", None)
        reg["read_doc"] = make_tool(NoArgs, Doc, lambda a: {"label": session.label("D#0"), "text": TOOL_TEXT},
                                    safe=True, side_effect=False)
        return reg
    monkeypatch.setattr(api.runtime.AgentRuntime, "registry", registry)
    monkeypatch.setattr(api.runtime.AgentRuntime, "specs", lambda self, registry: [])
    caplog.set_level(logging.DEBUG)
    reason = f"user asked; contact {EMAIL} or {PHONE}"
    add = call("add_to_watchlist", json.dumps({"ticker": "NVDA", "reason": reason, "source_ids": ["S1"]}), "c2")
    llm = FakeLLM([tool_reply(call("read_doc", "{}", "c1")), tool_reply(add), text_reply("Чекаю підтвердження.")])
    question = f"Додай NVDA у watchlist. Мій email {EMAIL}, телефон {PHONE}."
    blobs: dict[str, str] = {}
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask", json={"question": question}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        blobs["ask response"] = r.text
        pa = r.json()["pending_action"]
        assert pa is not None and "<PII:EMAIL>" in pa["args"]["reason"], r.text
        stored = await redis_fake.get(f"ae:pending:{pa['action_id']}")
        assert stored and "<PII:EMAIL>" in stored and "<PII:PHONE>" in stored
        blobs["ae:pending"] = stored
        r = await c.post(f"/v1/actions/{pa['action_id']}/confirm", json={"approve": True},
                         headers={"X-API-Key": API_KEY})
        assert r.status_code == 200 and r.json()["status"] == "done", r.text
        blobs["confirm response"] = r.text
        assert "<PII:EMAIL>" in r.json()["result"]["reason"]
        blobs["session"] = await redis_fake.get(f"ae:sess:{r.json()['session_id']}") or ""
    blobs["rows"] = json.dumps(rows(settings.watchlist_db), ensure_ascii=False)
    blobs["trace file"] = trace_file.read_text(encoding="utf-8")
    confirms = [json.loads(line) for line in blobs["trace file"].splitlines()
                if json.loads(line)["stage"] == "action.confirm"]
    assert len(confirms) == 1, "no action.confirm span"
    c = confirms[0]
    assert c["trace_id"] == r.headers["X-Trace-Id"] and c["status"] == "ok"
    assert c["attrs"]["outcome"] == "done" and "<PII:EMAIL>" in c["attrs"]["args"]["reason"], c
    blobs["caplog"] = caplog.text + "\n".join(rec.getMessage() for rec in caplog.records)
    out = capsys.readouterr()
    blobs["stdout"], blobs["stderr"] = out.out, out.err
    found = {where: leaks(blob) for where, blob in blobs.items() if leaks(blob)}
    assert found == {}, found


# 4b (stage 4 review S-M1): the forms that used to pass unmasked, through the whole /v1/ask path
BYPASS_4B = {"ІПН3012345670": "IPN", "30123 45670": "IPN", "тел+380671234567": "PHONE", "067 12 34 567": "PHONE",
             "+38 067 12 34 567": "PHONE", "4111  1111  1111  1111": "CARD"}


async def test_bypass_forms_4b_masked_end_to_end(settings, redis_fake, traces, caplog):
    caplog.set_level(logging.DEBUG)
    question = "Що пишуть про NVDA? " + "; ".join(BYPASS_4B)
    llm = FakeLLM([text_reply("Про NVDA пишуть позитивно.")])
    async with running(make_app(settings, redis=redis_fake, llm=llm)) as c:
        r = await c.post("/v1/ask", json={"question": question}, headers={"X-API-Key": API_KEY})
        assert r.status_code == 200, r.text
        assert r.headers["X-Cache"] == "bypass"
        sid = r.json()["session_id"]
        stored = await redis_fake.get(f"ae:sess:{sid}") or ""
    user = [m for m in llm.calls[0]["messages"] if m["role"] == "user"][-1]["content"]
    assert user.count("<PII:") == len(BYPASS_4B), user
    raw = [d for form in BYPASS_4B for d in re.findall(r"\d{3,}", form)]       # every digit group of every form
    blobs = {"model": json.dumps(llm.calls[0]["messages"], ensure_ascii=False), "session": stored,
             "trace": json.dumps(traces, ensure_ascii=False, default=str), "log": caplog.text}
    found = {where: [d for d in raw if d in NOISE.sub(" ", blob)] for where, blob in blobs.items()}
    assert all(not v for v in found.values()), found
    assert set(traces[-1]["pii_types"]) == {"IPN", "PHONE", "CARD"}
