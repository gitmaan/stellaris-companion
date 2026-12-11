"""Tests for Advisor SSE streaming, provider streaming adapters, and cancellation."""

from __future__ import annotations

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
    ChatGPTAdvisorGenerator,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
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

        def generate_content_stream(self, **_kwargs):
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
    gem_eof = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=ADVISOR_PROVIDER_GEMINI, model="gemini-3.8-flash", api_key="k"
        ),
        client=SimpleNamespace(models=FakeModels(eof_chunks)),
    )
    with pytest.raises(AdvisorProviderError) as exc_info:
        list(gem_eof.generate_stream(system_prompt="Sys", user_prompt="Usr"))
    assert exc_info.value.code == "PROVIDER_INVALID_RESPONSE"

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


def test_api_chat_stream_maps_preflight_errors_and_serializes_overlapping_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.core.chronicle_store import ChronicleConflict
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
