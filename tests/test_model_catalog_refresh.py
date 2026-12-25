"""Questions must not wait for a model list when a usable choice already exists."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import types

from backend.api.server import create_app
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
    SharedProviderPool,
)
from backend.core.companion import Companion
from backend.core.model_routing import GEMINI_FLASH_MODEL, clear_model_state
from stellaris_companion.model_catalog import ModelCatalogCache

WAIT = 10
ASK = {"system_prompt": "System", "user_prompt": "User"}
SELECTION = "stellaris:latest-stable/claude-sonnet"


@pytest.fixture(autouse=True)
def reset_routes():
    clear_model_state()
    yield
    clear_model_state()


class Provider:
    """Gemini client whose model list can be held back, changed or made to fail."""

    def __init__(self, *names):
        self.names = list(names)
        self.error = None
        self.retired = set()
        self.release = threading.Event()
        self.release.set()
        self.listing = threading.Event()
        self.list_calls = 0
        self.asked = []
        self.models = self

    def list(self, **kwargs):
        self.list_calls += 1
        self.listing.set()
        assert self.release.wait(WAIT)
        if self.error:
            raise self.error
        return [
            types.Model(name=f"models/{name}", supported_actions=["generateContent"])
            for name in self.names
        ]

    def generate_content(self, *, model, **kwargs):
        self.asked.append(model)
        if model in self.retired:
            raise RuntimeError("404 NOT_FOUND: model is not found")
        return SimpleNamespace(text="Answer", model_version=model)

    def generate_content_stream(self, *, model, **kwargs):
        self.asked.append(model)
        if model in self.retired:
            raise RuntimeError("404 NOT_FOUND: model is not found")
        yield SimpleNamespace(
            text="Answer", candidates=[SimpleNamespace(finish_reason="STOP")], model_version=model
        )


def gemini(provider, now=None):
    now = now or [0]
    return GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(provider="gemini", model="unused", api_key="test"),
        client=provider,
        catalog=ModelCatalogCache(clock=lambda: now[0]),
    )


def finish_refresh(generator):
    """Wait for the refresh that is running, if any."""
    refresh = generator._catalog._refresh
    if refresh is not None:
        refresh.exception(WAIT)


def ask(generator, stream):
    if not stream:
        return generator.generate(**ASK)
    return list(generator.generate_stream(**ASK))[-1].result


def test_expired_list_answers_at_once_and_is_refreshed_once():
    now = [0]
    provider = Provider("gemini-4-flash")
    generator = gemini(provider, now)
    generator.generate(**ASK)
    provider.names = ["gemini-5-flash"]
    provider.release.clear()
    now[0] = 3601
    # Both finish while the list is still held back.
    generator.generate(**ASK)
    generator.generate(**ASK)
    assert provider.asked == ["gemini-4-flash"] * 3
    provider.release.set()
    finish_refresh(generator)
    generator.generate(**ASK)
    assert provider.asked[-1] == "gemini-5-flash"
    assert provider.list_calls == 2


def test_concurrent_first_questions_share_one_load():
    provider = Provider("gemini-4-flash")
    provider.release.clear()
    generator = gemini(provider)
    generator.prewarm_catalog()
    assert provider.listing.wait(WAIT)
    threads = [threading.Thread(target=generator.generate, kwargs=ASK) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert provider.asked == []
    provider.release.set()
    for thread in threads:
        thread.join(WAIT)
    assert provider.asked == ["gemini-4-flash"] * 2
    assert provider.list_calls == 1


@pytest.mark.parametrize("error", ["429 quota exceeded", "500 INTERNAL", "timed out"])
def test_first_failure_then_retries_in_the_background_until_it_recovers(error):
    now = [0]
    provider = Provider("gemini-4-flash")
    provider.error = RuntimeError(error)
    generator = gemini(provider, now)
    generator.generate(**ASK)
    generator.generate(**ASK)
    assert provider.list_calls == 1
    now[0] = 61
    provider.error = None
    provider.release.clear()
    generator.generate(**ASK)
    assert provider.asked == [GEMINI_FLASH_MODEL] * 3
    provider.release.set()
    finish_refresh(generator)
    generator.generate(**ASK)
    assert provider.asked[-1] == "gemini-4-flash"
    assert provider.list_calls == 2


@pytest.mark.parametrize("stream", [False, True])
def test_retired_model_from_an_expired_list_is_replaced_within_two_calls(stream):
    now = [0]
    provider = Provider("gemini-4-flash", "gemini-4-flash-lite")
    generator = gemini(provider, now)
    ask(generator, stream)
    provider.names = ["gemini-5-flash", "gemini-4-flash-lite"]
    provider.retired = {"gemini-4-flash"}
    now[0] = 3601
    result = ask(generator, stream)
    assert provider.asked[1:] == ["gemini-4-flash", "gemini-5-flash"]
    assert result.model == result.requested_model == "gemini-5-flash"
    assert len(result.diagnostics) == 2


@pytest.mark.parametrize("expired", [False, True])
def test_missing_model_that_is_still_listed_is_not_retried(expired):
    now = [0]
    provider = Provider("gemini-4-flash", "gemini-4-flash-lite")
    generator = gemini(provider, now)
    generator.generate(**ASK)
    provider.retired = {"gemini-4-flash"}
    if expired:
        now[0] = 3601
    with pytest.raises(AdvisorProviderError) as error:
        generator.generate(**ASK)
    assert error.value.code == "PROVIDER_MODEL_NOT_FOUND"
    assert provider.asked == ["gemini-4-flash"] * 2
    assert provider.list_calls == (2 if expired else 1)


def test_expired_list_without_a_usable_model_waits_for_the_new_one():
    now = [0]
    provider = Provider()
    generator = gemini(provider, now)
    with pytest.raises(AdvisorProviderError, match="No stable Gemini"):
        generator.generate(**ASK)
    provider.names = ["gemini-4-flash"]
    now[0] = 3601
    assert generator.generate(**ASK).model == "gemini-4-flash"


def openrouter(handle, now, model=SELECTION, key="test-key"):
    return OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="openrouter",
            model=model,
            base_url="https://openrouter.ai/api/v1",
            api_key=key,
        ),
        client=httpx.Client(transport=httpx.MockTransport(handle)),
        catalog=ModelCatalogCache(clock=lambda: now[0]),
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("status", "message"), [(404, "No endpoints found"), (400, "x is not a valid model ID")]
)
def test_latest_stable_selection_replaces_a_retired_model(stream, status, message):
    now = [0]
    listed = ["anthropic/claude-sonnet-5"]
    retired = set()
    asked = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": name} for name in listed]})
        model = json.loads(request.content)["model"]
        asked.append(model)
        if model in retired:
            return httpx.Response(status, json={"error": {"message": message}})
        choice = {"message": {"content": "Answer"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"model": model, "choices": [choice]})

    generator = openrouter(handle, now)
    ask(generator, stream)
    listed[:] = ["anthropic/claude-sonnet-6"]
    retired.add("anthropic/claude-sonnet-5")
    now[0] = 3601
    result = ask(generator, stream)
    assert asked[1:] == ["anthropic/claude-sonnet-5", "anthropic/claude-sonnet-6"]
    assert result.model == "anthropic/claude-sonnet-6"
    assert result.requested_model == SELECTION


def test_failed_early_load_leaves_a_selection_without_default_its_own_attempt():
    replies = [httpx.Response(503), httpx.Response(200, json={"data": []})]
    generator = openrouter(lambda request: replies.pop(0), [0])
    generator.prewarm_catalog()
    finish_refresh(generator)
    with pytest.raises(AdvisorProviderError, match="No stable model"):
        generator.generate(**ASK)
    assert replies == []


def test_pinned_model_never_loads_a_list():
    generator = openrouter(lambda request: pytest.fail("unexpected request"), [0], "vendor/model")
    generator.prewarm_catalog()
    assert generator._catalog._refresh is None


def test_key_change_during_a_refresh_never_uses_the_old_list():
    providers = {"old": Provider("gemini-4-flash"), "new": Provider("gemini-5-flash")}
    providers["old"].release.clear()
    pool = SharedProviderPool()

    def get(key):
        config = AdvisorProviderConfig(provider="gemini", model="unused", api_key=key)
        return pool.get(config, gemini_client_factory=providers.__getitem__)

    old = get("old")
    old.prewarm_catalog()
    assert providers["old"].listing.wait(WAIT)
    new = get("new")
    assert new.generate(**ASK).model == "gemini-5-flash"
    providers["old"].release.set()
    finish_refresh(old)
    assert new.generate(**ASK).model == "gemini-5-flash"
    assert providers["new"].list_calls == 1


def test_only_preparing_a_question_starts_the_load(monkeypatch):
    monkeypatch.setenv("STELLARIS_API_TOKEN", "test-token")
    provider = Provider("gemini-4-flash")
    provider.release.clear()
    app = create_app()
    app.state.companion = Companion(advisor_generator=gemini(provider), auto_precompute=False)
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-token"}
    assert client.get("/api/health", headers=headers).status_code == 200
    assert provider.list_calls == 0
    assert client.post("/api/chat/prepare").status_code == 401
    # Answers while the list is still held back.
    assert client.post("/api/chat/prepare", headers=headers).json() == {"ok": True}
    assert provider.listing.wait(WAIT)
    assert client.post("/api/chat/prepare", headers=headers).status_code == 200
    provider.release.set()
    assert provider.list_calls == 1
    assert provider.asked == []
