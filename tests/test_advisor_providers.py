"""Tests for Advisor provider normalization and compatible generation."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel

from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    GeminiAdvisorGenerator,
    OpenAICompatibleAdvisorGenerator,
    generation_output_limits,
    normalize_advisor_provider,
    normalize_base_url,
)
from backend.core.companion import Companion


class StructuredProbe(BaseModel):
    status: str


class StructuredDetail(BaseModel):
    note: str = ""


class NestedStructuredProbe(BaseModel):
    status: str
    detail: StructuredDetail


def test_companion_starts_without_ai_credentials(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("STELLARIS_ADVISOR_API_KEY", raising=False)
    monkeypatch.delenv("STELLARIS_ADVISOR_MODEL", raising=False)

    companion = Companion(save_path=None, auto_precompute=False)

    assert companion.get_advisor_provider() == "gemini"
    assert companion.is_advisor_configured() is False


def test_provider_config_uses_ollama_preset(monkeypatch):
    monkeypatch.setenv("STELLARIS_ADVISOR_PROVIDER", "ollama")
    monkeypatch.setenv("STELLARIS_ADVISOR_MODEL", "test-model:latest")

    config = AdvisorProviderConfig.from_environment()

    assert config.provider == "ollama"
    assert config.base_url == "http://127.0.0.1:11434/v1"
    assert config.model == "test-model:latest"
    assert config.is_configured is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("LM Studio", "lm_studio"),
        ("lmstudio", "lm_studio"),
        ("open-router", "openrouter"),
        ("DeepSeek", "deepseek"),
        ("deep-seek", "deepseek"),
        ("deep_seek", "deepseek"),
        ("deep seek", "deepseek"),
        ("unknown", "gemini"),
    ],
)
def test_normalize_advisor_provider(raw, expected):
    assert normalize_advisor_provider(raw) == expected


def test_provider_config_uses_deepseek_preset_and_pins_base_url(monkeypatch):
    monkeypatch.setenv("STELLARIS_ADVISOR_PROVIDER", "deepseek")
    monkeypatch.setenv("STELLARIS_ADVISOR_MODEL", "deepseek-flash")
    monkeypatch.setenv("STELLARIS_ADVISOR_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("STELLARIS_ADVISOR_BASE_URL", "https://proxy.example/v1")

    config = AdvisorProviderConfig.from_environment(base_url="http://127.0.0.1:9999/v1")

    assert config.provider == "deepseek"
    assert config.display_name == "DeepSeek"
    assert config.base_url == "https://api.deepseek.com"
    assert config.model == "deepseek-flash"
    assert config.api_key == "sk-deepseek-test"
    assert config.is_configured is True


def test_deepseek_requires_api_key():
    config = AdvisorProviderConfig(
        provider="deepseek",
        model="deepseek-flash",
        base_url="https://api.deepseek.com",
    )
    assert config.is_configured is False
    generator = OpenAICompatibleAdvisorGenerator(config=config)

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(system_prompt="system", user_prompt="user")

    assert exc_info.value.code == "ADVISOR_PROVIDER_NOT_CONFIGURED"


def test_normalize_base_url_removes_endpoint_suffix():
    assert (
        normalize_base_url("http://localhost:1234/v1/chat/completions")
        == "http://localhost:1234/v1"
    )


def test_normalize_base_url_allows_private_network_http():
    assert normalize_base_url("http://192.168.1.50:1234/v1") == ("http://192.168.1.50:1234/v1")


def test_normalize_base_url_requires_https_for_public_hosts():
    with pytest.raises(ValueError, match="must use HTTPS"):
        normalize_base_url("http://models.example.com/v1")


def test_compatible_generator_sends_common_chat_contract():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("Authorization")
        captured["openrouter_title"] = request.headers.get("X-OpenRouter-Title")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "provider/answer-model",
                "choices": [{"message": {"content": "Build more alloy foundries."}}],
            },
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/request-model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    generator = OpenAICompatibleAdvisorGenerator(config=config, client=client)

    result = generator.generate(
        system_prompt="System instructions",
        user_prompt="Game briefing",
    )

    assert result.text == "Build more alloy foundries."
    assert result.model == "provider/answer-model"
    assert result.requested_model == "provider/request-model"
    assert captured["path"] == "/api/v1/chat/completions"
    assert captured["authorization"] == "Bearer secret-key"
    assert captured["openrouter_title"] == "Stellaris Companion"
    assert captured["body"] == {
        "model": "provider/request-model",
        "messages": [
            {"role": "system", "content": "System instructions"},
            {"role": "user", "content": "Game briefing"},
        ],
        "temperature": 1.0,
        "max_tokens": 4096,
        "stream": False,
    }


def test_compatible_generator_reuses_and_closes_its_connection_pool(monkeypatch):
    clients = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            self.call_count = 0
            clients.append(self)

        def post(self, url, **kwargs):
            del url, kwargs
            self.call_count += 1
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Ready."}}]},
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr("backend.core.advisor_providers.httpx.Client", FakeClient)
    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="ollama",
            model="local-model",
            base_url="http://127.0.0.1:11434/v1",
        )
    )

    generator.generate(system_prompt="system", user_prompt="first")
    generator.generate(system_prompt="system", user_prompt="second")

    assert len(clients) == 1
    assert clients[0].call_count == 2
    assert clients[0].closed is False

    generator.close()

    assert clients[0].closed is True


def test_compatible_generator_reports_auth_failure_without_exposing_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": "Invalid token very-secret-key"}},
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="very-secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(system_prompt="system", user_prompt="user")

    assert exc_info.value.code == "PROVIDER_AUTH_FAILED"
    assert "Invalid token" in str(exc_info.value)
    assert "[redacted]" in str(exc_info.value)
    assert "very-secret-key" not in str(exc_info.value)


def test_compatible_generator_reports_context_limit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 8192 tokens."}},
        )

    config = AdvisorProviderConfig(
        provider="ollama",
        model="small-context-model",
        base_url="http://127.0.0.1:11434/v1",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(system_prompt="system", user_prompt="large briefing")

    assert exc_info.value.code == "PROVIDER_CONTEXT_LIMIT"
    assert exc_info.value.status_code == 400
    assert "context window" in str(exc_info.value)


def test_compatible_generator_requests_structured_output():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "provider/structured-model",
                "choices": [{"message": {"content": '{"status":"CHRONICLE_READY"}'}}],
            },
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/structured-model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        response_schema=StructuredProbe,
        schema_name="chronicle probe",
        purpose="chronicle",
    )

    assert StructuredProbe.model_validate_json(result.text).status == "CHRONICLE_READY"
    assert result.provider == "openrouter"
    assert captured["body"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "chronicle_probe",
            "strict": True,
            "schema": {
                **StructuredProbe.model_json_schema(),
                "additionalProperties": False,
                "required": ["status"],
            },
        },
    }
    assert captured["body"]["provider"] == {"require_parameters": True}
    assert "temperature" not in captured["body"]
    assert "Return only one JSON object" in captured["body"]["messages"][1]["content"]


def test_compatible_generator_normalizes_nested_strict_schema():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"status":"ok","detail":{"note":""}}'}}]},
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        response_schema=NestedStructuredProbe,
    )

    schema = captured["body"]["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["status", "detail"]
    assert schema["$defs"]["StructuredDetail"]["additionalProperties"] is False
    assert schema["$defs"]["StructuredDetail"]["required"] == ["note"]
    assert "default" not in schema["$defs"]["StructuredDetail"]["properties"]["note"]


def test_compatible_generator_retries_without_schema_parameter():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "response_format is not supported"}},
            )
        return httpx.Response(
            200,
            json={
                "model": "local/model",
                "choices": [{"message": {"content": '{"status":"CHRONICLE_READY"}'}}],
            },
        )

    config = AdvisorProviderConfig(
        provider="ollama",
        model="local/model",
        base_url="http://127.0.0.1:11434/v1",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        response_schema=StructuredProbe,
    )

    assert StructuredProbe.model_validate_json(result.text).status == "CHRONICLE_READY"
    assert len(requests) == 2
    assert result.schema_fallback_used is True
    assert "response_format" in requests[0]
    assert "response_format" not in requests[1]
    assert "Return only one JSON object" in requests[1]["messages"][1]["content"]


def test_openrouter_retries_when_no_route_supports_schema():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                503,
                json={
                    "error": {
                        "message": "No available model provider meets your routing requirements"
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "provider/model",
                "choices": [{"message": {"content": '{"status":"CHRONICLE_READY"}'}}],
            },
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        response_schema=StructuredProbe,
    )

    assert StructuredProbe.model_validate_json(result.text).status == "CHRONICLE_READY"
    assert len(requests) == 2
    assert result.schema_fallback_used is True
    assert "response_format" in requests[0]
    assert requests[0]["provider"] == {"require_parameters": True}
    assert "response_format" not in requests[1]
    assert "provider" not in requests[1]


def test_openrouter_retries_route_specific_404_without_schema():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                404,
                json={"error": {"message": "No endpoints can handle requested parameters"}},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"status":"ok"}'}}]},
        )

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        response_schema=StructuredProbe,
    )

    assert len(requests) == 2
    assert result.schema_fallback_used is True
    assert "response_format" not in requests[1]


def test_openrouter_does_not_retry_generic_model_not_found():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(404, json={"error": {"message": "Model not found"}})

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="missing/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(
            system_prompt="Return a probe.",
            user_prompt="Check Chronicle support.",
            response_schema=StructuredProbe,
        )

    assert exc_info.value.code == "PROVIDER_MODEL_NOT_FOUND"
    assert len(requests) == 1


def test_compatible_generator_can_disable_schema_fallback_for_request_budget():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            400,
            json={"error": {"message": "response_format is not supported"}},
        )

    config = AdvisorProviderConfig(
        provider="ollama",
        model="local/model",
        base_url="http://127.0.0.1:11434/v1",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError):
        generator.generate(
            system_prompt="Return a probe.",
            user_prompt="Check Chronicle support.",
            response_schema=StructuredProbe,
            allow_schema_fallback=False,
        )

    assert len(requests) == 1


def test_compatible_generator_reports_billing_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})

    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        api_key="secret-key",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(system_prompt="system", user_prompt="user")

    assert exc_info.value.code == "PROVIDER_BILLING_FAILED"


def test_openrouter_requires_api_key():
    config = AdvisorProviderConfig(
        provider="openrouter",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
    )
    generator = OpenAICompatibleAdvisorGenerator(config=config)

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(system_prompt="system", user_prompt="user")

    assert exc_info.value.code == "ADVISOR_PROVIDER_NOT_CONFIGURED"


def test_gemini_billing_failure_is_not_retried_or_reported_as_rate_limit():
    class FailingModels:
        def __init__(self):
            self.calls = 0

        def generate_content(self, **kwargs):
            self.calls += 1
            raise RuntimeError("No available credits for this billing account")

    models = FailingModels()
    config = AdvisorProviderConfig(
        provider="gemini",
        model="gemini-3.8-flash",
        api_key="test-key",
    )
    generator = GeminiAdvisorGenerator(
        config=config,
        client=SimpleNamespace(models=models),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(
            system_prompt="system",
            user_prompt="user",
            model_routing_mode="quality_first",
        )

    assert exc_info.value.code == "PROVIDER_BILLING_FAILED"
    assert models.calls == 1


def test_gemini_generator_accepts_chronicle_schema():
    class CapturingModels:
        def __init__(self):
            self.request = None

        def generate_content(self, **kwargs):
            self.request = kwargs
            return SimpleNamespace(text='{"status":"CHRONICLE_READY"}')

    models = CapturingModels()
    config = AdvisorProviderConfig(
        provider="gemini",
        model="gemini-test-model",
        api_key="test-key",
    )
    generator = GeminiAdvisorGenerator(
        config=config,
        client=SimpleNamespace(models=models),
    )

    result = generator.generate(
        system_prompt="Return a probe.",
        user_prompt="Check Chronicle support.",
        model="gemini-test-model",
        purpose="chronicle",
        response_schema=StructuredProbe,
    )

    assert StructuredProbe.model_validate_json(result.text).status == "CHRONICLE_READY"
    assert result.provider == "gemini"
    assert models.request is not None
    assert models.request["model"] == "gemini-test-model"
    assert models.request["config"].response_schema is StructuredProbe


@pytest.mark.parametrize(
    ("error", "expected_code"),
    [
        (RuntimeError("404 NOT_FOUND: model is not found"), "PROVIDER_MODEL_NOT_FOUND"),
        (RuntimeError("API key not valid"), "PROVIDER_AUTH_FAILED"),
        (httpx.ConnectError("Connection refused"), "PROVIDER_UNAVAILABLE"),
        (httpx.ReadTimeout("Timed out"), "PROVIDER_TIMEOUT"),
    ],
)
def test_gemini_default_reports_actionable_errors(error, expected_code):
    attempts = []

    def fail(**kwargs):
        attempts.append(kwargs["model"])
        raise error

    generator = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(provider="gemini", model="unused", api_key="test-key"),
        client=SimpleNamespace(models=SimpleNamespace(generate_content=fail)),
    )
    with pytest.raises(AdvisorProviderError) as result:
        generator.generate(system_prompt="system", user_prompt="user")
    assert result.value.code == expected_code
    assert attempts == ["gemini-3.8-flash"]


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("deepseek", "https://api.deepseek.com"),
        ("custom", "https://api.deepseek.com"),
        ("custom", "https://api.deepseek.com/v1"),
        ("custom", "https://api.deepseek.com/beta"),
    ],
)
@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"])
def test_official_deepseek_uses_json_object_and_reasoning_effort(provider, base_url, model):
    requests: list[tuple[httpx.Headers, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.headers, body))
        content = '{"status":"CHRONICLE_READY"}' if "response_format" in body else "Build alloys."
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            },
        )

    config = AdvisorProviderConfig(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key="sk-deepseek-secret",
    )
    generator = OpenAICompatibleAdvisorGenerator(
        config=config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    advisor_result = generator.generate(
        system_prompt="Advisor system",
        user_prompt="Advisor prompt",
        purpose="advisor",
    )
    chronicle_result = generator.generate(
        system_prompt="Chronicle system",
        user_prompt="Chronicle prompt",
        purpose="chronicle",
        response_schema=StructuredProbe,
    )

    assert advisor_result.text == "Build alloys."
    assert chronicle_result.schema_fallback_used is False
    assert StructuredProbe.model_validate_json(chronicle_result.text).status == "CHRONICLE_READY"
    assert len(requests) == 2

    advisor_headers, advisor_body = requests[0]
    assert advisor_headers.get("Authorization") == "Bearer sk-deepseek-secret"
    assert advisor_headers.get("X-OpenRouter-Title") is None
    assert advisor_body["reasoning_effort"] == "low"
    assert advisor_body["max_tokens"] == 8192
    assert "max_completion_tokens" not in advisor_body
    assert "temperature" not in advisor_body
    assert "response_format" not in advisor_body

    _, chronicle_body = requests[1]
    assert chronicle_body["reasoning_effort"] == "none"
    assert chronicle_body["max_tokens"] == 8192
    assert "max_completion_tokens" not in chronicle_body
    assert "temperature" not in chronicle_body
    assert chronicle_body["response_format"] == {"type": "json_object"}
    assert "provider" not in chronicle_body
    assert "JSON" in chronicle_body["messages"][1]["content"]


def test_official_deepseek_non_thinking_and_legacy_models_keep_temperature():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Ready."}, "finish_reason": "stop"}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    flash_gen = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
        ),
        client=client,
    )
    flash_gen.generate(
        system_prompt="system",
        user_prompt="user",
        purpose="chronicle",
        temperature=0.7,
    )

    chat_gen = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-chat",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
        ),
        client=client,
    )
    chat_gen.generate(
        system_prompt="system", user_prompt="user", purpose="advisor", temperature=0.8
    )

    assert requests[0]["reasoning_effort"] == "none"
    assert requests[0]["temperature"] == 0.7
    assert "reasoning_effort" not in requests[1]
    assert requests[1]["temperature"] == 0.8
    assert requests[1]["max_tokens"] == 8192


@pytest.mark.parametrize("status_code", [400, 422])
def test_deepseek_json_object_falls_back_when_rejected(status_code):
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                status_code,
                json={"error": {"message": "response_format is not supported"}},
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": '{"status":"ok"}'}, "finish_reason": "stop"}],
            },
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Return JSON.",
        user_prompt="Check Chronicle.",
        purpose="chronicle",
        response_schema=StructuredProbe,
    )

    assert result.schema_fallback_used is True
    assert len(requests) == 2
    assert requests[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in requests[1]
    assert requests[1]["reasoning_effort"] == "none"
    assert requests[1]["max_tokens"] == 8192


@pytest.mark.parametrize(
    ("status_code", "expected_code", "expected_attempts"),
    [
        (401, "PROVIDER_AUTH_FAILED", 1),
        (402, "PROVIDER_BILLING_FAILED", 1),
        (500, "PROVIDER_UNAVAILABLE", 2),
        (502, "PROVIDER_UNAVAILABLE", 2),
        (503, "PROVIDER_UNAVAILABLE", 2),
    ],
)
def test_deepseek_http_errors_map_cleanly(status_code, expected_code, expected_attempts):
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            status_code,
            json={"error": {"message": "Failure for sk-deepseek-secret"}},
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
            api_key="sk-deepseek-secret",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(
            system_prompt="Return JSON.",
            user_prompt="Check Chronicle.",
            purpose="chronicle",
            response_schema=StructuredProbe,
        )

    assert exc_info.value.code == expected_code
    assert len(requests) == expected_attempts
    assert "sk-deepseek-secret" not in str(exc_info.value)


@pytest.mark.parametrize("finish_reason", ["insufficient_system_resource", "aborted"])
def test_deepseek_overload_and_aborted_finish_reasons_map_to_unavailable(finish_reason):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": ""}, "finish_reason": finish_reason}],
            },
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(
            system_prompt="Be concise.",
            user_prompt="Summarize fleet.",
            purpose="advisor",
        )

    assert exc_info.value.code == "PROVIDER_UNAVAILABLE"
    assert exc_info.value.status_code == 503


def test_official_deepseek_unlisted_model_gets_default_effort_and_allowance():
    """A DeepSeek model newer than the catalog must not think at the API's high default,
    which could spend its whole output allowance on reasoning."""
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Ready."}, "finish_reason": "stop"}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = AdvisorProviderConfig(
        provider="deepseek",
        model="deepseek-v5-flash",
        base_url="https://api.deepseek.com",
        api_key="sk-test",
    )
    gen = OpenAICompatibleAdvisorGenerator(config=config, client=client)
    gen.generate(system_prompt="system", user_prompt="user", purpose="advisor", temperature=0.8)
    gen.generate(system_prompt="system", user_prompt="user", purpose="chronicle", temperature=0.7)

    assert requests[0]["reasoning_effort"] == "low"
    assert "temperature" not in requests[0]
    assert requests[1]["reasoning_effort"] == "none"
    assert requests[1]["temperature"] == 0.7
    # Its output allowance is not inferred from the name (see provider-completion.md).
    assert generation_output_limits(config, "deepseek-v5-flash", "advisor")[1] == 4096


@pytest.mark.parametrize("finish_reason", ["insufficient_system_resource", "aborted"])
def test_deepseek_overload_finish_reason_retries_once_and_recovers(finish_reason):
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": ""}, "finish_reason": finish_reason}],
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "Recovered reply."}, "finish_reason": "stop"}],
            },
        )

    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="deepseek",
            model="deepseek-flash",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = generator.generate(
        system_prompt="Be concise.",
        user_prompt="Summarize fleet.",
        purpose="advisor",
    )

    assert calls == 2
    assert result.text == "Recovered reply."
    assert result.diagnostics[0]["transient_retry"] is True


def test_gemini_generator_passes_bounded_timeout_and_maps_timeout_to_504():
    captured_configs: list = []

    class TimeoutModels:
        def generate_content(self, *, model, contents, config):
            del model, contents
            captured_configs.append(config)
            raise httpx.ReadTimeout("request timed out")

    class FakeGeminiClient:
        models = TimeoutModels()

    generator = GeminiAdvisorGenerator(
        config=AdvisorProviderConfig(
            provider="gemini",
            model="gemini-3-flash-preview",
            api_key="AIza-test",
            timeout_seconds=45.0,
        ),
        client=FakeGeminiClient(),
    )

    with pytest.raises(AdvisorProviderError) as exc_info:
        generator.generate(
            system_prompt="Be concise.",
            user_prompt="Check borders.",
            model="gemini-3-flash-preview",
        )

    assert len(captured_configs) == 1
    assert captured_configs[0].http_options.timeout == 45_000
    assert exc_info.value.code == "PROVIDER_TIMEOUT"
    assert exc_info.value.status_code == 504
