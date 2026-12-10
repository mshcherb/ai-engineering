"""Fixtures and helpers of the API tests (HW4 A6): the FastAPI app from api.app.create_app with test Settings, fakeredis
and a fake model through app.dependency_overrides, an httpx.AsyncClient over ASGITransport with the app's
lifespan running. No network: agent.llm.AsyncOpenAI is replaced by a counting fake in every API test.

Not a conftest.py on purpose: tests/ is not a package, so pytest imports every conftest.py as the top-level
module `conftest`, and a tests/api/conftest.py would replace tests/conftest.py in sys.modules (the
`from conftest import ...` of the other test files would break; an __init__.py here would name this package
`api` and shadow the real api/). Test modules take the fixtures with `from apifix import *`.

Seams the tests rely on (implemented in api/):
- api.settings.Settings.load(**overrides): config.yaml `api:` + env (API_KEYS=name:key,...), overrides win;
  fields used here: start_mcp, warm_index, watchlist_db, memory_db, max_question_chars.
- api.app.create_app(settings) -> FastAPI; app.state.llm_client = the one AsyncOpenAI of the process
  (built in the lifespan through agent.llm.make_async_client, i.e. agent.llm.AsyncOpenAI).
- api.deps.get_redis / get_llm: dependencies replaced via app.dependency_overrides."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import fakeredis
import httpx
import pytest

from conftest import FakeLLM, text_reply  # tests/conftest.py

__all__ = ["API_KEY", "KEY_NAME", "ANSWER", "EndlessLLM", "SignallingLLM", "wait_event_or_task", "make_app", "running",
           "openai_fake", "settings", "redis_fake", "llm", "app", "client", "auth"]

API_KEY = "test-key-0123456789abcdef"
KEY_NAME = "tester"
ANSWER = "Тестова відповідь без інструментів."


class EndlessLLM(FakeLLM):
    """FakeLLM that never runs out: every achat answers ANSWER without tools, after `delay` seconds of
    asyncio.sleep (never time.sleep). Calls are recorded in .calls as in FakeLLM."""

    def __init__(self, text: str = ANSWER, delay: float = 0.0):
        super().__init__([])
        self.text, self.delay = text, delay

    def _next(self, messages, specs, max_tokens, deadline):
        self.calls.append({"messages": [dict(m) for m in messages], "specs": specs, "max_tokens": max_tokens,
                           "deadline": deadline})
        text, delay = self.text, self.delay

        async def step(messages, specs, max_tokens):
            if delay:
                await asyncio.sleep(delay)
            return text_reply(text)
        return step


class SignallingLLM(EndlessLLM):
    """EndlessLLM whose every model call sets .called (an asyncio.Event): tests wait for "the model call has
    started" on the event instead of polling .calls in a fixed time window."""

    def __init__(self, text: str = ANSWER, delay: float = 0.0):
        super().__init__(text, delay)
        self.called = asyncio.Event()

    def _next(self, messages, specs, max_tokens, deadline):
        step = super()._next(messages, specs, max_tokens, deadline)
        self.called.set()
        return step


async def wait_event_or_task(event: asyncio.Event, task: asyncio.Task, timeout: float = 30.0) -> None:
    """Wait until `event` is set or `task` ends (whichever comes first), at most `timeout` s: the timeout only
    bounds a real hang, it is not a race window. The caller asserts on event.is_set() afterwards."""
    waiter = asyncio.create_task(event.wait())
    try:
        await asyncio.wait({waiter, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()


def canned_completion(text: str = ANSWER):
    """What AsyncOpenAI.chat.completions.create returns, enough for agent.llm.LLM._reply."""
    usage = SimpleNamespace(prompt_tokens=50, completion_tokens=10, prompt_tokens_details=None, cost=None)
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def counting_openai():
    """A fresh AsyncOpenAI stand-in class: counts constructions (cls.instances) and create calls (.creates);
    create answers a canned completion without any network."""

    class FakeAsyncOpenAI:
        instances: list = []

        def __init__(self, *args, **kwargs):
            self.kwargs, self.creates = kwargs, 0
            type(self).instances.append(self)
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **kwargs):
            return self

        async def create(self, **kwargs):
            if kwargs.get("stream"):
                raise AssertionError("streaming is not part of the JSON API test")
            self.creates += 1
            return canned_completion()

    FakeAsyncOpenAI.instances = []
    return FakeAsyncOpenAI


@pytest.fixture
def openai_fake(monkeypatch):
    """Every API test: no real model client. API_KEYS holds the test key; a dummy OpenRouter key lets the
    lifespan build its (fake) client."""
    import agent.llm
    fake = counting_openai()
    monkeypatch.setattr(agent.llm, "AsyncOpenAI", fake)
    monkeypatch.setenv("API_KEYS", f"{KEY_NAME}:{API_KEY},other:other-key-0123456789")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-dummy-openrouter-key")
    monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)      # B7: an alert in a test never POSTs anywhere
    return fake


@pytest.fixture
def settings(openai_fake, tmp_path):
    from api.settings import Settings
    return Settings.load(start_mcp=False, warm_index=False,
                         watchlist_db=str(tmp_path / "watchlist.sqlite"), memory_db=str(tmp_path / "memory.sqlite"))


@pytest.fixture
def redis_fake():
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def llm():
    return EndlessLLM()


def make_app(settings, redis=None, llm=None):
    """create_app(settings) with get_redis / get_llm overridden (None = keep the app's own dependency)."""
    from api.app import create_app
    from api.deps import get_llm, get_redis
    app = create_app(settings)
    if redis is not None:
        app.dependency_overrides[get_redis] = lambda: redis
    if llm is not None:
        app.dependency_overrides[get_llm] = lambda: llm
    return app


@asynccontextmanager
async def running(app):
    """The app's lifespan around an httpx.AsyncClient on ASGITransport (asgi-lifespan is not installed)."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api.test", timeout=30) as client:
            yield client


@pytest.fixture
def app(settings, redis_fake, llm):
    return make_app(settings, redis=redis_fake, llm=llm)


@pytest.fixture
async def client(app):
    async with running(app) as c:
        yield c


@pytest.fixture
def auth():
    return {"X-API-Key": API_KEY}
