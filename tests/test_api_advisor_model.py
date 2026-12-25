"""Switching the model of the current provider in a running backend."""

import os
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import backend.api.server as server
from backend.core import model_routing
from backend.core.advisor_providers import AdvisorGenerationResult
from backend.core.chronicle import ChronicleGenerator
from backend.core.companion import AdvisorSource, Companion

HEADERS = {"Authorization": "Bearer test-token"}
SOURCE = AdvisorSource(
    briefing_json="{}",
    save_id="save-1",
    game_date="2300.01.01",
    source_hash="hash",
    data_note=None,
    system_prompt="Advise.",
)


def _start(monkeypatch, *, stage="ready", **env):
    values = {
        "GOOGLE_API_KEY": None,
        "STELLARIS_ADVISOR_API_KEY": None,
        "STELLARIS_ADVISOR_BASE_URL": None,
        "STELLARIS_ADVISOR_MODEL": "",
        "STELLARIS_MODEL_ROUTING_MODE": "quality_first",
        **env,
        server.ENV_API_TOKEN: "test-token",
    }
    for key, value in values.items():
        # Set first, so that pytest also restores what the endpoint writes.
        monkeypatch.setenv(key, value or "")
        if value is None:
            monkeypatch.delenv(key)
    app = server.create_app()
    app.state.companion = Companion(save_path=None, auto_precompute=False)
    app.state.ingestion = SimpleNamespace(get_status=lambda: {"stage": stage})
    return app, TestClient(app, raise_server_exceptions=False)


def _custom(monkeypatch, **kwargs):
    return _start(
        monkeypatch,
        STELLARIS_ADVISOR_PROVIDER="custom",
        STELLARIS_ADVISOR_BASE_URL="http://127.0.0.1:9/v1",
        STELLARIS_ADVISOR_API_KEY="secret-key",
        STELLARIS_ADVISOR_MODEL="old-model",
        **kwargs,
    )


def _switch(client, model, mode="quality_first"):
    return client.post(
        "/api/advisor-model", json={"model": model, "model_routing_mode": mode}, headers=HEADERS
    )


def _settings(companion):
    return (
        companion.advisor_provider_config,
        companion.advisor_model,
        companion.model_routing_mode,
        type(companion._advisor_generator),
        getattr(companion._advisor_generator, "config", None),
    )


def _record_generation(monkeypatch, generator_type, before=lambda: None):
    calls = []

    def generate(self, *, model=None, model_routing_mode=None, **_kwargs):
        calls.append((self.config.model, model_routing_mode))
        before()
        used = model or self.config.model
        return AdvisorGenerationResult(
            text="Answer", model=used, requested_model=used, provider=self.config.provider
        )

    monkeypatch.setattr(generator_type, "generate", generate)
    return calls


def _ask(companion):
    return companion.ask_precomputed_with_context(
        question="What now?", session_key="s", source=SOURCE, persist_memory=False
    )


@pytest.mark.parametrize(
    ("env", "model", "mode"),
    [
        ({"STELLARIS_ADVISOR_PROVIDER": "gemini", "GOOGLE_API_KEY": "k"}, "", "conserve"),
        ({"STELLARIS_ADVISOR_PROVIDER": "gemini", "GOOGLE_API_KEY": "k"}, "gemini-x", "auto"),
        ({"STELLARIS_ADVISOR_PROVIDER": "gemini"}, "gemini-x", "conserve"),
        (
            {"STELLARIS_ADVISOR_PROVIDER": "deepseek", "STELLARIS_ADVISOR_API_KEY": "k"},
            "deepseek-chat",
            "quality_first",
        ),
        ({"STELLARIS_ADVISOR_PROVIDER": "ollama"}, " llama ", "quality_first"),
        (
            {"STELLARIS_ADVISOR_PROVIDER": "openrouter", "STELLARIS_ADVISOR_MODEL": "a/b"},
            "",
            "quality_first",
        ),
    ],
)
def test_switch_matches_a_backend_started_with_the_same_settings(monkeypatch, env, model, mode):
    app, client = _start(monkeypatch, **env)

    assert _switch(client, model, mode).json() == {"ok": True}

    fresh = Companion(save_path=None, auto_precompute=False)
    assert _settings(app.state.companion) == _settings(fresh)


def test_switch_starts_with_a_fresh_model_catalog_and_quota_state(monkeypatch):
    app, client = _start(monkeypatch, STELLARIS_ADVISOR_PROVIDER="gemini", GOOGLE_API_KEY="k")
    companion = app.state.companion
    old_catalog = companion._advisor_generator._catalog
    request = SimpleNamespace(app=app)
    old_chronicle = server._shared_chronicle_provider_generator(request)
    model_routing.mark_model_failure(
        "gemini-3.8-flash", model_routing.ModelFailure(reason="daily_quota", message="")
    )

    # Even with nothing changed, as saving again has always been a way to retry.
    assert _switch(client, "").status_code == 200

    assert companion._advisor_generator._catalog is not old_catalog
    assert server._shared_chronicle_provider_generator(request) is not old_chronicle
    assert not model_routing.is_model_temporarily_unavailable("gemini-3.8-flash")


def test_running_question_keeps_its_model_and_the_next_uses_the_new_one(monkeypatch):
    app, client = _custom(monkeypatch)
    companion = app.state.companion
    started, release = threading.Event(), threading.Event()

    def wait_once():
        if not started.is_set():
            started.set()
            assert release.wait(10)

    calls = _record_generation(monkeypatch, type(companion._advisor_generator), wait_once)
    replies = []
    running = threading.Thread(target=lambda: replies.append(_ask(companion)))
    running.start()
    try:
        assert started.wait(10)
        assert _switch(client, "new-model", "conserve").status_code == 200
        assert _switch(client, "newest-model", "conserve").status_code == 200
        replies.insert(0, _ask(companion))
    finally:
        release.set()
        running.join(10)

    assert [reply.stats["model"] for reply in replies] == ["newest-model", "old-model"]
    assert calls == [("old-model", "quality_first"), ("newest-model", "conserve")]


def test_running_chronicle_keeps_its_model_and_the_next_uses_the_new_one(monkeypatch):
    app, client = _custom(monkeypatch)
    request = SimpleNamespace(app=app)

    def start():
        return ChronicleGenerator(
            db=None, provider_generator=server._shared_chronicle_provider_generator(request)
        )

    running = start()
    http_client = running.provider_generator.client
    assert _switch(client, "new-model", "conserve").status_code == 200
    following = start()

    assert (running.provider_config.model, running.model_routing_mode) == (
        "old-model",
        "quality_first",
    )
    assert running.provider_generator.config.model == "old-model"
    assert not http_client.is_closed
    assert following.provider_generator.config.model == "new-model"
    assert following.model_routing_mode == "conserve"


@pytest.mark.parametrize("stage", ["parsing_t0", "precomputing_t2", "persisting"])
def test_switch_does_not_disturb_a_save_that_is_loading(monkeypatch, stage):
    app, client = _custom(monkeypatch, stage=stage)
    assert _switch(client, "new-model").status_code == 200
    assert app.state.companion.advisor_model == "new-model"


@pytest.mark.parametrize("stage", ["idle", "error"])
def test_switch_is_refused_while_a_restart_could_still_find_a_save(monkeypatch, stage):
    app, client = _custom(monkeypatch, stage=stage)
    assert _switch(client, "new-model").status_code == 409
    assert app.state.companion.advisor_model == "old-model"
    assert os.environ["STELLARIS_ADVISOR_MODEL"] == "old-model"


def test_failed_switch_changes_nothing_and_reveals_no_secret(monkeypatch, caplog):
    app, client = _custom(monkeypatch)
    before = _settings(app.state.companion)

    def fail(**kwargs):
        raise RuntimeError("no generator")

    monkeypatch.setattr("backend.core.companion.create_advisor_generator", fail)
    response = _switch(client, "new-model")

    assert response.status_code == 500
    assert _settings(app.state.companion) == before
    assert os.environ["STELLARIS_ADVISOR_MODEL"] == "old-model"
    assert "secret-key" not in response.text + caplog.text


def test_switch_requires_the_backend_token(monkeypatch):
    app, client = _custom(monkeypatch)
    body = {"model": "new-model", "model_routing_mode": "conserve"}
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert client.post("/api/advisor-model", json=body, headers=headers).status_code == 401
    assert app.state.companion.advisor_model == "old-model"
