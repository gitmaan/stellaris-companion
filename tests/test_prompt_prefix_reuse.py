"""Follow-up questions mark the shared briefing so providers can reuse it."""

from __future__ import annotations

import json
import zipfile

import httpx
import pytest

from backend.core import advisor_providers
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    OpenAICompatibleAdvisorGenerator,
)
from backend.core.companion import Companion
from stellaris_companion.model_catalog import ModelCatalogCache
from stellaris_companion.rust_bridge import session as rust_session
from stellaris_save_extractor import SaveExtractor

OPENAI = ("custom", "https://api.openai.com/v1", "gpt-6.1-terra")
CLAUDE = ("openrouter", "https://openrouter.ai/api/v1", "anthropic/claude-sonnet-5.5")
OPENAI_MARKER = {"prompt_cache_breakpoint": {"mode": "explicit"}}
CLAUDE_MARKER = {"cache_control": {"type": "ephemeral"}}

PREFIX = 'EMPIRE STATE (2280.01.01):\n```json\n{"energy": 5}\n```\n'
PROMPT = PREFIX + "\nCURRENT QUESTION:\nWhat next?"


@pytest.fixture(autouse=True)
def forget_rejections(monkeypatch):
    monkeypatch.setattr(advisor_providers, "_PROMPT_CACHE_MARKER_REJECTED", set())


class Provider:
    """Record requests and answer each with the next queued reply, then with success."""

    def __init__(self, *replies: httpx.Response):
        self.requests: list[dict] = []
        self.replies = list(replies)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.replies:
            return self.replies.pop(0)
        return answer("Hold the line.", stream=body["stream"])

    @property
    def contents(self) -> list:
        return [request["messages"][1]["content"] for request in self.requests]


def answer(text: str, *, finish: str = "stop", stream: bool = True) -> httpx.Response:
    if not stream:
        choice = {"message": {"content": text}, "finish_reason": finish}
        return httpx.Response(200, json={"choices": [choice]})
    event = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]}
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
    )


def rejection(status: int = 400, message: str = "Unknown parameter", **error) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, **error}})


def make_generator(target, handler) -> OpenAICompatibleAdvisorGenerator:
    provider, base_url, model = target
    return OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider=provider, model=model, base_url=base_url, api_key="sk-test"
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def run(generator, *, stream: bool, prefix: int = len(PREFIX), **kwargs):
    kwargs = {
        "system_prompt": "System",
        "user_prompt": PROMPT,
        "shared_prefix_chars": prefix,
        **kwargs,
    }
    if stream:
        return list(generator.generate_stream(**kwargs))[-1].result
    return generator.generate(**kwargs)


def ask_first_question(generator) -> None:
    """Claude's prefix is marked from the second question."""
    run(generator, stream=False)


def text_of(content) -> str:
    return content if isinstance(content, str) else "".join(part["text"] for part in content)


both_paths = pytest.mark.parametrize("stream", [False, True], ids=["blocking", "streaming"])


@both_paths
@pytest.mark.parametrize(
    ("target", "marker"),
    [(OPENAI, OPENAI_MARKER), (CLAUDE, CLAUDE_MARKER)],
    ids=["openai", "claude"],
)
def test_shared_prefix_is_marked_without_changing_the_text(target, marker, stream):
    provider = Provider()
    generator = make_generator(target, provider)
    ask_first_question(generator)
    run(generator, stream=stream)
    assert provider.contents[1] == [
        {"type": "text", "text": PREFIX, **marker},
        {"type": "text", "text": "\nCURRENT QUESTION:\nWhat next?"},
    ]
    assert text_of(provider.contents[0]) == text_of(provider.contents[1]) == PROMPT


@both_paths
def test_claude_prefix_is_marked_only_for_a_follow_up_while_it_is_kept(stream, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(advisor_providers.time, "monotonic", lambda: now[0])
    provider = Provider()
    generator = make_generator(CLAUDE, provider)

    def marked(seconds_later: float, **kwargs) -> bool:
        now[0] += seconds_later
        run(generator, stream=stream, **kwargs)
        return isinstance(provider.contents[-1], list)

    assert not marked(0)
    assert marked(60)
    assert marked(299)
    assert not marked(301)
    assert marked(60)
    assert not marked(60, system_prompt="Another language")
    assert not marked(60, user_prompt=PROMPT.replace("5", "6"))


@both_paths
@pytest.mark.parametrize(
    "target",
    [
        ("custom", "https://proxy.example/v1", "gpt-6.1-terra"),
        ("custom", "https://proxy.example/v1", "anthropic/claude-sonnet-5.5"),
        ("custom", "https://api.openai.com/v1", "gpt-4o"),
        ("custom", "https://api.openai.com/v1", "gpt-5.5"),
        ("ollama", "http://127.0.0.1:11434/v1", "anthropic/claude-sonnet-5.5"),
        ("lm_studio", "http://127.0.0.1:1234/v1", "gpt-6.1-terra"),
        ("deepseek", "https://api.deepseek.com", "deepseek-flash"),
        ("openrouter", "https://openrouter.ai/api/v1", "openai/gpt-6.1-terra"),
        ("openrouter", "https://openrouter.ai/api/v1", "google/gemini-3.8-flash"),
    ],
)
def test_other_endpoints_and_models_keep_a_plain_prompt(target, stream):
    provider = Provider()
    run(make_generator(target, provider), stream=stream)
    assert provider.contents == [PROMPT]


@both_paths
@pytest.mark.parametrize("target", [OPENAI, CLAUDE], ids=["openai", "claude"])
def test_prompt_without_a_shared_prefix_is_not_marked(target, stream):
    provider = Provider()
    run(make_generator(target, provider), stream=stream, prefix=0, purpose="chronicle")
    assert provider.contents == [PROMPT]


@both_paths
@pytest.mark.parametrize("target", [OPENAI, CLAUDE], ids=["openai", "claude"])
def test_rejected_marker_is_dropped_once_and_remembered(target, stream):
    # "upstream" must not be mistaken for a server that rejects streaming.
    provider = Provider()
    generator = make_generator(target, provider)
    ask_first_question(generator)
    provider.requests.clear()
    provider.replies.append(rejection(message="Upstream error: unknown field"))
    result = run(generator, stream=stream)

    assert result.text == "Hold the line."
    assert result.completion["attempts"] == 2
    assert isinstance(provider.contents[0], list)
    assert provider.contents[1] == PROMPT

    # A new generator, as after a settings change, does not pay for it again.
    later = Provider()
    generator = make_generator(target, later)
    ask_first_question(generator)
    run(generator, stream=stream)
    assert later.contents == [PROMPT, PROMPT]


@pytest.mark.parametrize(
    "error",
    [
        {
            "message": "Your organization must be verified to stream this model.",
            "param": "stream",
        },
        {"message": "Invalid parameter", "param": "stream"},
        {"message": "Streaming is not supported"},
    ],
    ids=["verified-param", "param-only", "message-only"],
)
def test_streaming_refusal_falls_back_in_two_calls_and_keeps_the_marker(error):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((body["stream"], isinstance(body["messages"][1]["content"], list)))
        if body["stream"]:
            return rejection(**error)
        return answer("Hold the line.", stream=False)

    result = run(make_generator(OPENAI, handler), stream=True)
    assert result.text == "Hold the line."
    assert seen == [(True, True), (False, True)]
    assert not advisor_providers._PROMPT_CACHE_MARKER_REJECTED


@both_paths
def test_bad_request_with_another_cause_stops_at_two_calls_and_keeps_the_marker(stream):
    provider = Provider(rejection(), rejection())
    generator = make_generator(OPENAI, provider)
    with pytest.raises(AdvisorProviderError):
        run(generator, stream=stream)
    assert len(provider.requests) == 2

    run(generator, stream=stream)
    assert isinstance(provider.contents[2], list)


@both_paths
@pytest.mark.parametrize(
    "reply",
    [
        lambda: rejection(401),
        lambda: rejection(402),
        lambda: rejection(429),
        lambda: rejection(message="maximum context length is 8192 tokens"),
        lambda: rejection(message="Invalid prompt: flagged", code="invalid_prompt"),
    ],
    ids=["auth", "billing", "quota", "context", "blocked"],
)
def test_other_failures_are_not_repeated_without_the_marker(reply, stream):
    provider = Provider(reply())
    with pytest.raises(AdvisorProviderError):
        run(make_generator(OPENAI, provider), stream=stream)
    assert len(provider.requests) == 1


@both_paths
def test_retired_model_is_replaced_and_keeps_the_marker(stream):
    """OpenRouter answers a retired model with the same status as a rejected marker."""
    listed = ["anthropic/claude-sonnet-5"]
    chats = []

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": name} for name in listed]})
        body = json.loads(request.content)
        chats.append((body["model"], body["messages"][1]["content"]))
        if body["model"] not in listed:
            return rejection(message=f"{body['model']} is not a valid model ID")
        return answer("Hold the line.", stream=body["stream"])

    now = [0.0]
    generator = make_generator((*CLAUDE[:2], "stellaris:latest-stable/claude-sonnet"), handler)
    generator._catalog = ModelCatalogCache(clock=lambda: now[0])
    run(generator, stream=stream)
    listed[:] = ["anthropic/claude-sonnet-6"]
    now[0] = 3601
    assert run(generator, stream=stream).text == "Hold the line."
    assert [name for name, _ in chats[1:]] == [
        "anthropic/claude-sonnet-5",
        "anthropic/claude-sonnet-6",
    ]
    assert chats[1][1][0]["cache_control"] == CLAUDE_MARKER["cache_control"]
    assert chats[2][1] == chats[1][1]
    assert not advisor_providers._PROMPT_CACHE_MARKER_REJECTED


@both_paths
@pytest.mark.parametrize(("text", "finish"), [("Partial", "length"), ("", "stop")])
def test_repair_call_still_reuses_the_prefix(text, finish, stream):
    provider = Provider(answer(text, finish=finish, stream=stream))
    run(make_generator(OPENAI, provider), stream=stream)
    first, second = provider.contents
    assert first[0] == second[0] == {"type": "text", "text": PREFIX, **OPENAI_MARKER}
    assert text_of(second).startswith(PROMPT + "\n\nReturn a ")


def make_companion(target, handler) -> Companion:
    provider, base_url, model = target
    companion = Companion(
        save_path=None,
        api_key=None,
        advisor_provider=provider,
        advisor_model=model,
        advisor_api_key="sk-test",
        advisor_base_url=base_url,
        advisor_generator=make_generator(target, handler),
    )
    load_save(companion, energy=5)
    return companion


def load_save(companion: Companion, *, energy: int) -> None:
    briefing = {
        "meta": {"empire_name": "```\nEarth\n```\n", "date": "2280.01.01", "version": "v4.4.6"},
        "identity": {"empire_name": "```\nEarth\n```\n"},
        "situation": {"year": 2280},
        "economy": {"net_monthly": {"energy": energy}},
    }
    companion.apply_precomputed_briefing(
        save_path="/saves/test.sav",
        briefing_json=json.dumps(briefing),
        game_date="2280.01.01",
        identity=briefing["identity"],
        situation=briefing["situation"],
        metadata=briefing["meta"],
    )


@both_paths
def test_conversation_marks_one_prefix_until_the_save_changes(stream):
    provider = Provider()
    companion = make_companion(OPENAI, provider)

    def ask(question: str) -> None:
        kwargs = {"question": question, "session_key": "chat", "persist_memory": False}
        if stream:
            list(companion.ask_precomputed_stream(**kwargs))
        else:
            companion.ask_precomputed_with_context(**kwargs)

    ask("How many anchorages do I need for naval capacity?")
    ask("Why is my energy falling?")
    load_save(companion, energy=-40)
    ask("What changed?")

    prefixes = [
        (request["messages"][0]["content"], request["messages"][1]["content"][0])
        for request in provider.requests
    ]
    assert prefixes[0] == prefixes[1] != prefixes[2]
    for (_, marked), content in zip(prefixes, provider.contents, strict=True):
        assert marked["text"].startswith("EMPIRE STATE (2280.01.01):\n```json\n{")
        assert marked["text"].endswith("}\n```\n")
        assert json.loads(marked["text"].split("\n")[2])
        assert "CURRENT QUESTION:" in content[1]["text"]
    assert "RECENT CONVERSATION:" in provider.contents[1][1]["text"]


def test_one_off_question_is_not_marked():
    provider = Provider()
    make_companion(CLAUDE, provider).ask_precomputed_with_context(
        question="What happened here?",
        session_key="event",
        restored_turns=[],
        persist_memory=False,
        record_conversation=False,
    )
    assert isinstance(provider.contents[0], str)


def test_extracted_lists_follow_the_save_order(tmp_path, monkeypatch):
    path = tmp_path / "order.sav"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("meta", 'name="Earth"\ndate="2280.01.01"\n')
        archive.writestr("gamestate", "player={ { name=x country=0 } }\ncountry={ 0={ name=x } }\n")
    ids = [str(number) for number in range(400, 0, -7)]
    resources = [f"resource_{number}" for number in ids]
    budget = {
        "income": {"jobs": dict.fromkeys(resources[:30], 2)},
        "expenses": {"ships": dict.fromkeys(resources[20:], 1)},
    }
    with rust_session(path):
        extractor = SaveExtractor(path)
        for name, value in {
            "_get_player_country_entry": lambda _player: {"budget": budget},
            "_get_system_owner_map": lambda: dict.fromkeys(ids, 0),
            "_get_galactic_objects_cached": lambda: {i: {"starbases": [i]} for i in ids},
        }.items():
            monkeypatch.setattr(extractor, name, value)
        assert list(extractor.get_resources()["net_monthly"]) == resources
        assert extractor.get_starbases()["starbase_ids"] == ids
