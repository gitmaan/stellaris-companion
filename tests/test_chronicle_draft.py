"""Text shown while a Chronicle is written: display only, and never a different result."""

from __future__ import annotations

import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient
from google import genai
from google.genai import types
from pydantic import BaseModel

import backend.core.advisor_providers as providers
from backend.api import server
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    ChatGPTAdvisorGenerator,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
)
from backend.core.chronicle import ChapterOutput, ChronicleGenerator, CurrentEraOutput
from backend.core.chronicle_draft import ChronicleDraft, open_draft, partial_story, read_draft
from backend.core.database import GameDatabase
from backend.core.model_routing import GEMINI_FLASH_MODEL, clear_model_state

SAVE = "draft-save"
HEADERS = {"Authorization": "Bearer test-token"}
STORY = {
    "title": 'The "Long" Night',
    "epigraph": "Ein Stern erlischt – 星が消える",
    "sections": [
        {"type": "prose", "text": 'Line one\nC:\\ark, "title": 🚀 done', "attribution": ""},
        {"type": "quote", "text": "We endured 🌌", "attribution": "Admiral Ōe"},
    ],
    "summary": "Not shown.",
}


@pytest.fixture(autouse=True)
def fast_and_clean(monkeypatch):
    monkeypatch.setattr(providers, "_TRANSIENT_RETRY_DELAY_SECONDS", 0)
    clear_model_state()
    yield
    clear_model_state()


@pytest.mark.parametrize("ensure_ascii", [True, False])
@pytest.mark.parametrize("prefix", ["", "```json\n"])
def test_every_prefix_of_a_chapter_reads_as_a_prefix_of_its_text(ensure_ascii, prefix):
    raw = prefix + json.dumps(STORY, ensure_ascii=ensure_ascii)
    for end in range(len(raw) + 1):
        partial = partial_story(raw[:end])
        json.dumps(partial, ensure_ascii=False).encode("utf-8")
        assert STORY["title"].startswith(partial["title"])
        assert STORY["epigraph"].startswith(partial["epigraph"])
        for section, final in zip(partial["sections"], STORY["sections"], strict=False):
            assert section["type"] == final["type"]
            assert final["text"].startswith(section["text"])
            assert final["attribution"].startswith(section["attribution"])
    assert partial_story(raw) == {key: STORY[key] for key in ("title", "epigraph", "sections")}


@pytest.mark.parametrize("raw", ["", "null", '"text": "x"', "}}{{{[", '{"sections": "x"}', "\\"])
def test_unexpected_output_never_breaks_a_draft(raw):
    assert partial_story(raw)["sections"] == []


def compatible(handle):
    return OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="custom", model="m", base_url="http://127.0.0.1:1234/v1"
        ),
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )


class Chunks(httpx.SyncByteStream):
    """Send an SSE body in small byte pieces, optionally dropping the connection."""

    def __init__(self, body, *, size=7, cut=False):
        self.body, self.size, self.cut = body, size, cut

    def __iter__(self):
        for start in range(0, len(self.body), self.size):
            yield self.body[start : start + self.size]
        if self.cut:
            raise httpx.RemoteProtocolError("peer closed connection")


USAGE = {
    "prompt_tokens": 90,
    "completion_tokens": 40,
    "completion_tokens_details": {"reasoning_tokens": 5},
}


def completion(streamed, *, text=None, finish="stop", refusal=None, cut=False, silent_end=False):
    text = json.dumps(STORY) if text is None else text
    if not streamed:
        if cut or silent_end:
            raise httpx.RemoteProtocolError("peer closed connection")
        message = {"content": text, "refusal": refusal}
        choice = {"message": message, "finish_reason": finish}
        return httpx.Response(200, json={"model": "real", "choices": [choice], "usage": USAGE})
    if cut or silent_end:
        text = text[: len(text) // 2]
    deltas = [{"content": character} for character in text]
    if refusal:
        deltas.append({"refusal": refusal})
    events = [{"model": "real", "choices": [{"delta": d, "finish_reason": None}]} for d in deltas]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    if not cut and not silent_end:
        last = {"model": "real", "choices": [{"delta": {}, "finish_reason": finish}]}
        body += f"data: {json.dumps(last)}\n\n"
        body += f"data: {json.dumps({'choices': [], 'usage': USAGE})}\n\ndata: [DONE]\n\n"
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=Chunks(body.encode(), cut=cut),
    )


def outcome(generator, on_text, schema=ChapterOutput):
    """Everything a caller can observe about one generation."""
    try:
        result = generator.generate(
            system_prompt="S",
            user_prompt="U",
            purpose="chronicle",
            response_schema=schema,
            **({"on_text": on_text} if on_text else {}),
        )
    except AdvisorProviderError as exc:
        return exc.code, exc.status_code, str(exc), exc.diagnostics
    return result


ANSWERS = {
    "complete": [{}],
    "unknown finish": [{"finish": None}],
    "length then complete": [{"finish": "length"}, {}],
    "length twice": [{"finish": "length"}, {"finish": "length"}],
    "malformed then complete": [{"text": '{"title": "x'}, {}],
    "empty then complete": [{"text": ""}, {}],
    "refused": [{"refusal": "No."}],
    "filtered": [{"finish": "content_filter"}],
    "overloaded then complete": [{"finish": "aborted"}, {}],
    "unsupported finish": [{"finish": "tool_calls"}],
    "cut then complete": [{"cut": True}, {}],
    "cut twice": [{"cut": True}, {"cut": True}],
    "ends without finishing": [{"silent_end": True}, {}],
    "429": [429],
    "503 then complete": [503, {}],
    "503 twice": [503, 503],
    "401": [401],
    "context limit": [400],
}


@pytest.mark.parametrize("name", ANSWERS)
def test_streamed_completions_are_judged_like_plain_ones(name):
    def run(on_text):
        bodies = []

        def handle(request):
            body = json.loads(request.content)
            answer = ANSWERS[name][len(bodies)]
            streamed = body.pop("stream")
            options = body.pop("stream_options", None)
            assert streamed is (on_text is not None)
            assert options == ({"include_usage": True} if streamed else None)
            bodies.append(body)
            if isinstance(answer, int):
                error = {"message": "maximum context length" if answer == 400 else "busy"}
                return httpx.Response(answer, json={"error": error})
            return completion(streamed, **answer)

        return outcome(compatible(handle), on_text), bodies

    draft = ChronicleDraft()
    draft.begin(1, "2200.01.01", "2205.01.01")
    plain, streamed = run(None), run(draft.write)
    assert streamed == plain
    assert len(plain[1]) == len(ANSWERS[name])
    if hasattr(plain[0], "text"):
        assert draft.read()[0]["sections"] == STORY["sections"]


def test_an_error_inside_the_stream_counts_as_its_status():
    calls = []

    def handle(_request):
        calls.append(1)
        body = b'data: {"error": {"code": 402, "message": "No credit"}}\n\n'
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Chunks(body)
        )

    assert outcome(compatible(handle), lambda _piece: None)[0] == "PROVIDER_BILLING_FAILED"
    assert len(calls) == 1


def test_emoji_split_over_two_events_is_joined():
    def handle(_request):
        text = json.dumps({"sections": [{"type": "prose", "text": "@"}]})
        before, after = text.split("@")
        pieces = [before, "\ud83d", "\ude80", after]
        choices = [{"choices": [{"delta": {"content": piece}}]} for piece in pieces]
        choices.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in choices).encode()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Chunks(body)
        )

    result = outcome(compatible(handle), lambda _piece: None, CurrentEraOutput)
    assert json.loads(result.text)["sections"][0]["text"] == "🚀"


@pytest.mark.parametrize("status", [400, 406, 501])
def test_server_that_refuses_streaming_is_asked_once_and_remembered(status):
    bodies = []

    def handle(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["stream"]:
            return httpx.Response(status, json={"error": {"message": "Unsupported request"}})
        return completion(False)

    generator = compatible(handle)
    pieces = []
    for _ in range(2):
        result = outcome(generator, pieces.append)
        assert result.schema_fallback_used is False
        assert result.completion["attempts"] == 1
    assert [body["stream"] for body in bodies] == [True, False, False]
    assert all(body["response_format"]["type"] == "json_schema" for body in bodies)
    assert [piece for piece in pieces if piece] == []


@pytest.mark.parametrize("refused", ["schema", "one request"])
def test_a_refusal_for_another_reason_does_not_end_live_text(refused):
    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append(body)
        if "response_format" in body and (
            refused == "schema" or "refuse me" in body["messages"][1]["content"]
        ):
            return httpx.Response(400, json={"error": {"message": "Invalid response_format"}})
        return completion(body.get("stream", False))

    generator = compatible(handle)
    if refused == "one request":
        generator.generate(
            system_prompt="S",
            user_prompt="refuse me",
            purpose="chronicle",
            response_schema=ChapterOutput,
            on_text=lambda _piece: None,
        )
    pieces = []
    assert outcome(generator, pieces.append).text == json.dumps(STORY)
    assert "".join(filter(None, pieces)) == json.dumps(STORY)
    assert calls[-1]["stream"] is True


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ({"code": "rate_limit_exceeded"}, 429),
        ({"code": "insufficient_quota"}, 429),
        ({"code": None, "type": "invalid_request_error"}, 400),
    ],
)
def test_a_named_error_inside_the_stream_is_judged_like_a_plain_one(error, status):
    payload = {"error": {"message": "Refused", **error}}

    def run(on_text):
        calls = []

        def handle(_request):
            calls.append(1)
            if on_text is None:
                return httpx.Response(status, json=payload)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=Chunks(f"data: {json.dumps(payload)}\n\n".encode()),
            )

        code, http_status, message, _ = outcome(compatible(handle), on_text)
        return code, http_status, message, len(calls)

    assert run(lambda _piece: None) == run(None)


def test_server_that_ignores_streaming_needs_no_second_call():
    calls = []

    def handle(_request):
        calls.append(1)
        return completion(False)

    assert outcome(compatible(handle), lambda _piece: None).text == json.dumps(STORY)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "content_type",
    ["text/plain; charset=utf-8", "application/octet-stream", None],
)
@pytest.mark.parametrize("prefix", ["", "event: message\n", ": keep-alive\n\n"])
def test_mislabelled_event_stream_is_still_streamed(content_type, prefix):
    calls = []
    pieces = []

    def handle(request):
        body = json.loads(request.content)
        calls.append((body["stream"], request.headers.get("accept")))
        payload = prefix.encode() + completion(body["stream"]).read()
        headers = {"content-type": content_type} if content_type is not None else {}
        return httpx.Response(200, headers=headers, stream=Chunks(payload))

    result = outcome(compatible(handle), pieces.append)
    assert result.text == json.dumps(STORY)
    assert "".join(filter(None, pieces)) == json.dumps(STORY)
    assert calls == [(True, "text/event-stream")]


@pytest.mark.parametrize("content_type", ["text/plain", None])
def test_unlabelled_json_response_is_accepted_without_retry(content_type):
    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append(body["stream"])
        response = completion(False)
        if content_type is not None:
            response.headers["content-type"] = content_type
        else:
            del response.headers["content-type"]
        return response

    assert outcome(compatible(handle), lambda _piece: None).text == json.dumps(STORY)
    assert calls == [True]


@pytest.mark.parametrize("status", [400, 422])
def test_stream_options_refused_once_and_remembered(status):
    seen = []
    pieces = []

    def handle(request):
        body = json.loads(request.content)
        seen.append((body["stream"], "stream_options" in body, request.headers.get("accept")))
        if "stream_options" in body:
            return httpx.Response(
                status, json={"error": {"message": "Unknown field stream_options"}}
            )
        return completion(body["stream"])

    generator = compatible(handle)
    for _ in range(2):
        result = outcome(generator, pieces.append)
        assert result.text == json.dumps(STORY)
        assert result.completion["attempts"] == 1
    assert [entry[:2] for entry in seen] == [(True, True), (True, False), (True, False)]
    assert {entry[2] for entry in seen} == {"text/event-stream"}
    assert generator.supports_live_text is True
    assert "".join(filter(None, pieces)) == json.dumps(STORY) * 2


@pytest.mark.parametrize(
    "error",
    [
        {"type": "invalid_request_error", "message": "Refused inside stream"},
        {"code": 422, "message": "Unknown field stream_options"},
    ],
)
def test_error_inside_accepted_stream_does_not_trigger_second_call(error):
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        body = f"data: {json.dumps({'error': error})}\n\n".encode()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks(body),
        )

    generator = compatible(handle)
    with pytest.raises(AdvisorProviderError):
        generator.generate(
            system_prompt="S",
            user_prompt="U",
            purpose="chronicle",
            response_schema=ChapterOutput,
            allow_schema_fallback=False,
            on_text=lambda _piece: None,
        )
    assert len(calls) == 1
    assert generator.supports_live_text is True
    assert generator._sends_stream_options is True


def gemini(handle):
    client = genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            httpx_client=httpx.Client(transport=httpx.MockTransport(handle))
        ),
    )
    return GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(provider="gemini", model="unused", api_key="k"), client=client
    )


def gemini_models():
    names = [GEMINI_FLASH_MODEL, providers.GEMINI_FLASH_LITE_MODEL]
    models = [
        {"name": f"models/{name}", "supportedGenerationMethods": ["generateContent"]}
        for name in names
    ]
    return httpx.Response(200, json={"models": models})


def gemini_payload(text, finish=None):
    candidate = {"content": {"role": "model", "parts": [{"text": text}]}, "index": 0}
    if finish:
        candidate["finishReason"] = finish
    usage = {"promptTokenCount": 9, "candidatesTokenCount": 4, "thoughtsTokenCount": 2}
    return {"candidates": [candidate], "modelVersion": "real", "usageMetadata": usage}


@pytest.mark.parametrize(
    "answers",
    [
        ["STOP"],
        ["MAX_TOKENS", "STOP"],
        ["SAFETY"],
        ["BLOCKED"],
        ["CUT"],
        [429, "STOP"],
        [503],
    ],
    ids=str,
)
def test_streamed_gemini_answers_are_judged_like_plain_ones(answers):
    def run(on_text):
        clear_model_state()
        bodies = []

        def handle(request):
            if request.method == "GET":
                return gemini_models()
            streamed = ":streamGenerateContent" in str(request.url)
            assert streamed is (on_text is not None)
            answer = answers[len(bodies)]
            bodies.append((request.url.path.split(":")[0], json.loads(request.content)))
            if isinstance(answer, int):
                status = "RESOURCE_EXHAUSTED" if answer == 429 else "UNAVAILABLE"
                error = {"code": answer, "message": "Quota exceeded", "status": status}
                return httpx.Response(answer, json={"error": error})
            if answer == "BLOCKED":
                chunks = [{"promptFeedback": {"blockReason": "SAFETY"}}]
            elif not streamed:
                if answer == "CUT":
                    raise httpx.RemoteProtocolError("peer closed connection")
                chunks = [gemini_payload(json.dumps(STORY), answer)]
            else:
                text = json.dumps(STORY)
                parts = [text[start : start + 9] for start in range(0, len(text), 9)]
                chunks = [gemini_payload(part) for part in parts]
                chunks.append(gemini_payload("", answer))
            if not streamed:
                return httpx.Response(200, json=chunks[0])
            if answer == "CUT":
                chunks = chunks[:5]
            body = "".join(f"data: {json.dumps(chunk)}\r\n\r\n" for chunk in chunks)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=Chunks(body.encode(), cut=answer == "CUT"),
            )

        return outcome(gemini(handle), on_text), bodies

    draft = ChronicleDraft()
    draft.begin(1, None, None)
    plain, streamed = run(None), run(draft.write)
    assert streamed == plain
    assert len(plain[1]) == len(answers)
    if hasattr(plain[0], "text"):
        assert draft.read()[0]["sections"] == STORY["sections"]


def test_gemini_endpoint_without_streaming_is_remembered():
    clear_model_state()
    paths = []

    def handle(request):
        if request.method == "GET":
            return gemini_models()
        paths.append(request.url.path.split(":")[-1])
        if paths[-1] == "streamGenerateContent":
            error = {"code": 404, "message": "Not found", "status": "NOT_FOUND"}
            return httpx.Response(404, json={"error": error})
        return httpx.Response(200, json=gemini_payload(json.dumps(STORY), "STOP"))

    generator = gemini(handle)
    for _ in range(2):
        assert outcome(generator, lambda _piece: None).text == json.dumps(STORY)
    assert paths == ["streamGenerateContent", "generateContent", "generateContent"]


@pytest.mark.parametrize("answer", ["done", "error", "cut", "missing"])
def test_streamed_chatgpt_answers_are_judged_like_plain_ones(answer):
    done = {"text": json.dumps(STORY), "model": "gpt", "schemaFallbackUsed": False}
    failure = {"code": "CHATGPT_LIMIT", "error": "Limit", "status": 429}

    def run(on_text):
        bodies = []

        def handle(request):
            streamed = request.url.path == "/generate-stream"
            if streamed and answer == "missing":
                return httpx.Response(404, json={"error": "Not found"})
            bodies.append(json.loads(request.content))
            if not streamed:
                if answer == "cut":
                    raise httpx.RemoteProtocolError("peer closed connection")
                if answer == "error":
                    return httpx.Response(429, json=failure)
                return httpx.Response(200, json=done)
            events = [("delta", {"delta": character}) for character in done["text"]]
            if answer != "cut":
                events.append((answer, done if answer == "done" else failure))
            body = "".join(f"event: {k}\ndata: {json.dumps(v)}\n\n" for k, v in events)
            return httpx.Response(200, stream=Chunks(body.encode()))

        generator = ChatGPTAdvisorGenerator(
            config=AdvisorProviderConfig(
                provider="chatgpt", model="gpt", base_url="http://127.0.0.1:4", api_key="t"
            ),
            client=httpx.Client(transport=httpx.MockTransport(handle)),
        )
        return outcome(generator, on_text), bodies

    draft = ChronicleDraft()
    draft.begin(1, None, None)
    assert run(draft.write) == run(None)
    assert bool(draft.read()) is (answer != "missing")


class LiveProvider:
    """Write each answer in two halves and look at the reader's view between them."""

    supports_live_text = True

    def __init__(self, look=lambda number: None, fail_on=None):
        self.look, self.fail_on, self.calls = look, fail_on, 0

    def generate(self, *, response_schema: type[BaseModel], on_text=None, **_kwargs):
        self.calls += 1
        value = {**STORY, "title": f"Title {self.calls}"}
        if response_schema is CurrentEraOutput:
            value = {"sections": STORY["sections"]}
        text = json.dumps(value)
        if on_text:
            on_text(None)
            on_text(text[: len(text) // 2])
        self.look(self.calls)
        if self.calls == self.fail_on:
            raise AdvisorProviderError("Later", code="PROVIDER_UNAVAILABLE", status_code=503)
        if on_text:
            on_text(text[len(text) // 2 :])
        return providers.AdvisorGenerationResult(
            text=text, model="m", requested_model="m", provider="custom"
        )


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    """A campaign with two chapters and a current era to write, behind the real API."""
    db = GameDatabase(tmp_path / "draft.db")
    session = db.get_or_create_active_session(
        save_id=SAVE, empire_name="Union", last_game_date="2200.01.01"
    )
    for index, date in enumerate(
        ("2200.01.01", "2205.01.01", "2220.01.01", "2235.01.01", "2239.01.01")
    ):
        briefing = json.dumps({"meta": {"date": date}, "identity": {"empire_name": "Union"}})
        _, ident = db.insert_snapshot_if_new(
            session_id=session,
            game_date=date,
            save_hash=date,
            military_power=1,
            colony_count=1,
            wars_count=0,
            energy_net=1,
            alloys_net=1,
            full_briefing_json=briefing,
            event_state_json="{}",
        )
        db.insert_events(
            session_id=session,
            captured_at=float(index),
            game_date=date,
            events=[
                {
                    "event_type": "tech_completed",
                    "summary": f"Discovery {index}",
                    "data": {"to_snapshot_id": ident},
                }
            ],
        )
    monkeypatch.setenv(server.ENV_API_TOKEN, "test-token")
    app = server.create_app()
    app.state.db = db
    with TestClient(app) as client:

        def read():
            return client.get(f"/api/playthroughs/{SAVE}/chronicle", headers=HEADERS).json()

        def write(provider, chapter=None):
            monkeypatch.setattr(
                server, "_shared_chronicle_provider_generator", lambda _request: provider
            )
            if chapter is None:
                return client.post("/api/chronicle", json={"session_id": session}, headers=HEADERS)
            body = {
                "session_id": session,
                "chapter_number": chapter,
                "confirm": True,
                "expected_revision": read()["chronicle_revision"],
            }
            return client.post("/api/chronicle/regenerate-chapter", json=body, headers=HEADERS)

        yield db, read, write
    db.close()


def shape(archive):
    return (
        [chapter["number"] for chapter in archive["chapters"]],
        [draft["number"] for draft in archive["drafts"]],
    )


def test_drafts_are_visible_only_while_they_are_written(campaign):
    db, read, write = campaign
    seen = []
    response = write(LiveProvider(lambda _number: seen.append(read())))
    assert response.status_code == 200
    assert [shape(archive) for archive in seen] == [([], [1]), ([1], [2]), ([1, 2], [None])]
    first, last = seen[0]["drafts"][0], seen[2]["drafts"][0]
    assert first["title"] == "Title 1" and first["sections"][0]["text"].startswith("Line one")
    finished = response.json()
    assert (first["start_date"], first["end_date"]) == (
        finished["chapters"][0]["start_date"],
        finished["chapters"][0]["end_date"],
    )
    assert last["end_date"] == finished["current_era"]["coverage_date"]
    assert "drafts" not in finished
    assert read()["drafts"] == []
    assert "draft" not in "".join(map(str, db.get_cached_chronicle_for_save(SAVE)))


def test_live_text_changes_neither_the_story_nor_the_calls(campaign, tmp_path):
    db, read, write = campaign
    plain_db = GameDatabase(tmp_path / "plain.db")
    db._conn.backup(plain_db._conn)
    plain, live = LiveProvider(), LiveProvider()
    session = plain_db.get_or_create_active_session(
        save_id=SAVE, empire_name="Union", last_game_date="2239.01.01"
    )
    expected = ChronicleGenerator(plain_db, provider_generator=plain).generate_chronicle(session)
    actual = write(live).json()
    plain_db.close()

    def prose(archive):
        return [
            (part["narrative"], part["sections"], part.get("title"))
            for part in (*archive["chapters"], archive["current_era"])
        ]

    assert prose(actual) == prose(expected)
    assert actual.keys() == expected.keys()
    assert live.calls == plain.calls == 3


def test_failure_drops_the_draft_and_keeps_saved_chapters(campaign):
    _, read, write = campaign
    seen = []
    provider = LiveProvider(lambda _number: seen.append(shape(read())), fail_on=2)
    assert write(provider).status_code == 503
    assert seen[-1] == ([1], [2])
    assert shape(read()) == ([1], [])


def test_after_a_reset_unsaved_chapters_stay_readable_until_all_are_done(campaign):
    db, read, write = campaign
    assert write(LiveProvider()).status_code == 200
    db.reset_chronicle(SAVE)
    seen = []
    provider = LiveProvider(lambda _number: seen.append(shape(read())))
    result = write(provider)
    assert result.status_code == 200
    assert seen == [([], [1]), ([], [1, 2]), ([], [1, 2, None])]
    assert shape(read()) == ([1, 2], [])


def test_drafts_belong_to_one_save_and_language_and_one_writer(campaign):
    _, read, write = campaign
    blocked = []

    def look(number):
        if number == 1:
            assert read_draft(SAVE, "de") == [] and read_draft("other", "en") == []
            blocked.append(write(LiveProvider()).status_code)
            assert shape(read()) == ([], [1])

    assert write(LiveProvider(look)).status_code == 200
    assert blocked == [409]


def test_provider_without_live_text_is_called_as_before(campaign):
    _, read, write = campaign
    seen = []

    class Plain(LiveProvider):
        supports_live_text = False

        def generate(self, **kwargs):
            assert "on_text" not in kwargs
            return super().generate(**kwargs)

    assert write(Plain(lambda _number: seen.append(shape(read())))).status_code == 200
    assert seen == [([], []), ([1], []), ([1, 2], [])]


def test_reading_while_text_arrives_is_safe():
    with open_draft(SAVE, "en") as draft:
        draft.begin(1, None, None)
        text = json.dumps({"sections": [{"type": "prose", "text": "word " * 4000}]})
        writer = threading.Thread(target=lambda: [draft.write(piece) for piece in text])
        writer.start()
        lengths = []
        while writer.is_alive():
            lengths.append(sum(len(p["sections"][0]["text"]) for p in read_draft(SAVE, "en")))
        writer.join()
        assert lengths == sorted(lengths)
    assert read_draft(SAVE, "en") == []


@pytest.mark.parametrize("fails", [False, True])
def test_a_rewritten_chapter_is_shown_beside_the_saved_one_until_it_is_done(campaign, fails):
    db, read, write = campaign
    write(LiveProvider())
    before = read()
    seen = []
    provider = LiveProvider(lambda _number: seen.append(read()), fail_on=1 if fails else None)
    response = write(provider, chapter=1)

    assert [(draft["number"], draft["rewrite"]) for draft in seen[0]["drafts"]] == [(1, True)]
    assert seen[0]["chapters"] == before["chapters"]
    after = read()
    assert after["drafts"] == []
    assert "rewrite" not in "".join(map(str, db.get_cached_chronicle_for_save(SAVE)))
    if fails:
        assert response.status_code == 503
        assert after["chapters"] == before["chapters"]
    else:
        assert response.status_code == 200
        assert after["chapters"][0]["title"] == "Title 1"
