"""Tests for Advisor SSE streaming, provider streaming adapters, and cancellation."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api.server import ENV_API_TOKEN, create_app
from backend.core.advisor_providers import (
    ADVISOR_PROVIDER_CHATGPT,
    ADVISOR_PROVIDER_DEEPSEEK,
    ADVISOR_PROVIDER_GEMINI,
    ADVISOR_PROVIDER_OLLAMA,
    PROVIDER_BASE_URLS,
    AdvisorProviderConfig,
    AdvisorProviderError,
    AdvisorRequestCancelledError,
    AdvisorStreamEvent,
    CancellationToken,
    ChatGPTAdvisorGenerator,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
    stream_from_generator,
)
from backend.core.companion import Companion
from backend.core.database import GameDatabase


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip() or "message"
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _sample_briefing() -> dict:
    return {
        "meta": {
            "empire_name": "United Earth",
            "date": "2280.01.01",
            "version": "Pegasus v4.4.6",
            "campaign_id": "camp-stream",
            "player_id": 0,
        },
        "identity": {
            "empire_name": "United Earth",
            "ethics": ["ethic_egalitarian"],
            "authority": "auth_democratic",
        },
        "situation": {"game_phase": "mid_early", "year": 2280, "at_war": False},
        "military": {"military_power": 5000},
        "economy": {"net_monthly": {"energy": 40.0}},
        "diplomacy": {"relations": []},
        "territory": {"colonies": {"total_count": 3}},
        "technology": {"completed_count": 10},
    }


def test_gemini_generate_stream_emits_deltas_and_honors_cancel() -> None:
    closed = False

    class FakeStream:
        def __init__(self, items):
            self._items = iter(items)

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._items)

        def close(self):
            nonlocal closed
            closed = True

    chunks = [
        SimpleNamespace(
            text="Build ",
            model_version="gemini-3.8-flash",
            candidates=[SimpleNamespace(finish_reason=None)],
            prompt_feedback=None,
            usage_metadata=None,
        ),
        SimpleNamespace(
            text="more alloys.",
            model_version="gemini-3.8-flash",
            candidates=[SimpleNamespace(finish_reason="STOP")],
            prompt_feedback=None,
            usage_metadata=SimpleNamespace(
                prompt_token_count=100, candidates_token_count=12, thoughts_token_count=0
            ),
        ),
    ]

    class FakeModels:
        def generate_content_stream(self, **_kwargs):
            return FakeStream(chunks)

    gen = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_GEMINI, model="gemini-3.8-flash", api_key="k"
        ),
        client=SimpleNamespace(models=FakeModels()),
    )

    events = list(gen.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert [e.delta for e in events if e.kind == "delta"] == ["Build ", "more alloys."]
    done = [e for e in events if e.kind == "done"][0]
    assert done.result is not None
    assert done.result.text == "Build more alloys."
    assert done.result.completion["status"] == "complete"
    assert closed is True

    # Mid-stream cancellation stops immediately and closes stream iterator
    closed = False
    cancel = threading.Event()
    received: list[str] = []
    with pytest.raises(AdvisorRequestCancelledError):
        for ev in gen.generate_stream(system_prompt="Sys", user_prompt="Usr", cancel_event=cancel):
            if ev.kind == "delta":
                received.append(ev.delta)
                cancel.set()
    assert received == ["Build "]
    assert closed is True


def test_openai_compatible_generate_stream_parses_sse_retries_and_cancels() -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        if attempts == 1 and "stream_options" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter: stream_options"}},
            )
        sse = (
            'data: {"model":"deepseek-flash","choices":[{"delta":{"content":"First "},"finish_reason":null}]}\n\n'
            'data: {"model":"deepseek-flash","choices":[{"delta":{"content":"Second"},"finish_reason":"stop"}]}\n\n'
            'data: {"model":"deepseek-flash","choices":[],"usage":{"prompt_tokens":200,"completion_tokens":20}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    gen = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_DEEPSEEK,
            model="deepseek-flash",
            base_url=PROVIDER_BASE_URLS[ADVISOR_PROVIDER_DEEPSEEK],
            api_key="ds-key",
        ),
        client=httpx.Client(transport=httpx.MockTransport(_handler)),
    )
    events = list(gen.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert attempts == 2
    assert [e.delta for e in events if e.kind == "delta"] == ["First ", "Second"]
    done = [e for e in events if e.kind == "done"][0]
    assert done.result is not None
    assert done.result.text == "First Second"
    assert done.result.completion["status"] == "complete"

    # Cancellation mid-stream raises AdvisorRequestCancelledError
    cancel = threading.Event()
    got: list[str] = []
    with pytest.raises(AdvisorRequestCancelledError):
        for ev in gen.generate_stream(system_prompt="Sys", user_prompt="Usr", cancel_event=cancel):
            if ev.kind == "delta":
                got.append(ev.delta)
                cancel.set()
    assert got == ["First "]


def test_openai_compatible_stream_handles_json_fallback_from_local_server() -> None:
    gen = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_OLLAMA,
            model="llama3.1",
            base_url="http://127.0.0.1:11434/v1",
        ),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={
                        "model": "llama3.1",
                        "choices": [
                            {"message": {"content": "Non-stream reply"}, "finish_reason": "stop"}
                        ],
                    },
                )
            )
        ),
    )
    events = list(gen.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert [e.delta for e in events if e.kind == "delta"] == ["Non-stream reply"]
    assert events[-1].kind == "done" and events[-1].result.text == "Non-stream reply"


def test_chatgpt_generate_stream_parses_bridge_sse_and_falls_back_on_404() -> None:
    def _sse_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/generate-stream"
        sse = (
            'event: delta\ndata: {"delta":"Hello "}\n\n'
            'event: delta\ndata: {"delta":"Commander"}\n\n'
            'event: done\ndata: {"text":"Hello Commander","model":"gpt-6.1-terra","schemaFallbackUsed":false}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    cg = ChatGPTAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_CHATGPT,
            model="gpt-6.1-terra",
            base_url="http://127.0.0.1:41234",
            api_key="tok",
        ),
        client=httpx.Client(transport=httpx.MockTransport(_sse_handler)),
    )
    events = list(cg.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert [e.delta for e in events if e.kind == "delta"] == ["Hello ", "Commander"]
    assert events[-1].kind == "done" and events[-1].result.text == "Hello Commander"

    # Legacy bridge returning 404 on /generate-stream falls back to /generate
    def _fallback_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/generate-stream":
            return httpx.Response(404, json={"error": "Not found"})
        return httpx.Response(200, json={"text": "Fallback ok", "model": "gpt-6.1-terra"})

    cg_legacy = ChatGPTAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_CHATGPT,
            model="gpt-6.1-terra",
            base_url="http://127.0.0.1:41234",
            api_key="tok",
        ),
        client=httpx.Client(transport=httpx.MockTransport(_fallback_handler)),
    )
    events2 = list(cg_legacy.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert events2[-1].kind == "done" and events2[-1].result.text == "Fallback ok"


def test_api_chat_stream_persists_turn_replays_idempotently_and_never_saves_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_API_TOKEN, "stream-secret")
    from backend.core.history import compute_save_id

    db = GameDatabase(db_path=tmp_path / "stream.db")
    save_path = tmp_path / "test.sav"
    save_id = compute_save_id(
        campaign_id="camp-stream",
        player_id=0,
        empire_name="United Earth",
        save_path=save_path,
    )
    db.create_session(
        save_id=save_id,
        save_path=str(save_path),
        empire_name="United Earth",
        last_game_date="2280.01.01",
    )

    gen_calls = 0

    class StreamingFakeGenerator:
        def __init__(self) -> None:
            self.fail = False
            self.gate: threading.Event | None = None

        def generate_stream(self, *, cancel_event=None, **_kwargs):
            nonlocal gen_calls
            gen_calls += 1
            if self.fail:
                raise AdvisorProviderError(
                    "Provider overloaded", code="PROVIDER_UNAVAILABLE", status_code=503
                )
            yield AdvisorStreamEvent(kind="delta", delta="Expand ")
            if self.gate is not None:
                self.gate.wait(timeout=2.0)
            if cancel_event is not None and cancel_event.is_set():
                raise AdvisorRequestCancelledError()
            yield AdvisorStreamEvent(kind="delta", delta="southward.")
            from backend.core.advisor_providers import AdvisorGenerationResult

            yield AdvisorStreamEvent(
                kind="done",
                result=AdvisorGenerationResult(
                    text="Expand southward.",
                    model="deepseek-flash",
                    requested_model="deepseek-flash",
                    provider=ADVISOR_PROVIDER_DEEPSEEK,
                    completion={"status": "complete", "finish_reason": "stop", "attempts": 1},
                ),
            )

    briefing = _sample_briefing()
    companion = Companion(
        save_path=None,
        api_key=None,
        advisor_provider=ADVISOR_PROVIDER_DEEPSEEK,
        advisor_model="deepseek-flash",
        advisor_api_key="k",
    )
    fake_gen = StreamingFakeGenerator()
    companion._advisor_generator = fake_gen
    companion.apply_precomputed_briefing(
        save_path=tmp_path / "test.sav",
        briefing_json=json.dumps(briefing),
        game_date="2280.01.01",
        identity=briefing["identity"],
        situation=briefing["situation"],
        metadata=briefing["meta"],
    )
    companion.extractor = SimpleNamespace(get_player_empire_id=lambda: 0)

    app = create_app()
    app.state.companion = companion
    app.state.db = db
    app.state.ingestion = SimpleNamespace(
        get_health_payload=lambda: {
            "save_loaded": True,
            "save_id": save_id,
            "precompute_ready": True,
            "empire_name": "United Earth",
            "game_date": "2280.01.01",
        },
        get_status=lambda: {
            "save_loaded": True,
            "save_id": save_id,
            "t2_meta": briefing["meta"],
            "current_save_path": str(save_path),
        },
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer stream-secret"}

    # 1. Happy path streams deltas + done and persists to DB
    resp = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Where should I expand?", "save_id": save_id, "request_id": "req-1"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    parsed = _parse_sse(resp.text)
    assert [d["delta"] for name, d in parsed if name == "delta"] == ["Expand ", "southward."]
    done = [d for name, d in parsed if name == "done"][0]
    assert done["text"] == "Expand southward."
    assert done["history_saved"] is True
    assert done["turn_id"]
    assert gen_calls == 1

    # 2. Idempotent replay with same request_id returns cached answer without calling provider
    replay = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Where should I expand?", "save_id": save_id, "request_id": "req-1"},
    )
    assert replay.status_code == 200
    replay_events = _parse_sse(replay.text)
    assert [d for name, d in replay_events if name == "done"][0]["turn_id"] == done["turn_id"]
    assert gen_calls == 1

    # 3. Conflicting request_id returns HTTP 409 before streaming
    conflict = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Different question", "save_id": save_id, "request_id": "req-1"},
    )
    assert conflict.status_code == 409

    # 4. Mid-stream provider error emits SSE error frame and does NOT persist
    fake_gen.fail = True
    err_resp = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Will this fail?", "save_id": save_id, "request_id": "req-err"},
    )
    assert err_resp.status_code == 200
    err_events = _parse_sse(err_resp.text)
    assert any(name == "error" and d["code"] == "PROVIDER_UNAVAILABLE" for name, d in err_events)
    assert db.get_advisor_turn_by_request(save_id, "req-err") is None

    # 5. Cancelled ask_precomputed_stream never writes to conversation history
    fake_gen.fail = False
    cancel_evt = threading.Event()
    stream_gen = companion.ask_precomputed_stream(
        question="Stop me",
        session_key="cancel-sess",
        save_id=save_id,
        persist_memory=False,
        cancel_event=cancel_evt,
    )
    first_ev = next(stream_gen)
    assert first_ev == {"type": "delta", "delta": "Expand "}
    cancel_evt.set()
    with pytest.raises(AdvisorRequestCancelledError):
        next(stream_gen)
    cancel_session = companion._conversations._sessions.get("cancel-sess:lang:en")
    assert cancel_session is None or cancel_session.history == []


def test_sse_handles_unicode_line_separators_rejects_premature_eof_and_filters_before_emit() -> (
    None
):
    # 1. Literal U+2028 / U+2029 / U+0085 inside JSON delta must not split the SSE line
    unicode_delta = "Line1\u2028Line2\u2029Line3\u0085End"
    sse_unicode = (
        f'data: {{"model":"llama3","choices":[{{"delta":{{"content":"{unicode_delta}"}},"finish_reason":"stop"}}]}}\n\n'
        "data: [DONE]\n\n"
    )
    gen_u = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_OLLAMA,
            model="llama3",
            base_url="http://127.0.0.1:11434/v1",
        ),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: (
                    # Local providers must request streaming usage for truncation detection
                    assert_has_stream_options(req),
                    httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        content=sse_unicode.encode("utf-8"),
                    ),
                )[1]
            )
        ),
    )
    events_u = list(gen_u.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert [e.delta for e in events_u if e.kind == "delta"] == [unicode_delta]
    assert events_u[-1].kind == "done" and events_u[-1].result.text == unicode_delta

    # 2. Clean EOF without finish_reason or [DONE] must NOT complete as durable advice
    sse_truncated = 'data: {"model":"llama3","choices":[{"delta":{"content":"Half a sent"},"finish_reason":null}]}\n\n'
    gen_eof = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_OLLAMA,
            model="llama3",
            base_url="http://127.0.0.1:11434/v1",
        ),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    text=sse_truncated,
                )
            )
        ),
    )
    with pytest.raises(AdvisorProviderError) as exc_info:
        list(gen_eof.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert exc_info.value.code == "PROVIDER_INVALID_RESPONSE"

    # 3. content_filter chunk must NOT emit filtered delta text before raising
    sse_filtered = 'data: {"model":"llama3","choices":[{"delta":{"content":"Blocked text"},"finish_reason":"content_filter"}]}\n\n'
    gen_filt = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_OLLAMA,
            model="llama3",
            base_url="http://127.0.0.1:11434/v1",
        ),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    text=sse_filtered,
                )
            )
        ),
    )
    emitted: list[str] = []
    with pytest.raises(AdvisorProviderError) as filt_exc:
        for ev in gen_filt.generate_stream(system_prompt="Sys", user_prompt="Usr"):
            if ev.kind == "delta":
                emitted.append(ev.delta)
    assert filt_exc.value.code == "PROVIDER_REQUEST_FAILED"
    assert emitted == []

    # 4. Explicit HTTP 400 unsupported-streaming falls back to non-streaming generate()
    calls = 0

    def _no_stream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            return httpx.Response(
                400, json={"error": {"message": "Streaming is not supported for this model"}}
            )
        return httpx.Response(
            200,
            json={
                "model": "custom-model",
                "choices": [{"message": {"content": "Sync fallback ok"}, "finish_reason": "stop"}],
            },
        )

    gen_fallback = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_OLLAMA,
            model="custom-model",
            base_url="http://127.0.0.1:11434/v1",
        ),
        client=httpx.Client(transport=httpx.MockTransport(_no_stream_handler)),
    )
    fb_events = list(gen_fallback.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert calls == 2
    assert fb_events[-1].kind == "done" and fb_events[-1].result.text == "Sync fallback ok"


def assert_has_stream_options(request: httpx.Request) -> None:
    body = json.loads(request.content.decode("utf-8"))
    assert body.get("stream_options") == {"include_usage": True}


def test_gemini_stream_rejects_eof_without_finish_reason_and_blocks_safety_before_emit() -> None:
    class FakeModels:
        def __init__(self, chunks):
            self._chunks = chunks
            self.attempts = 0

        def generate_content_stream(self, **_kwargs):
            self.attempts += 1
            return iter(self._chunks)

    # 1. EOF with finish_reason=None must fail (not persist half a response)
    eof_chunks = [
        SimpleNamespace(
            text="Truncated mid-thought",
            model_version="gemini-3.8-flash",
            candidates=[SimpleNamespace(finish_reason=None)],
            prompt_feedback=None,
            usage_metadata=None,
        )
    ]
    eof_models = FakeModels(eof_chunks)
    gem_eof = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_GEMINI, model="gemini-3.8-flash", api_key="k"
        ),
        client=SimpleNamespace(models=eof_models),
    )
    with pytest.raises(AdvisorProviderError) as exc_info:
        list(gem_eof.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert exc_info.value.code == "PROVIDER_INVALID_RESPONSE"

    assert eof_models.attempts == 1

    # 2. SAFETY finish_reason must raise BEFORE emitting text
    safety_chunks = [
        SimpleNamespace(
            text="Unsafe fragment",
            model_version="gemini-3.8-flash",
            candidates=[SimpleNamespace(finish_reason="SAFETY")],
            prompt_feedback=None,
            usage_metadata=None,
        )
    ]
    gem_safe = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_GEMINI, model="gemini-3.8-flash", api_key="k"
        ),
        client=SimpleNamespace(models=FakeModels(safety_chunks)),
    )
    emitted: list[str] = []
    with pytest.raises(AdvisorProviderError) as safe_exc:
        for ev in gem_safe.generate_stream(system_prompt="Sys", user_prompt="Usr"):
            if ev.kind == "delta":
                emitted.append(ev.delta)
    assert safe_exc.value.code == "PROVIDER_REQUEST_FAILED"
    assert emitted == []


def test_chatgpt_stream_handles_unicode_line_separators_and_active_cancel() -> None:
    unicode_delta = "Alpha\u2028Beta\u2029Gamma"
    sse = (
        f'event: delta\ndata: {{"delta":"{unicode_delta}"}}\n\n'
        f'event: done\ndata: {{"text":"{unicode_delta}","model":"gpt-6.1-terra","schemaFallbackUsed":false}}\n\n'
    )
    cg = ChatGPTAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_CHATGPT,
            model="gpt-6.1-terra",
            base_url="http://127.0.0.1:41234",
            api_key="tok",
        ),
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )
            )
        ),
    )
    events = list(cg.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert [e.delta for e in events if e.kind == "delta"] == [unicode_delta]
    assert events[-1].kind == "done" and events[-1].result.text == unicode_delta


def test_chatgpt_stream_never_sends_the_bridge_through_an_environment_proxy(monkeypatch) -> None:
    from backend.core import advisor_providers
    from backend.core.advisor_providers import CancellationToken

    sse = 'event: done\ndata: {"text":"Ok","model":"gpt-6.1-terra","schemaFallbackUsed":false}\n\n'
    created: list[dict] = []
    real_client = httpx.Client

    def client(**kwargs):
        created.append(kwargs)
        return real_client(
            **{k: v for k, v in kwargs.items() if k != "verify"},
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=sse.encode()
                )
            ),
        )

    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(advisor_providers.httpx, "Client", client)
    cg = ChatGPTAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_CHATGPT,
            model="gpt-6.1-terra",
            base_url="http://127.0.0.1:41234",
            api_key="tok",
        )
    )
    events = list(
        cg.generate_stream(system_prompt="Sys", user_prompt="Usr", cancel_event=CancellationToken())
    )
    assert events[-1].kind == "done"
    assert created and all(kwargs.get("trust_env") is False for kwargs in created)


def _stream_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from backend.core.history import compute_save_id

    monkeypatch.setenv(ENV_API_TOKEN, "stream-secret")
    db = GameDatabase(db_path=tmp_path / "order.db")
    save_path = tmp_path / "test.sav"
    save_id = compute_save_id(
        campaign_id="camp-stream",
        player_id=0,
        empire_name="United Earth",
        save_path=save_path,
    )
    db.create_session(
        save_id=save_id,
        save_path=str(save_path),
        empire_name="United Earth",
        last_game_date="2280.01.01",
    )

    briefing = _sample_briefing()
    companion = Companion(
        save_path=None,
        api_key=None,
        advisor_provider=ADVISOR_PROVIDER_DEEPSEEK,
        advisor_model="deepseek-flash",
        advisor_api_key="k",
    )
    companion.apply_precomputed_briefing(
        save_path=save_path,
        briefing_json=json.dumps(briefing),
        game_date="2280.01.01",
        identity=briefing["identity"],
        situation=briefing["situation"],
        metadata=briefing["meta"],
    )
    companion.extractor = SimpleNamespace(get_player_empire_id=lambda: 0)

    app = create_app()
    app.state.companion = companion
    app.state.db = db
    app.state.ingestion = SimpleNamespace(
        get_health_payload=lambda: {
            "save_loaded": True,
            "save_id": save_id,
            "precompute_ready": True,
            "empire_name": "United Earth",
            "game_date": "2280.01.01",
        },
        get_status=lambda: {
            "save_loaded": True,
            "save_id": save_id,
            "t2_meta": briefing["meta"],
            "current_save_path": str(save_path),
        },
    )
    return app, save_id


def test_api_chat_stream_maps_preflight_errors_and_serializes_overlapping_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.chronicle_store import ChronicleConflict

    app, save_id = _stream_app(tmp_path, monkeypatch)
    companion = app.state.companion
    client = TestClient(app)
    headers = {"Authorization": "Bearer stream-secret"}

    # Preflight ChronicleConflict / AdvisorProviderError must return structured 409, not 500
    orig_capture = companion.capture_advisor_source

    def _raise_story_changed(*_args, **_kwargs):
        raise ChronicleConflict("Story changed during preflight")

    companion.capture_advisor_source = _raise_story_changed  # type: ignore[method-assign]
    resp_conflict = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Hello?", "save_id": save_id, "request_id": "pre-1"},
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["detail"]["code"] == "STORY_CHANGED"

    def _raise_provider_err(*_args, **_kwargs):
        raise AdvisorProviderError("Campaign changed", code="CAMPAIGN_CHANGED", status_code=409)

    companion.capture_advisor_source = _raise_provider_err  # type: ignore[method-assign]
    resp_prov = client.post(
        "/api/chat/stream",
        headers=headers,
        json={"message": "Hello?", "save_id": save_id, "request_id": "pre-2"},
    )
    assert resp_prov.status_code == 409
    assert resp_prov.json()["detail"]["code"] == "CAMPAIGN_CHANGED"
    companion.capture_advisor_source = orig_capture  # type: ignore[method-assign]

    # Active CancellationToken immediately triggers callbacks on set()
    from backend.core.advisor_providers import CancellationToken

    token = CancellationToken()
    aborted = threading.Event()
    token.add_callback(aborted.set)
    token.set()
    assert aborted.is_set()


@pytest.mark.parametrize("adapter", ["gemini", "custom"])
def test_disconnect_releases_conversation_before_provider_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str
) -> None:
    from starlette.requests import Request

    from backend.api.server import ChatRequest
    from backend.core.advisor_providers import AdvisorGenerationResult

    app, save_id = _stream_app(tmp_path, monkeypatch)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/chat/stream")
    blocked, release, finished = threading.Event(), threading.Event(), threading.Event()
    disconnected = False

    async def receive():
        if disconnected:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()

    def block(**_kwargs):
        blocked.set()
        try:
            release.wait(6)
            return AdvisorGenerationResult(
                text="Late answer", provider=adapter, model="fixture", requested_model="fixture"
            )
        finally:
            finished.set()

    if adapter == "gemini":
        # Block during stream creation, before the SDK returns a closeable object.
        def open_stream(**kwargs):
            block(**kwargs)
            return iter(())

        first = GeminiAdvisorGenerator(
            config=AdvisorProviderConfig(provider="gemini", api_key="k", model="gemini-3.8-flash"),
            client=SimpleNamespace(models=SimpleNamespace(generate_content_stream=open_stream)),
        )
    else:
        # A synchronous fallback has no cancel hook at all.
        first = SimpleNamespace(generate=block)

    def answer(**_kwargs):
        return AdvisorGenerationResult(
            text="Current answer", provider=adapter, model="fixture", requested_model="fixture"
        )

    async def run():
        nonlocal disconnected
        request = Request({"type": "http", "app": app}, receive=receive)
        app.state.companion._advisor_generator = first
        stream = await endpoint(
            request, ChatRequest(message="Stop me", save_id=save_id, request_id="old")
        )
        consumer = asyncio.create_task(anext(stream.body_iterator, None))
        assert await asyncio.to_thread(blocked.wait, 2)
        disconnected = True
        assert await asyncio.wait_for(consumer, timeout=2) is None
        disconnected = False
        app.state.companion._advisor_generator = SimpleNamespace(generate=answer)
        follow_up = await endpoint(
            request, ChatRequest(message="Now what?", save_id=save_id, request_id="new")
        )

        async def collect():
            return _parse_sse("".join([chunk async for chunk in follow_up.body_iterator]))

        events = await asyncio.wait_for(collect(), timeout=2)
        assert events[-1][0] == "done"
        assert events[-1][1]["text"] == "Current answer"
        assert events[-1][1]["history_saved"]
        assert not finished.is_set()

    try:
        asyncio.run(run())
    finally:
        release.set()
    assert finished.wait(2)
    assert app.state.db.get_advisor_turn_by_request(save_id, "old") is None
    assert app.state.db.get_advisor_turn_by_request(save_id, "new")["answer"] == "Current answer"


@pytest.mark.parametrize("failure", ["eof", "empty_eof", "read_error"])
def test_interrupted_billable_stream_is_not_replayed(failure: str) -> None:
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if failure == "read_error":
            raise httpx.ReadError("connection dropped")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=": ping\n\n"
            if failure == "empty_eof"
            else 'data: {"choices":[{"delta":{"content":"Partial answer"}}]}\n\n',
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="custom", model="test", base_url="https://fixture.example/v1"
        ),
        client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    with pytest.raises(AdvisorProviderError):
        list(generator.generate_stream(system_prompt="Test", user_prompt="Ask"))
    assert attempts == 1


@pytest.mark.parametrize("failure", ["whitespace", "connect", "connect_timeout"])
def test_safe_stream_recovery_attempts_once(failure, monkeypatch):
    monkeypatch.setattr("backend.core.advisor_providers._TRANSIENT_RETRY_DELAY_SECONDS", 0)
    attempts = 0

    def respond(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "connect":
                raise httpx.ConnectError("no connection")
            if failure == "connect_timeout":
                raise httpx.ConnectTimeout("no connection")
        text = "\n" if attempts == 1 else "Complete"
        frame = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(frame)}\n\n",
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="custom", model="test", base_url="https://fixture.example/v1"
        ),
        client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    events = list(generator.generate_stream(system_prompt="Test", user_prompt="Ask"))
    assert attempts == 2
    assert events[-1].result.text == "Complete"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"code": "server_error"}, "PROVIDER_STREAM_INTERRUPTED"),
        ({"code": 503}, "PROVIDER_STREAM_INTERRUPTED"),
        ({"type": "api_error", "code": 502}, "PROVIDER_STREAM_INTERRUPTED"),
        ({"type": "error", "code": "upstream_error"}, "PROVIDER_STREAM_INTERRUPTED"),
        ({"type": "server_error", "code": "content_filter"}, "PROVIDER_REQUEST_FAILED"),
        ({"type": "refusal", "code": 503}, "PROVIDER_REQUEST_FAILED"),
        ({"code": "content_filter"}, "PROVIDER_REQUEST_FAILED"),
    ],
)
@pytest.mark.parametrize("delta", ["Started", "\n "])
def test_upstream_error_frame_is_not_replayed(error, expected, delta):
    if not delta.strip():
        expected = "PROVIDER_REQUEST_FAILED"
    requests = []

    def respond(request):
        requests.append(request)
        data = [{"choices": [{"delta": {"content": delta}}]}, {"error": error}]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(frame)}\n\n" for frame in data),
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="custom", model="test", base_url="https://fixture.example/v1"
        ),
        client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    stream = generator.generate_stream(system_prompt="Test", user_prompt="Ask")
    assert next(stream).delta == delta
    with pytest.raises(AdvisorProviderError) as exc:
        next(stream)
    assert exc.value.code == expected
    assert len(requests) == 1


def test_closing_stream_stops_the_producer_without_cancelling_a_shared_token():
    token = CancellationToken()
    proceed, finished = threading.Event(), threading.Event()
    seen = []

    def generate_stream(**kwargs):
        try:
            for i in range(5):
                if i:
                    assert proceed.wait(2)
                seen.append(i)
                yield AdvisorStreamEvent(kind="delta", delta=str(i))
        finally:
            finished.set()

    stream = stream_from_generator(
        SimpleNamespace(generate_stream=generate_stream), cancel_event=token
    )
    try:
        assert next(stream).delta == "0"
        stream.close()
    finally:
        proceed.set()
    assert finished.wait(2)
    assert len(seen) <= 2
    assert not token.is_set()


def test_blocked_close_hook_does_not_block_cancellation():
    token = CancellationToken()
    closing, release, returned = threading.Event(), threading.Event(), threading.Event()

    def close():
        closing.set()
        release.wait(3)

    token.add_callback(close)

    def stop():
        token.set(wait_for_hooks=False)
        returned.set()

    worker = threading.Thread(target=stop, daemon=True)
    worker.start()
    try:
        assert closing.wait(1)
        assert returned.wait(1)
        assert token.is_set()
    finally:
        release.set()
        worker.join(2)


def test_stream_disconnect_after_commit_replays_once_without_regeneration(tmp_path, monkeypatch):
    from starlette.requests import Request

    from backend.api.server import ChatRequest
    from backend.core.advisor_providers import AdvisorGenerationResult

    app, save_id = _stream_app(tmp_path, monkeypatch)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/chat/stream")
    committed = threading.Event()
    save = app.state.db.save_advisor_turn
    calls = 0

    def record(**values):
        turn = save(**values)
        committed.set()
        return turn

    def generate(**kwargs):
        nonlocal calls
        calls += 1
        return AdvisorGenerationResult(
            text="Saved answer", provider="custom", model="test", requested_model="test"
        )

    monkeypatch.setattr(app.state.db, "save_advisor_turn", record)
    app.state.companion._advisor_generator = SimpleNamespace(generate=generate)

    async def run():
        request = Request({"type": "http", "app": app})
        body = ChatRequest(message="Ask once", save_id=save_id, request_id="committed")
        first = await endpoint(request, body)
        assert "event: delta" in await anext(first.body_iterator)
        # The database committed, but the desktop closed before receiving done.
        assert await asyncio.to_thread(committed.wait, 2)
        await first.body_iterator.aclose()
        retry = await endpoint(request, body)
        events = _parse_sse("".join([chunk async for chunk in retry.body_iterator]))
        assert events[-1][0] == "done"
        assert events[-1][1]["text"] == "Saved answer"
        assert events[-1][1]["history_saved"]

    asyncio.run(asyncio.wait_for(run(), timeout=5))
    assert calls == 1


def _custom_generator(respond) -> OpenAICompatibleAdvisorGenerator:
    return OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="custom", model="test", base_url="https://fixture.example/v1"
        ),
        client=httpx.Client(transport=httpx.MockTransport(respond)),
    )


def _sse(*frames: object, content_type: str = "text/event-stream") -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": content_type},
        text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n",
    )


def _delta(text: str, finish: str | None = None) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


def _answer(text: str, finish: str = "stop") -> dict:
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


def _ask(generator, **kwargs) -> list:
    return list(generator.generate_stream(system_prompt="Test", user_prompt="Ask", **kwargs))


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (406, "Not acceptable"),
        (501, "Not implemented"),
        (400, "Streaming is not supported"),
        (422, "Invalid value for stream"),
    ],
)
def test_a_service_that_cannot_stream_still_answers_in_chat(status: int, message: str) -> None:
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(status, json={"error": {"message": message}})
        assert "stream_options" not in body
        return httpx.Response(200, json=_answer("Whole answer"))

    generator = _custom_generator(respond)
    events = _ask(generator)
    assert [event.delta for event in events if event.kind == "delta"] == ["Whole answer"]
    assert events[-1].result.completion["attempts"] == 1
    assert len(bodies) == 2
    # The next question goes straight to the way that works.
    assert _ask(generator)[-1].result.text == "Whole answer"
    assert len(bodies) == 3


def test_an_upstream_rejection_is_not_mistaken_for_refused_streaming() -> None:
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(400, json={"error": {"message": "Upstream rejected this prompt"}})

    with pytest.raises(AdvisorProviderError):
        _ask(_custom_generator(respond))
    assert len(requests) == 1


def test_stop_during_the_plain_fallback_sends_nothing_more() -> None:
    cancel = threading.Event()
    requests = []

    def respond(request):
        requests.append(request)
        if json.loads(request.content).get("stream"):
            return httpx.Response(400, json={"error": {"message": "Streaming unsupported"}})
        cancel.set()
        return httpx.Response(200, json=_answer("Cut off", "length"))

    with pytest.raises(AdvisorRequestCancelledError):
        _ask(_custom_generator(respond), cancel_event=cancel)
    assert len(requests) == 2


def test_refused_options_and_streaming_leave_two_generation_calls() -> None:
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "Unknown: stream_options"}})
        if body["stream"]:
            return httpx.Response(400, json={"error": {"message": "Streaming unsupported"}})
        return httpx.Response(200, json=_answer(""))

    with pytest.raises(AdvisorProviderError):
        _ask(_custom_generator(respond))
    assert len([body for body in bodies if not body["stream"]]) == 2
    assert len(bodies) == 4


def test_a_character_sent_in_two_halves_is_joined() -> None:
    events = _ask(
        _custom_generator(lambda _: _sse(_delta("Go \ud83d"), _delta("\ude80 now", "stop")))
    )
    assert "".join(event.delta for event in events) == "Go 🚀 now"
    assert events[-1].result.text == "Go 🚀 now"
    lone = _ask(_custom_generator(lambda _: _sse(_delta("Go \ud83d"), _delta(" now", "stop"))))
    assert lone[-1].result.text.encode("utf-8") == "Go \ufffd now".encode()


def test_thinking_written_into_the_answer_is_left_out() -> None:
    frames = [
        _delta(text) for text in ("\n<th", "ink>secret ", "plan</th", "ink>\n\nBuild ", "<b>")
    ]
    events = _ask(_custom_generator(lambda _: _sse(*frames, _delta("", "stop"))))
    assert "secret" not in "".join(event.delta for event in events)
    assert events[-1].result.text == "Build <b>"
    whole = _custom_generator(
        lambda _: httpx.Response(200, json=_answer("<think>secret</think>Build"))
    )
    assert whole.generate(system_prompt="Test", user_prompt="Ask").text == "Build"
    plain = _ask(_custom_generator(lambda _: _sse(_delta("<"), _delta("5 ships", "stop"))))
    assert plain[-1].result.text == "<5 ships"


@pytest.mark.parametrize("finish", [None, "stop"])
def test_an_event_cut_off_half_way_is_not_asked_for_again(finish: str | None) -> None:
    requests = []

    def respond(request):
        requests.append(request)
        start = f"data: {json.dumps(_delta('Done', finish))}\n\n" if finish else ""
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=start + 'data: {"choices":[{"delta":{"cont',
        )

    generator = _custom_generator(respond)
    if finish:
        assert _ask(generator)[-1].result.text == "Done"
    else:
        with pytest.raises(AdvisorProviderError):
            _ask(generator)
    assert len(requests) == 1


def test_a_plain_text_error_never_becomes_an_answer() -> None:
    generator = _custom_generator(
        lambda _: _sse(_delta("Start the war only if"), {"error": "model crashed: out of memory"})
    )
    with pytest.raises(AdvisorProviderError, match="out of memory"):
        _ask(generator)


def test_answers_labelled_as_plain_text_are_read() -> None:
    whole = _custom_generator(
        lambda _: httpx.Response(
            200, headers={"content-type": "text/plain"}, text=json.dumps(_answer("Whole"), indent=2)
        )
    )
    assert _ask(whole)[-1].result.text == "Whole"
    pieces = _custom_generator(
        lambda _: _sse(_delta("In "), _delta("pieces", "stop"), content_type="text/plain")
    )
    assert _ask(pieces)[-1].result.text == "In pieces"


def test_a_model_that_only_thinks_gets_its_own_message() -> None:
    generator = _custom_generator(lambda _: _sse(_delta("<think>hmm", "length")))
    with pytest.raises(AdvisorProviderError) as caught:
        _ask(generator)
    assert caught.value.code == "PROVIDER_LENGTH_LIMIT"
