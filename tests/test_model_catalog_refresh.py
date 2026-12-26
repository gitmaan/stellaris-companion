"""Questions must not wait for a model list when a usable choice already exists."""

import json
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from google.genai import types
from pydantic import BaseModel

from backend.core import advisor_providers
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
    SharedProviderPool,
)
from backend.core.model_routing import GEMINI_FLASH_MODEL, clear_model_state
from stellaris_companion.model_catalog import ModelCatalogCache

WAIT = 10
ASK = {"system_prompt": "System", "user_prompt": "User"}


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
        self.exhausted = set()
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

    def check(self, model):
        if model in self.exhausted:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
        if model in self.retired:
            raise RuntimeError("404 NOT_FOUND: model is not found")

    def generate_content(self, *, model, **kwargs):
        self.asked.append(model)
        self.check(model)
        return SimpleNamespace(text="Answer", model_version=model)

    def generate_content_stream(self, *, model, **kwargs):
        self.asked.append(model)
        self.check(model)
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
    threads = [threading.Thread(target=generator.generate, kwargs=ASK) for _ in range(2)]
    for thread in threads:
        thread.start()
    assert provider.listing.wait(WAIT)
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


class OpenRouter:
    """OpenRouter server whose model list can change or be held back."""

    old = "anthropic/claude-sonnet-5"
    new = "anthropic/claude-sonnet-6"
    selection = "stellaris:latest-stable/claude-sonnet"

    def __init__(self, model=selection):
        self.listed = [self.old]
        self.release = threading.Event()
        self.release.set()
        self.list_calls = 0
        self.asked = []
        self.rejection = None
        self.now = [0]
        self.generator = OpenAICompatibleAdvisorGenerator(
            config=AdvisorProviderConfig(
                provider="openrouter",
                model=model,
                base_url="https://openrouter.ai/api/v1",
                api_key="test-key",
            ),
            client=httpx.Client(transport=httpx.MockTransport(self.handle)),
            catalog=ModelCatalogCache(clock=lambda: self.now[0]),
        )

    def handle(self, request):
        if request.method == "GET":
            self.list_calls += 1
            assert self.release.wait(WAIT)
            return httpx.Response(200, json={"data": [{"id": name} for name in self.listed]})
        model = json.loads(request.content)["model"]
        self.asked.append(model)
        if self.rejection and model == self.old:
            return httpx.Response(self.rejection, json={"error": {"message": "Rejected"}})
        choice = {"message": {"content": "Answer"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"model": model, "choices": [choice]})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 404])
def test_latest_stable_selection_replaces_a_retired_model(status, stream):
    provider = OpenRouter()
    ask(provider.generator, stream)
    provider.listed = [provider.new]
    provider.rejection = status
    provider.now[0] = 3601
    result = ask(provider.generator, stream)
    assert provider.asked[1:] == [provider.old, provider.new]
    assert result.model == provider.new
    assert result.requested_model == provider.selection
    assert len(result.diagnostics) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 404])
def test_rejected_model_that_is_still_listed_is_not_replaced(status, stream):
    provider = OpenRouter()
    ask(provider.generator, stream)
    provider.listed = [provider.old, provider.new]
    provider.rejection = status
    provider.now[0] = 3601
    with pytest.raises(AdvisorProviderError, match="Rejected"):
        ask(provider.generator, stream)
    assert provider.asked[1:] == [provider.old]


def test_unsupported_schema_is_dropped_before_the_model_is_replaced():
    class Answer(BaseModel):
        title: str

    provider = OpenRouter()
    ask(provider.generator, False)
    provider.listed = [provider.new]
    provider.now[0] = 3601
    sent = []

    def handle(request):
        if request.method == "GET":
            return provider.handle(request)
        body = json.loads(request.content)
        sent.append((body["model"], "response_format" in body))
        if "response_format" in body:
            message = "No endpoints found that can handle requested parameters"
            return httpx.Response(404, json={"error": {"message": message}})
        choice = {"message": {"content": '{"title": "x"}'}, "finish_reason": "stop"}
        return httpx.Response(200, json={"model": body["model"], "choices": [choice]})

    provider.generator._client = httpx.Client(transport=httpx.MockTransport(handle))
    result = provider.generator.generate(
        system_prompt="s", user_prompt="u", response_schema=Answer, purpose="chronicle"
    )
    assert json.loads(result.text) == {"title": "x"}
    assert sent == [(provider.old, True), (provider.old, False)]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [401, 402, 429])
def test_other_rejections_never_wait_for_the_list(status, stream):
    provider = OpenRouter()
    ask(provider.generator, stream)
    provider.rejection = status
    provider.release.clear()
    provider.now[0] = 3601
    with pytest.raises(AdvisorProviderError, match="Rejected"):
        ask(provider.generator, stream)
    assert provider.asked[1:] == [provider.old]
    provider.release.set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("name", ["gemini", "openrouter"])
def test_missing_model_error_does_not_wait_for_a_hanging_list(name, stream, monkeypatch):
    monkeypatch.setattr(advisor_providers, "_REPLACEMENT_WAIT_SECONDS", 0.05)
    if name == "gemini":
        now = [0]
        provider = Provider("gemini-4-flash")
        generator = gemini(provider, now)
    else:
        provider = OpenRouter()
        now, generator = provider.now, provider.generator
    ask(generator, stream)
    provider.retired = {"gemini-4-flash"}
    provider.rejection = 404
    provider.release.clear()
    now[0] = 3601
    with pytest.raises(AdvisorProviderError) as error:
        ask(generator, stream)
    # The list is still held back, so the error did not wait for it.
    assert generator._catalog._refresh is not None
    assert error.value.code == "PROVIDER_MODEL_NOT_FOUND"
    assert len(provider.asked) == 2
    provider.release.set()


@pytest.mark.parametrize("stream", [False, True])
def test_retired_model_after_a_quota_fallback_never_adds_a_third_call(stream):
    now = [0]
    provider = Provider("gemini-4-flash", "gemini-4-flash-lite")
    generator = gemini(provider, now)
    ask(generator, stream)
    provider.names = ["gemini-5-flash"]
    provider.exhausted = {"gemini-4-flash"}
    provider.retired = {"gemini-4-flash-lite"}
    now[0] = 3601
    with pytest.raises(AdvisorProviderError):
        ask(generator, stream)
    assert provider.asked[1:] == ["gemini-4-flash", "gemini-4-flash-lite"]


@pytest.mark.parametrize("stream", [False, True])
def test_replacement_that_is_also_missing_stops_after_two_calls(stream):
    now = [0]
    provider = Provider("gemini-4-flash")
    generator = gemini(provider, now)
    ask(generator, stream)
    provider.names = ["gemini-5-flash", "gemini-5-flash-lite"]
    provider.retired = {"gemini-4-flash", "gemini-5-flash"}
    now[0] = 3601
    with pytest.raises(AdvisorProviderError):
        ask(generator, stream)
    assert provider.asked[1:] == ["gemini-4-flash", "gemini-5-flash"]


def test_pinned_model_never_loads_a_list():
    provider = OpenRouter(model="vendor/model")
    provider.generator.generate(**ASK)
    assert provider.asked == ["vendor/model"]
    assert provider.list_calls == 0


def test_key_or_provider_change_during_a_refresh_never_uses_the_old_list():
    providers = {"old": Provider("gemini-4-flash"), "new": Provider("gemini-5-flash")}
    now = [0]
    pool = SharedProviderPool()

    def get(key, provider="gemini"):
        config = AdvisorProviderConfig(
            provider=provider,
            model="vendor/model",
            base_url="https://openrouter.ai/api/v1",
            api_key=key,
        )
        generator = pool.get(config, gemini_client_factory=providers.__getitem__)
        generator._catalog._clock = lambda: now[0]
        return generator

    old = get("old")
    old.generate(**ASK)
    providers["old"].release.clear()
    now[0] = 3601
    old.generate(**ASK)
    new = get("new")
    assert new.generate(**ASK).model == "gemini-5-flash"
    other = get("other", "openrouter")
    providers["old"].release.set()
    finish_refresh(old)
    assert new.generate(**ASK).model == "gemini-5-flash"
    assert other._catalog._entries is None
    assert providers["new"].list_calls == 1


def test_many_questions_at_expiry_start_one_refresh():
    now = [0]
    provider = Provider("gemini-4-flash")
    generator = gemini(provider, now)
    generator.generate(**ASK)
    provider.release.clear()
    now[0] = 3601
    start = threading.Barrier(16)

    def question():
        start.wait(WAIT)
        generator.generate(**ASK)

    threads = [threading.Thread(target=question) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert provider.asked == ["gemini-4-flash"] * 17
    provider.release.set()
    finish_refresh(generator)
    assert provider.list_calls == 2


EXIT_DURING_REFRESH = """
import sys
from backend.core.advisor_providers import AdvisorProviderConfig, OpenAICompatibleAdvisorGenerator
from stellaris_companion.model_catalog import ModelCatalogCache

generator = OpenAICompatibleAdvisorGenerator(
    config=AdvisorProviderConfig(
        provider="custom", model="unused", base_url=sys.argv[1], api_key="test"
    ),
    catalog=ModelCatalogCache(),
)
generator._catalog._entries = [{"id": "known"}]
assert generator._catalog.get(generator._load_catalog) == [{"id": "known"}]
sys.stdin.readline()
if sys.argv[2] == "close":
    generator.close()
print("closed", flush=True)
"""


@pytest.mark.parametrize("close", ["close", "leave"])
def test_app_exits_while_a_refresh_hangs(close):
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(WAIT * 3)
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                EXIT_DURING_REFRESH,
                f"http://127.0.0.1:{server.getsockname()[1]}/v1",
                close,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            connection, _ = server.accept()
            with connection:
                assert connection.recv(1024).startswith(b"GET /v1/models")
                started = time.monotonic()
                output, _ = process.communicate("\n", timeout=WAIT * 3)
                # The unanswered request itself would only give up after ten seconds.
                assert time.monotonic() - started < 8
        finally:
            process.kill()
    assert output.strip() == "closed"
    assert process.returncode == 0
