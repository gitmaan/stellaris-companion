"""Advisor model-provider configuration and generation adapters."""

from __future__ import annotations

import codecs
import contextlib
import ipaddress
import itertools
import json
import logging
import os
import queue
import re
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from backend.core.model_routing import (
    GEMINI_FLASH_LITE_MODEL,
    GEMINI_FLASH_LITE_RESERVE_MODEL,
    GEMINI_FLASH_MODEL,
    GEMINI_HYDROGEN_MODEL,
    classify_model_error,
    fallback_notice,
    get_model_unavailable_event,
    is_model_temporarily_unavailable,
    mark_model_failure,
    route_event_payload,
    route_models_for,
)
from backend.core.structured_output import validate_structured_response
from stellaris_companion.model_catalog import (
    MODEL_CATALOG,
    ModelCatalogCache,
    selection_family,
    stable_family_models,
)

if TYPE_CHECKING:
    from google.genai import types

logger = logging.getLogger(__name__)

# One allowance covers generation recovery, schema fallback AND quota fallback.
# SDK retries are off. Chronicle must not wrap adapters in another retry loop.
GENERATION_MAX_ATTEMPTS = 2

ADVISOR_PROVIDER_GEMINI = "gemini"
ADVISOR_PROVIDER_OLLAMA = "ollama"
ADVISOR_PROVIDER_LM_STUDIO = "lm_studio"
ADVISOR_PROVIDER_OPENROUTER = "openrouter"
ADVISOR_PROVIDER_DEEPSEEK = "deepseek"
ADVISOR_PROVIDER_CUSTOM = "custom"
ADVISOR_PROVIDER_CHATGPT = "chatgpt"

ADVISOR_PROVIDERS = {
    ADVISOR_PROVIDER_GEMINI,
    ADVISOR_PROVIDER_OLLAMA,
    ADVISOR_PROVIDER_LM_STUDIO,
    ADVISOR_PROVIDER_OPENROUTER,
    ADVISOR_PROVIDER_DEEPSEEK,
    ADVISOR_PROVIDER_CUSTOM,
    ADVISOR_PROVIDER_CHATGPT,
}

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 180.0


def gemini_http_options(
    timeout_seconds: float | None = None,
    *,
    include_base_url: bool = True,
    retry_attempts: int | None = None,
) -> types.HttpOptions:
    """Build bounded google-genai HttpOptions with a finite millisecond timeout."""
    from google.genai import types

    effective_seconds = (
        DEFAULT_PROVIDER_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    )
    kwargs: dict[str, Any] = {
        "timeout": max(1000, int(round(effective_seconds * 1000))),
    }
    if include_base_url:
        kwargs["base_url"] = GEMINI_BASE_URL
    if retry_attempts is not None:
        kwargs["retry_options"] = types.HttpRetryOptions(attempts=retry_attempts)
    return types.HttpOptions(**kwargs)


def _gemini_client_args() -> dict[str, Any]:
    """Bound connecting separately: the SDK's one timeout also covers generation."""
    import certifi

    from backend.core.provider_transport import cap_connect_timeout, direct_client_args

    # The same context that the SDK creates when none is given.
    context = ssl.create_default_context(
        cafile=os.environ.get("SSL_CERT_FILE", certifi.where()),
        capath=os.environ.get("SSL_CERT_DIR"),
    )
    return {
        **direct_client_args(context),
        "event_hooks": {"request": [cap_connect_timeout]},
        # A redirect to another address would take the API key with it.
        "follow_redirects": False,
    }


class LazyGeminiClient:
    """A ``google.genai.Client`` that is created the first time it is used.

    Importing google-genai takes longer than the rest of the backend together, so
    the app starts without it and calls ``preload`` once it is ready.
    """

    def __init__(self, api_key: str, timeout_seconds: float | None = None):
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._client: Any | None = None

    def preload(self) -> Any:
        with self._lock:
            if self._client is None:
                from google import genai

                http_options = gemini_http_options(self._timeout_seconds)
                http_options.client_args = _gemini_client_args()
                self._client = genai.Client(api_key=self._api_key, http_options=http_options)
            return self._client

    def __getattr__(self, name: str) -> Any:
        # Only reached for names this class does not define, such as ``models``.
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.preload(), name)

    def close(self) -> None:
        with self._lock:
            close = getattr(self._client, "close", None)
        if callable(close):
            close()


PROVIDER_BASE_URLS = {
    ADVISOR_PROVIDER_OLLAMA: "http://127.0.0.1:11434/v1",
    ADVISOR_PROVIDER_LM_STUDIO: "http://127.0.0.1:1234/v1",
    ADVISOR_PROVIDER_OPENROUTER: "https://openrouter.ai/api/v1",
    ADVISOR_PROVIDER_DEEPSEEK: "https://api.deepseek.com",
}

FIXED_PROVIDER_BASE_URLS = {
    ADVISOR_PROVIDER_OPENROUTER: PROVIDER_BASE_URLS[ADVISOR_PROVIDER_OPENROUTER],
    ADVISOR_PROVIDER_DEEPSEEK: PROVIDER_BASE_URLS[ADVISOR_PROVIDER_DEEPSEEK],
}

_LOCAL_TRUNCATION_CHECK_PROVIDERS = frozenset(
    {ADVISOR_PROVIDER_OLLAMA, ADVISOR_PROVIDER_LM_STUDIO, ADVISOR_PROVIDER_CUSTOM}
)
_TRANSIENT_HTTP_STATUS_CODES = frozenset({500, 502, 503, 504})
_TRANSIENT_RETRY_DELAY_SECONDS = 0.2
# How long a missing-model error may wait for a newer model list.
_REPLACEMENT_WAIT_SECONDS = 3.0

_PRIVATE_IPV4_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_PRIVATE_IPV6_NETWORK = ipaddress.ip_network("fc00::/7")


def normalize_advisor_provider(value: Any) -> str:
    """Normalize a provider identifier, preserving Gemini as the default."""
    if not isinstance(value, str):
        return ADVISOR_PROVIDER_GEMINI
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "lmstudio": ADVISOR_PROVIDER_LM_STUDIO,
        "open_router": ADVISOR_PROVIDER_OPENROUTER,
        "deep_seek": ADVISOR_PROVIDER_DEEPSEEK,
        "openai_compatible": ADVISOR_PROVIDER_CUSTOM,
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in ADVISOR_PROVIDERS else ADVISOR_PROVIDER_GEMINI


def normalize_base_url(value: str | None) -> str:
    """Validate and normalize an OpenAI-compatible API base URL."""
    raw = str(value or "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Provider URL must be a valid HTTP or HTTPS URL")
    if parsed.username or parsed.password:
        raise ValueError("Provider credentials must not be embedded in the URL")
    if parsed.scheme == "http" and not _is_local_or_private_host(parsed.hostname):
        raise ValueError(
            "Public provider URLs must use HTTPS. HTTP is allowed only for local "
            "or private-network model servers"
        )

    for suffix in ("/chat/completions", "/models"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw.rstrip("/")


def _is_local_or_private_host(hostname: str | None) -> bool:
    host = str(hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host == "host.docker.internal"
    ):
        return True

    address_text = host.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError:
        return False

    if address.is_loopback or address.is_link_local or address.is_unspecified:
        return True
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in network for network in _PRIVATE_IPV4_NETWORKS)
    return address in _PRIVATE_IPV6_NETWORK


@dataclass(frozen=True)
class AdvisorProviderConfig:
    """Resolved configuration for the selected Advisor provider."""

    provider: str
    model: str
    base_url: str = ""
    api_key: str = ""
    timeout_seconds: float = DEFAULT_PROVIDER_TIMEOUT_SECONDS

    @classmethod
    def from_environment(
        cls,
        *,
        provider: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        advisor_api_key: str | None = None,
        google_api_key: str | None = None,
    ) -> AdvisorProviderConfig:
        selected_provider = normalize_advisor_provider(
            provider or os.environ.get("STELLARIS_ADVISOR_PROVIDER")
        )
        configured_model = str(model or os.environ.get("STELLARIS_ADVISOR_MODEL") or "").strip()
        if selected_provider == ADVISOR_PROVIDER_GEMINI and not configured_model:
            configured_model = GEMINI_FLASH_MODEL

        if selected_provider in FIXED_PROVIDER_BASE_URLS:
            # Pin fixed cloud presets to their canonical destination; ignore arbitrary overrides.
            configured_url = FIXED_PROVIDER_BASE_URLS[selected_provider]
        elif selected_provider == ADVISOR_PROVIDER_GEMINI:
            configured_url = ""
        else:
            configured_url = str(
                base_url
                or os.environ.get("STELLARIS_ADVISOR_BASE_URL")
                or PROVIDER_BASE_URLS.get(selected_provider, "")
            ).strip()
            if configured_url:
                configured_url = normalize_base_url(configured_url)

        if selected_provider == ADVISOR_PROVIDER_GEMINI:
            configured_key = str(google_api_key or os.environ.get("GOOGLE_API_KEY") or "")
        elif selected_provider == ADVISOR_PROVIDER_CHATGPT:
            # A per-process local bridge capability, never a ChatGPT OAuth token.
            configured_url = os.environ.get("STELLARIS_CHATGPT_BRIDGE_URL", "")
            configured_key = os.environ.get("STELLARIS_CHATGPT_BRIDGE_TOKEN", "")
            parsed = urlparse(configured_url)
            if (
                parsed.scheme != "http"
                or parsed.hostname != "127.0.0.1"
                or not parsed.port
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                configured_url = ""
        else:
            configured_key = str(
                advisor_api_key or os.environ.get("STELLARIS_ADVISOR_API_KEY") or ""
            )

        return cls(
            provider=selected_provider,
            model=configured_model,
            base_url=configured_url,
            api_key=configured_key,
        )

    @property
    def is_configured(self) -> bool:
        if self.provider == ADVISOR_PROVIDER_GEMINI:
            return bool(self.api_key)
        if self.provider == ADVISOR_PROVIDER_CHATGPT:
            return bool(self.base_url and self.api_key and self.model)
        if not self.base_url or not self.model:
            return False
        if self.provider in {ADVISOR_PROVIDER_OPENROUTER, ADVISOR_PROVIDER_DEEPSEEK}:
            return bool(self.api_key)
        return True

    @property
    def display_name(self) -> str:
        return {
            ADVISOR_PROVIDER_GEMINI: "Gemini",
            ADVISOR_PROVIDER_OLLAMA: "Ollama",
            ADVISOR_PROVIDER_LM_STUDIO: "LM Studio",
            ADVISOR_PROVIDER_OPENROUTER: "OpenRouter",
            ADVISOR_PROVIDER_DEEPSEEK: "DeepSeek",
            ADVISOR_PROVIDER_CUSTOM: "Custom provider",
            ADVISOR_PROVIDER_CHATGPT: "ChatGPT",
        }[self.provider]


@dataclass(frozen=True)
class AdvisorGenerationResult:
    """Normalized result returned by every model-provider adapter."""

    text: str
    model: str
    requested_model: str
    provider: str
    routing: dict[str, Any] | None = None
    schema_fallback_used: bool = False
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    completion: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdvisorStreamEvent:
    """Incremental event emitted during streaming Advisor generation."""

    kind: Literal["delta", "reset", "done"]
    delta: str = ""
    result: AdvisorGenerationResult | None = None


def _openai_reasoning_effort(config: AdvisorProviderConfig, model: str, purpose: str) -> str | None:
    """Effort for a known official OpenAI reasoning model, else None.

    These models share one budget for reasoning and output and reject sampling
    temperature, so they use the reasoning request contract.
    """
    if (
        config.provider != ADVISOR_PROVIDER_CUSTOM
        or config.base_url != MODEL_CATALOG["openai"]["baseUrl"]
    ):
        return None
    efforts = MODEL_CATALOG["openai"]["reasoningEffort"].get(model) or {}
    return efforts.get("chronicle" if purpose == "chronicle" else "advisor")


# Claude keeps a marked prefix for five minutes after its last use.
_CLAUDE_PREFIX_LIFETIME_SECONDS = 300.0

# (base URL, model) pairs that answered only once the prompt cache marker was removed.
_PROMPT_CACHE_MARKER_REJECTED: set[tuple[str, str]] = set()


def _prompt_cache_marker(config: AdvisorProviderConfig, model: str) -> dict[str, Any] | None:
    """Field that marks a reusable prompt prefix, for models that need one.

    GPT-5.6 and later reuse a prompt only up to a marked point or a message end
    that an earlier request stored, and Claude stores nothing unless asked. Every
    model in the OpenAI reasoning table is GPT-5.6 or later.
    https://developers.openai.com/api/docs/guides/prompt-caching
    https://openrouter.ai/docs/guides/best-practices/prompt-caching
    """
    if (config.base_url, model) in _PROMPT_CACHE_MARKER_REJECTED:
        return None
    if _openai_reasoning_effort(config, model, "advisor"):
        return {"prompt_cache_breakpoint": {"mode": "explicit"}}
    if config.provider == ADVISOR_PROVIDER_OPENROUTER and model.startswith("anthropic/"):
        return {"cache_control": {"type": "ephemeral"}}
    return None


def _user_content(
    prompt: str, shared_prefix_chars: int, marker: dict[str, Any] | None
) -> str | list[dict[str, Any]]:
    """The prompt, split after its shared prefix when that prefix is marked."""
    if not marker:
        return prompt
    return [
        {"type": "text", "text": prompt[:shared_prefix_chars], **marker},
        {"type": "text", "text": prompt[shared_prefix_chars:]},
    ]


def _may_reject_marker(response: httpx.Response, error: AdvisorProviderError) -> bool:
    """True for an HTTP 400 that is not about prompt size or blocked content."""
    return (
        response.status_code == 400
        and error.code != "PROVIDER_CONTEXT_LIMIT"
        and '"invalid_prompt"' not in response.text
    )


def _refuses_streaming(response: httpx.Response) -> bool:
    """True when the error names streaming itself, not a word such as "upstream"."""
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        error = None
    if isinstance(error, dict) and error.get("param") == "stream":
        return True
    message = _compatible_error_message(response)
    return re.search(r"\bstream(?:ed|ing)?\b", message, re.IGNORECASE) is not None


def _is_official_deepseek(config: AdvisorProviderConfig) -> bool:
    """True when targeting an official DeepSeek endpoint via the preset or custom URL."""
    return config.provider in {
        ADVISOR_PROVIDER_DEEPSEEK,
        ADVISOR_PROVIDER_CUSTOM,
    } and config.base_url in set(MODEL_CATALOG["deepseek"]["officialBaseUrls"])


def _deepseek_reasoning_effort(
    config: AdvisorProviderConfig, model: str, purpose: str
) -> str | None:
    """Effort for a known official DeepSeek model, else None."""
    if not _is_official_deepseek(config):
        return None
    catalog = MODEL_CATALOG["deepseek"]
    efforts = catalog["reasoningEffort"].get(model)
    if efforts is None and model not in catalog["outputLimits"]:
        # A model this catalog does not list yet. DeepSeek thinks at high effort
        # unless told otherwise, which can spend the whole output allowance on
        # reasoning. Listed legacy models keep their own behaviour.
        efforts = catalog.get("defaultReasoningEffort")
    efforts = efforts or {}
    return efforts.get("chronicle" if purpose == "chronicle" else "advisor")


def generation_output_limits(
    config: AdvisorProviderConfig, model: str, purpose: str, requested: int | None = None
) -> tuple[int, int]:
    """Application budgets, restricted to models/endpoints with known output support.

    The shipped native Gemini models support >16K output. DeepSeek's documented
    Chat Completions limits support 16K on current models/reasoner and 8K on the
    legacy chat alias. Do not infer capacity from a model name on an arbitrary
    proxy, OpenRouter route, or local server. Unknown endpoints retain 4K and can
    retry concisely at that allowance; a context error never triggers expansion.
    https://ai.google.dev/gemini-api/docs/models
    https://api-docs.deepseek.com/api/create-chat-completion/
    """
    ceiling = 4096
    if config.provider == ADVISOR_PROVIDER_GEMINI and model in {
        GEMINI_FLASH_MODEL,
        GEMINI_HYDROGEN_MODEL,
        GEMINI_FLASH_LITE_MODEL,
        GEMINI_FLASH_LITE_RESERVE_MODEL,
    }:
        ceiling = 16384
    elif _openai_reasoning_effort(config, model, purpose):
        # Includes reasoning tokens; keep room for a complete Advisor/Chronicle.
        ceiling = 16384
    elif _is_official_deepseek(config):
        limit = MODEL_CATALOG["deepseek"]["outputLimits"].get(model)
        if isinstance(limit, int) and limit > 0:
            ceiling = limit
    initial = requested if requested is not None else min(8192, ceiling)
    if purpose == "chronicle" and ceiling > 4096:
        initial = max(initial, 8192)
    return max(1, min(initial, ceiling)), ceiling


def _detect_prompt_truncation(
    *,
    provider: str,
    display_name: str,
    prompt_chars: int,
    reported_prompt_tokens: int | None,
) -> tuple[int, str] | None:
    """Detect likely silent prompt truncation on local/OpenAI-compatible runtimes."""
    if provider not in _LOCAL_TRUNCATION_CHECK_PROVIDERS:
        return None
    if reported_prompt_tokens is None or reported_prompt_tokens <= 0:
        return None
    if prompt_chars < 2000:
        return None
    estimated_tokens = prompt_chars // 4
    if estimated_tokens < 500:
        return None
    if reported_prompt_tokens < int(estimated_tokens * 0.65):
        warning = (
            f"{display_name} reported {reported_prompt_tokens:,} prompt tokens for an estimated "
            f"~{estimated_tokens:,}-token prompt. The model may have silently truncated the "
            "campaign briefing; increase its context window (e.g. num_ctx) if details look missing."
        )
        return estimated_tokens, warning
    return None


def _completion_metadata(
    call: dict[str, Any], diagnostics: list[dict[str, Any]], status: str
) -> dict[str, Any]:
    usage_payload: dict[str, int | None] = {
        "input_tokens": call.get("prompt_token_count"),
        "output_tokens": call.get("candidates_token_count"),
        "reasoning_tokens": call.get("thoughts_token_count"),
    }
    if call.get("cached_token_count") is not None:
        usage_payload["cached_tokens"] = call.get("cached_token_count")
    metadata: dict[str, Any] = {
        "status": status,
        "finish_reason": call.get("finish_reason"),
        "output_limit": call.get("output_limit"),
        "usage": usage_payload,
        "attempts": len(diagnostics),
        "recovered": len(diagnostics) > 1 and status == "complete",
        "returned_text_chars": call.get("returned_text_chars"),
    }
    if call.get("prompt_truncation_warning"):
        metadata["prompt_truncated"] = True
        metadata["estimated_input_tokens"] = call.get("estimated_prompt_tokens")
        metadata["prompt_truncation_warning"] = call["prompt_truncation_warning"]
    return metadata


def _length_limit_error(text: str) -> AdvisorProviderError:
    if text.strip():
        return AdvisorProviderError(
            "The provider reached the response length limit. Please request a shorter response.",
            code="PROVIDER_INVALID_RESPONSE",
        )
    # Asking again rarely helps when the whole allowance went on thinking.
    return AdvisorProviderError(
        "The model used its whole reply limit before it wrote an answer. "
        "Turn its thinking down, or choose another model.",
        code="PROVIDER_LENGTH_LIMIT",
    )


def _preserve_partial(
    partial: AdvisorGenerationResult | None,
    error: AdvisorProviderError,
    diagnostics: list[dict[str, Any]],
) -> AdvisorGenerationResult:
    error.diagnostics = diagnostics
    if partial is None:
        raise error
    return replace(
        partial,
        diagnostics=diagnostics,
        completion={
            **partial.completion,
            "attempts": len(diagnostics),
            "recovery_error": error.code,
        },
    )


class AdvisorProviderError(RuntimeError):
    """A provider failure safe to expose through the local API."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 502,
        diagnostics: list[dict[str, Any]] | None = None,
        reference: str | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.diagnostics = diagnostics or []
        # Privacy-safe fingerprint of a local cause (see backend.core.error_reference).
        self.reference = reference


class AdvisorRequestCancelledError(AdvisorProviderError):
    """Raised when an in-flight Advisor generation is cancelled by the client."""

    def __init__(self, message: str = "Request cancelled by user"):
        super().__init__(message, code="REQUEST_CANCELLED", status_code=499)


class CancellationToken(threading.Event):
    """A cancellation flag with abort hooks for blocking transports."""

    def __init__(self) -> None:
        super().__init__()
        self._cb_lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    def add_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        invoke_now = False
        with self._cb_lock:
            if self.is_set():
                invoke_now = True
            else:
                self._callbacks.append(callback)
        if invoke_now:
            with contextlib.suppress(Exception):
                callback()

            def _noop() -> None:
                return None

            return _noop

        def _remove() -> None:
            with self._cb_lock:
                with contextlib.suppress(ValueError):
                    self._callbacks.remove(callback)

        return _remove

    def set(self, *, wait_for_hooks: bool = True) -> None:
        super().set()
        with self._cb_lock:
            callbacks = list(self._callbacks)
            self._callbacks.clear()

        def abort() -> None:
            for callback in callbacks:
                with contextlib.suppress(Exception):
                    callback()

        if wait_for_hooks:
            abort()
        elif callbacks:
            # A transport's close() may itself wait for a blocked socket read.
            threading.Thread(target=abort, name="advisor-abort", daemon=True).start()


@contextlib.contextmanager
def _watch_cancel(
    cancel_event: threading.Event | None,
    on_cancel: Callable[[], None],
) -> Iterator[None]:
    """Run ``on_cancel`` promptly if ``cancel_event`` fires during a blocking I/O call."""
    if cancel_event is None:
        yield
        return
    if isinstance(cancel_event, CancellationToken):
        remove = cancel_event.add_callback(on_cancel)
        try:
            yield
        finally:
            remove()
        return

    done = threading.Event()

    def _watcher() -> None:
        while not done.is_set():
            if cancel_event.wait(0.05):
                if not done.is_set():
                    with contextlib.suppress(Exception):
                        on_cancel()
                return

    thread = threading.Thread(target=_watcher, name="advisor-cancel-watch", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()


def _iter_sse_lines(
    response: httpx.Response,
    cancel_event: threading.Event | None,
) -> Iterator[str]:
    """Incrementally yield SSE lines split strictly on CR/LF boundaries.

    Unlike ``httpx.Response.iter_lines()`` (which uses ``str.splitlines()``),
    this never splits JSON payloads on literal U+2028, U+2029, or U+0085.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    pending_cr = False

    def _drain(final: bool = False) -> Iterator[str]:
        nonlocal buf, pending_cr
        if pending_cr:
            if buf.startswith("\n"):
                buf = buf[1:]
            pending_cr = False
        idx = 0
        length = len(buf)
        while idx < length:
            nl = buf.find("\n", idx)
            cr = buf.find("\r", idx)
            if nl == -1 and cr == -1:
                break
            if nl != -1 and (cr == -1 or nl < cr):
                yield buf[idx:nl]
                idx = nl + 1
            else:
                if cr + 1 < length:
                    yield buf[idx:cr]
                    idx = cr + 2 if buf[cr + 1] == "\n" else cr + 1
                elif final:
                    yield buf[idx:cr]
                    idx = cr + 1
                else:
                    # Wait for the next chunk to see if \r is followed by \n.
                    yield buf[idx:cr]
                    idx = cr + 1
                    pending_cr = True
                    break
        buf = buf[idx:]
        if final and buf:
            rem = buf
            buf = ""
            yield rem

    for raw_bytes in response.iter_bytes():
        _check_cancelled(cancel_event)
        if not raw_bytes:
            continue
        buf += decoder.decode(raw_bytes, final=False)
        for line in _drain(final=False):
            _check_cancelled(cancel_event)
            yield line
    buf += decoder.decode(b"", final=True)
    for line in _drain(final=True):
        _check_cancelled(cancel_event)
        yield line


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorRequestCancelledError()


def _sleep_or_cancel(seconds: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is None:
        time.sleep(seconds)
        return
    if cancel_event.wait(seconds):
        raise AdvisorRequestCancelledError()


def stream_from_generator(
    generator: Any,
    *,
    cancel_event: threading.Event | None = None,
    **kwargs: Any,
) -> Iterator[AdvisorStreamEvent]:
    """Keep blocked SDK calls outside the thread holding conversation locks.

    Only the consumer may finalize a reply. An abandoned producer can finish
    its transport cleanup, but its events cannot reach history or a newer ask.
    """
    if not isinstance(cancel_event, CancellationToken):
        yield from _provider_events(generator, cancel_event, kwargs)
        return

    _check_cancelled(cancel_event)
    events: queue.SimpleQueue[AdvisorStreamEvent | Exception | None] = queue.SimpleQueue()
    abandoned = threading.Event()

    def produce() -> None:
        try:
            for event in _provider_events(generator, cancel_event, kwargs):
                if abandoned.is_set() or cancel_event.is_set():
                    return
                events.put(event)
                if event.kind == "done":
                    return
        except Exception as exc:
            events.put(exc)
        finally:
            events.put(None)

    # Register the wake-up before any SDK close hooks. A blocked close must
    # never keep the request or conversation lock held after Stop.
    remove = cancel_event.add_callback(lambda: events.put(None))
    try:
        threading.Thread(target=produce, name="advisor-provider", daemon=True).start()
        while True:
            item = events.get()
            _check_cancelled(cancel_event)
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item
            if item.kind == "done":
                return
    finally:
        abandoned.set()
        remove()


def _provider_events(
    generator: Any, cancel_event: threading.Event | None, kwargs: dict[str, Any]
) -> Iterator[AdvisorStreamEvent]:
    """Use the streaming adapter when available, with a synchronous fallback."""
    _check_cancelled(cancel_event)
    stream_fn = getattr(generator, "generate_stream", None)
    if callable(stream_fn):
        yield from stream_fn(cancel_event=cancel_event, **kwargs)
        return
    result = generator.generate(**kwargs)
    _check_cancelled(cancel_event)
    if result.text:
        yield AdvisorStreamEvent(kind="delta", delta=result.text)
    yield AdvisorStreamEvent(kind="done", result=result)


# Receives text as it is written; None means the text starts again. For display only:
# the returned result is complete and validated exactly as without it.
LiveText = Callable[[str | None], None]


class AdvisorGenerator(Protocol):
    """Common generation contract shared by Advisor and Chronicle."""

    config: AdvisorProviderConfig

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        on_text: LiveText | None = None,
    ) -> AdvisorGenerationResult: ...

    def close(self) -> None: ...


def _gemini_generation_config(
    model: str, purpose: str, level: str, output_limit: int, options: dict[str, Any]
) -> tuple[types.GenerateContentConfig, str]:
    if model == GEMINI_HYDROGEN_MODEL:
        options = {key: value for key, value in options.items() if key != "temperature"}
        # Hydrogen defaults to high and rejects minimal. Keep interactive calls fast.
        if level.lower() in {"dynamic", "minimal", "none"}:
            level = "low"
    elif (
        level == "dynamic"
        and purpose == "chronicle"
        and model.startswith("gemini-3")
        and "flash-lite" not in model
    ):
        level = "low"
    from google.genai import types

    cfg = types.GenerateContentConfig(**options, max_output_tokens=output_limit)
    if level != "dynamic":
        cfg.thinking_config = types.ThinkingConfig(thinking_level=level)
    return cfg, level


class GeminiAdvisorGenerator:
    """Native Gemini adapter retaining the existing quota fallback behavior."""

    supports_live_text = True

    def __init__(
        self,
        *,
        config: AdvisorProviderConfig,
        client: Any,
        catalog: ModelCatalogCache | None = None,
    ):
        self.config = config
        self.client = client
        self._catalog = catalog if catalog is not None else ModelCatalogCache()

    def _load_catalog(self) -> list[dict[str, Any]]:
        return [
            model.model_dump(exclude_none=True)
            for model in self.client.models.list(
                config={"page_size": 1000, "http_options": {"timeout": 10000}}
            )
        ]

    def _default_route(
        self, mode: str | None, purpose: str
    ) -> tuple[list[str], list[dict[str, Any]] | None]:
        """Return the automatic route and the catalog it came from, if any."""
        try:
            entries = self._catalog.get(self._load_catalog, has_default=True)
        except Exception:
            # Catalog outages must not break the existing built-in route. These
            # shipped stable IDs are a fallback, never a preview/latest alias.
            return route_models_for(mode=mode, purpose=purpose), None
        try:
            return self._catalog_route(entries, mode, purpose), entries
        except AdvisorProviderError:
            newer = self._catalog.newer_than(entries, self._load_catalog)
            if newer is None:
                raise
            return self._catalog_route(newer, mode, purpose), newer

    def _route_without(
        self,
        model: str,
        entries: list[dict[str, Any]] | None,
        mode: str | None,
        purpose: str,
    ) -> list[str] | None:
        """Return a newer automatic route after its provider no longer had this model."""
        newer = self._catalog.newer_than(
            entries, self._load_catalog, timeout=_REPLACEMENT_WAIT_SECONDS
        )
        if newer is None:
            return None
        try:
            route = self._catalog_route(newer, mode, purpose)
        except AdvisorProviderError:
            return None
        return None if model in route else route

    @staticmethod
    def _catalog_route(entries: list[dict[str, Any]], mode: str | None, purpose: str) -> list[str]:
        fallback = route_models_for(mode=mode, purpose=purpose)
        lite = [
            entry["id"] for entry in stable_family_models(entries, "gemini", "gemini-flash-lite")
        ][:2]
        flash = [entry["id"] for entry in stable_family_models(entries, "gemini", "gemini-flash")][
            :1
        ]
        # Do not change existing routes or spend Hydrogen quota after a Flash failure.
        if not flash and not lite:
            hydrogen = stable_family_models(entries, "gemini", "gemini-hydrogen")
            if hydrogen:
                return [hydrogen[0]["id"]]
        models = lite if fallback[0] == GEMINI_FLASH_LITE_MODEL else [*flash, *lite]
        if not models:
            raise AdvisorProviderError(
                "No stable Gemini model is available for this routing mode.",
                code="PROVIDER_MODEL_NOT_FOUND",
            )
        return models

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        on_text: LiveText | None = None,
    ) -> AdvisorGenerationResult:
        del schema_name, allow_schema_fallback
        requested_limit = max_output_tokens
        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "http_options": gemini_http_options(
                self.config.timeout_seconds,
                include_base_url=False,
                retry_attempts=1,
            ),
        }
        if response_schema is not None:
            config_kwargs.update(
                response_mime_type="application/json", response_schema=response_schema
            )
        explicit = str(model or "").strip()
        candidate_models, catalog_entries = (
            ([explicit], None) if explicit else self._default_route(model_routing_mode, purpose)
        )
        requested_model = candidate_models[0]
        route_event = None
        diagnostics: list[dict[str, Any]] = []
        candidate_index = 0
        prompt = user_prompt
        partial: AdvisorGenerationResult | None = None
        expand_output = False
        last_error = AdvisorProviderError(
            "Gemini could not complete the response", code="PROVIDER_INVALID_RESPONSE"
        )

        while len(diagnostics) < GENERATION_MAX_ATTEMPTS and candidate_index < len(
            candidate_models
        ):
            candidate_model = candidate_models[candidate_index]
            fallback_model = (
                candidate_models[candidate_index + 1]
                if candidate_index + 1 < len(candidate_models)
                else None
            )
            if is_model_temporarily_unavailable(candidate_model):
                route_event = get_model_unavailable_event(
                    requested_model=requested_model,
                    skipped_model=candidate_model,
                    final_model=fallback_model or candidate_model,
                )
                last_error = AdvisorProviderError(
                    "The selected Gemini models are cooling down after reaching their quota. "
                    "Please try again later.",
                    code="PROVIDER_RATE_LIMITED",
                )
                candidate_index += 1
                continue

            if route_event:
                route_event.final_model = candidate_model
                route_event.notice = fallback_notice(
                    route_event.attempted_model, candidate_model, reason=route_event.reason
                )
            output_limit, ceiling = generation_output_limits(
                self.config, candidate_model, purpose, requested_limit
            )
            if expand_output:
                output_limit = min(output_limit * 2, ceiling)
            cfg, level = _gemini_generation_config(
                candidate_model, purpose, thinking_level, output_limit, config_kwargs
            )
            call = {
                "requested_model": candidate_model,
                "output_limit": output_limit,
                "thinking_level": level,
                "attempt": len(diagnostics) + 1,
            }
            diagnostics.append(call)
            try:
                response = self._generate_content(on_text, candidate_model, prompt, cfg)
            except Exception as exc:
                code = _gemini_error_code(exc)
                failure = classify_model_error(exc)
                can_fallback = (
                    code == "PROVIDER_RATE_LIMITED"
                    and failure is not None
                    and failure.reason in {"quota", "rate_limit", "daily_quota"}
                )
                if can_fallback and failure is not None:
                    # Remember every exhausted model, including the last attempt,
                    # so a later generation can reach the reserve without spending
                    # another request on a known quota failure.
                    mark_model_failure(candidate_model, failure)
                    route_event = get_model_unavailable_event(
                        requested_model=requested_model,
                        skipped_model=candidate_model,
                        final_model=fallback_model or candidate_model,
                    )
                    if route_event:
                        route_event.error = _redact_sensitive_text(
                            failure.message, self.config.api_key
                        )
                    candidate_index += 1
                else:
                    code = "PROVIDER_CONTEXT_LIMIT" if _is_context_limit_error(str(exc)) else code
                last_error = AdvisorProviderError(
                    _redact_sensitive_text(exc, self.config.api_key),
                    code=code,
                    status_code=(
                        400
                        if code == "PROVIDER_CONTEXT_LIMIT"
                        else 504
                        if code == "PROVIDER_TIMEOUT"
                        else 502
                    ),
                )
                call["error_code"] = code
                logger.info("Gemini generation: %s", json.dumps(call))
                if can_fallback:
                    continue
                if (
                    not explicit
                    and code == "PROVIDER_MODEL_NOT_FOUND"
                    and len(diagnostics) < GENERATION_MAX_ATTEMPTS
                ):
                    newer_route = self._route_without(
                        candidate_model, catalog_entries, model_routing_mode, purpose
                    )
                    if newer_route:
                        candidate_models = newer_route
                        requested_model = newer_route[0]
                        candidate_index = 0
                        route_event = None
                        continue
                break

            candidates = getattr(response, "candidates", None)
            finish = getattr(candidates[0], "finish_reason", None) if candidates else None
            finish = getattr(finish, "value", finish)
            call["finish_reason"] = finish if isinstance(finish, str) else None
            block_reason = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
            block_reason = getattr(block_reason, "value", block_reason)
            call["block_reason"] = block_reason if isinstance(block_reason, str) else None
            returned_model = getattr(response, "model_version", None)
            call["returned_model"] = returned_model if isinstance(returned_model, str) else None
            usage = getattr(response, "usage_metadata", None)
            for field_name in (
                "prompt_token_count",
                "thoughts_token_count",
                "candidates_token_count",
            ):
                value = getattr(usage, field_name, None)
                call[field_name] = _token_count(value)
            call["cached_token_count"] = _token_count(
                getattr(usage, "cached_content_token_count", None)
            )
            # A blocked response must not be surfaced, even after a usable partial.
            if call["block_reason"] not in (None, "BLOCK_REASON_UNSPECIFIED") or call[
                "finish_reason"
            ] not in (None, "STOP", "MAX_TOKENS"):
                logger.info("Gemini generation: %s", json.dumps(call))
                raise AdvisorProviderError(
                    "Gemini stopped without completing the response",
                    code="PROVIDER_REQUEST_FAILED",
                    diagnostics=diagnostics,
                )
            response_text = response.text or ""
            call["returned_text_chars"] = len(response_text)
            logger.info("Gemini generation: %s", json.dumps(call))
            if call["finish_reason"] == "MAX_TOKENS":
                last_error = AdvisorProviderError(
                    "Gemini reached the response length limit. Please request a shorter response.",
                    code="PROVIDER_INVALID_RESPONSE",
                )
                if response_text.strip() and purpose == "advisor" and response_schema is None:
                    partial = AdvisorGenerationResult(
                        text=response_text,
                        model=call["returned_model"] or candidate_model,
                        requested_model=requested_model,
                        provider=self.config.provider,
                        routing=route_event_payload(route_event),
                        completion=_completion_metadata(call, diagnostics, "truncated"),
                    )
                expand_output = True
                prompt = (
                    user_prompt
                    + "\n\nReturn a concise, complete response within the requested format."
                )
                continue
            if not response_text.strip():
                last_error = AdvisorProviderError(
                    "Gemini returned an empty response", code="PROVIDER_EMPTY_RESPONSE"
                )
            else:
                try:
                    if response_schema is not None:
                        validate_structured_response(response_text, response_schema)
                except (ValueError, TypeError):
                    last_error = AdvisorProviderError(
                        "Gemini could not produce valid structured output",
                        code="PROVIDER_INVALID_RESPONSE",
                    )
                else:
                    return AdvisorGenerationResult(
                        text=response_text,
                        model=call["returned_model"] or candidate_model,
                        requested_model=requested_model,
                        provider=self.config.provider,
                        routing=route_event_payload(route_event),
                        diagnostics=diagnostics,
                        completion=_completion_metadata(
                            call, diagnostics, "complete" if finish == "STOP" else "unknown"
                        ),
                    )
            # Invalid/empty output gets one repair attempt at the SAME token allowance.
            prompt = (
                user_prompt
                + "\n\nReturn a non-empty, complete response in the requested format. Return only JSON when a schema is provided."
            )

        return _preserve_partial(partial, last_error, diagnostics)

    def _generate_content(
        self, on_text: LiveText | None, model: str, contents: str, config: Any
    ) -> Any:
        """Make one call; with on_text, stream it and return the same response fields."""
        models = self.client.models
        stream = getattr(models, "generate_content_stream", None)
        if on_text is None or not self.supports_live_text or not callable(stream):
            return models.generate_content(model=model, contents=contents, config=config)
        on_text(None)
        pieces: list[str] = []
        final = SimpleNamespace(
            candidates=None, prompt_feedback=None, model_version=None, usage_metadata=None
        )
        try:
            with contextlib.closing(
                stream(model=model, contents=contents, config=config)
            ) as chunks:
                for chunk in chunks:
                    for name in ("prompt_feedback", "model_version", "usage_metadata"):
                        setattr(final, name, getattr(chunk, name, None) or getattr(final, name))
                    candidates = getattr(chunk, "candidates", None)
                    finish = getattr(candidates[0], "finish_reason", None) if candidates else None
                    if finish:
                        final.candidates = candidates
                    if piece := chunk.text:
                        pieces.append(piece)
                        if getattr(finish, "value", finish) in (None, "STOP", "MAX_TOKENS"):
                            on_text(piece)
        except Exception as exc:
            if (
                not pieces
                and getattr(exc, "code", None) in (400, 404)
                and not _is_context_limit_error(str(exc))
            ):
                # The call was refused, not billed. Use the plain call from now on if it works.
                response = models.generate_content(model=model, contents=contents, config=config)
                self.supports_live_text = False
                return response
            raise
        blocked = getattr(final.prompt_feedback, "block_reason", None)
        if final.candidates is None and not blocked:
            raise httpx.RemoteProtocolError("Stream ended before the response was complete")
        final.text = "".join(pieces)
        return final

    def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[AdvisorStreamEvent]:
        """Stream incremental text deltas from Gemini with quota fallback and cancellation."""
        _check_cancelled(cancel_event)
        models_api = getattr(self.client, "models", None)
        stream_method = getattr(models_api, "generate_content_stream", None)
        if not callable(stream_method) or response_schema is not None:
            result = self.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                model_routing_mode=model_routing_mode,
                thinking_level=thinking_level,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                purpose=purpose,
                response_schema=response_schema,
                schema_name=schema_name,
                allow_schema_fallback=allow_schema_fallback,
            )
            _check_cancelled(cancel_event)
            if result.text:
                yield AdvisorStreamEvent(kind="delta", delta=result.text)
            yield AdvisorStreamEvent(kind="done", result=result)
            return

        del schema_name, allow_schema_fallback
        requested_limit = max_output_tokens
        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "http_options": {"retry_options": {"attempts": 1}},
        }
        explicit = str(model or "").strip()
        candidate_models, catalog_entries = (
            ([explicit], None) if explicit else self._default_route(model_routing_mode, purpose)
        )
        requested_model = candidate_models[0]
        route_event = None
        diagnostics: list[dict[str, Any]] = []
        candidate_index = 0
        prompt = user_prompt
        partial: AdvisorGenerationResult | None = None
        expand_output = False
        emitted_any_delta = False
        last_error = AdvisorProviderError(
            "Gemini could not complete the response", code="PROVIDER_INVALID_RESPONSE"
        )

        while len(diagnostics) < GENERATION_MAX_ATTEMPTS and candidate_index < len(
            candidate_models
        ):
            _check_cancelled(cancel_event)
            candidate_model = candidate_models[candidate_index]
            fallback_model = (
                candidate_models[candidate_index + 1]
                if candidate_index + 1 < len(candidate_models)
                else None
            )
            if is_model_temporarily_unavailable(candidate_model):
                route_event = get_model_unavailable_event(
                    requested_model=requested_model,
                    skipped_model=candidate_model,
                    final_model=fallback_model or candidate_model,
                )
                last_error = AdvisorProviderError(
                    "The selected Gemini models are cooling down after reaching their quota. "
                    "Please try again later.",
                    code="PROVIDER_RATE_LIMITED",
                )
                candidate_index += 1
                continue

            if route_event:
                route_event.final_model = candidate_model
                route_event.notice = fallback_notice(
                    route_event.attempted_model, candidate_model, reason=route_event.reason
                )
            output_limit, ceiling = generation_output_limits(
                self.config, candidate_model, purpose, requested_limit
            )
            if expand_output:
                output_limit = min(output_limit * 2, ceiling)
            cfg, level = _gemini_generation_config(
                candidate_model, purpose, thinking_level, output_limit, config_kwargs
            )
            call: dict[str, Any] = {
                "requested_model": candidate_model,
                "output_limit": output_limit,
                "thinking_level": level,
                "attempt": len(diagnostics) + 1,
                "stream": True,
            }
            diagnostics.append(call)
            if emitted_any_delta:
                yield AdvisorStreamEvent(kind="reset")
                emitted_any_delta = False

            chunks_text: list[str] = []
            finish: str | None = None
            block_reason: str | None = None
            returned_model: str | None = None
            usage = None
            stream_iter = None
            try:
                stream_iter = stream_method(model=candidate_model, contents=prompt, config=cfg)

                def _close_gemini_stream(active_stream: Any = stream_iter) -> None:
                    close_fn = getattr(active_stream, "close", None)
                    if callable(close_fn):
                        with contextlib.suppress(Exception):
                            close_fn()

                with _watch_cancel(cancel_event, _close_gemini_stream):
                    for chunk in stream_iter:
                        _check_cancelled(cancel_event)
                        candidates = getattr(chunk, "candidates", None)
                        chunk_finish = None
                        if candidates:
                            raw_cf = getattr(candidates[0], "finish_reason", None)
                            raw_cf = getattr(raw_cf, "value", raw_cf)
                            if isinstance(raw_cf, str) and raw_cf:
                                chunk_finish = raw_cf
                                finish = raw_cf
                        chunk_block = getattr(
                            getattr(chunk, "prompt_feedback", None), "block_reason", None
                        )
                        chunk_block = getattr(chunk_block, "value", chunk_block)
                        if isinstance(chunk_block, str) and chunk_block:
                            block_reason = chunk_block
                        chunk_model = getattr(chunk, "model_version", None)
                        if isinstance(chunk_model, str) and chunk_model:
                            returned_model = chunk_model
                        chunk_usage = getattr(chunk, "usage_metadata", None)
                        if chunk_usage is not None:
                            usage = chunk_usage
                        # Validate safety/block finish states BEFORE forwarding delta text.
                        if block_reason not in (None, "BLOCK_REASON_UNSPECIFIED") or (
                            chunk_finish is not None and chunk_finish not in ("STOP", "MAX_TOKENS")
                        ):
                            call["finish_reason"] = finish
                            call["block_reason"] = block_reason
                            logger.info("Gemini stream generation: %s", json.dumps(call))
                            raise AdvisorProviderError(
                                "Gemini stopped without completing the response",
                                code="PROVIDER_REQUEST_FAILED",
                                diagnostics=diagnostics,
                            )
                        try:
                            delta = getattr(chunk, "text", None) or ""
                        except Exception:
                            delta = ""
                        if isinstance(delta, str) and delta:
                            chunks_text.append(delta)
                            emitted_any_delta = True
                            yield AdvisorStreamEvent(kind="delta", delta=delta)
            except AdvisorRequestCancelledError:
                raise
            except AdvisorProviderError:
                raise
            except Exception as exc:
                _check_cancelled(cancel_event)
                code = _gemini_error_code(exc)
                failure = classify_model_error(exc)
                can_fallback = (
                    code == "PROVIDER_RATE_LIMITED"
                    and failure is not None
                    and failure.reason in {"quota", "rate_limit", "daily_quota"}
                )
                if can_fallback and failure is not None:
                    mark_model_failure(candidate_model, failure)
                    route_event = get_model_unavailable_event(
                        requested_model=requested_model,
                        skipped_model=candidate_model,
                        final_model=fallback_model or candidate_model,
                    )
                    if route_event:
                        route_event.error = _redact_sensitive_text(
                            failure.message, self.config.api_key
                        )
                    candidate_index += 1
                else:
                    code = "PROVIDER_CONTEXT_LIMIT" if _is_context_limit_error(str(exc)) else code
                last_error = AdvisorProviderError(
                    _redact_sensitive_text(exc, self.config.api_key),
                    code=code,
                    status_code={"PROVIDER_CONTEXT_LIMIT": 400, "PROVIDER_TIMEOUT": 504}.get(
                        code, 502
                    ),
                )
                call["error_code"] = code
                logger.info("Gemini stream generation: %s", json.dumps(call))
                if can_fallback:
                    continue
                if (
                    not explicit
                    and code == "PROVIDER_MODEL_NOT_FOUND"
                    and len(diagnostics) < GENERATION_MAX_ATTEMPTS
                ):
                    newer_route = self._route_without(
                        candidate_model, catalog_entries, model_routing_mode, purpose
                    )
                    if newer_route:
                        candidate_models = newer_route
                        requested_model = newer_route[0]
                        candidate_index = 0
                        route_event = None
                        continue
                break
            finally:
                close_stream = getattr(stream_iter, "close", None)
                if callable(close_stream):
                    try:
                        close_stream()
                    except Exception:
                        pass

            call["finish_reason"] = finish
            call["block_reason"] = block_reason
            call["returned_model"] = returned_model
            for field_name in (
                "prompt_token_count",
                "thoughts_token_count",
                "candidates_token_count",
            ):
                call[field_name] = _token_count(getattr(usage, field_name, None))
            if call["block_reason"] not in (None, "BLOCK_REASON_UNSPECIFIED") or call[
                "finish_reason"
            ] not in (None, "STOP", "MAX_TOKENS"):
                logger.info("Gemini stream generation: %s", json.dumps(call))
                raise AdvisorProviderError(
                    "Gemini stopped without completing the response",
                    code="PROVIDER_REQUEST_FAILED",
                    diagnostics=diagnostics,
                )
            response_text = "".join(chunks_text)
            call["returned_text_chars"] = len(response_text)
            logger.info("Gemini stream generation: %s", json.dumps(call))
            if call["finish_reason"] is None:
                last_error = AdvisorProviderError(
                    "Gemini stream ended unexpectedly before completion",
                    code="PROVIDER_INVALID_RESPONSE",
                )
                # EOF may follow a billable generation. Let the player retry.
                break
            if call["finish_reason"] == "MAX_TOKENS":
                last_error = AdvisorProviderError(
                    "Gemini reached the response length limit. Please request a shorter response.",
                    code="PROVIDER_INVALID_RESPONSE",
                )
                if response_text.strip() and purpose == "advisor":
                    partial = AdvisorGenerationResult(
                        text=response_text,
                        model=call["returned_model"] or candidate_model,
                        requested_model=requested_model,
                        provider=self.config.provider,
                        routing=route_event_payload(route_event),
                        completion=_completion_metadata(call, diagnostics, "truncated"),
                    )
                expand_output = True
                prompt = (
                    user_prompt
                    + "\n\nReturn a concise, complete response within the requested format."
                )
                continue
            if not response_text.strip():
                last_error = AdvisorProviderError(
                    "Gemini returned an empty response", code="PROVIDER_EMPTY_RESPONSE"
                )
                prompt = (
                    user_prompt
                    + "\n\nReturn a non-empty, complete response in the requested format."
                )
                continue
            result = AdvisorGenerationResult(
                text=response_text,
                model=call["returned_model"] or candidate_model,
                requested_model=requested_model,
                provider=self.config.provider,
                routing=route_event_payload(route_event),
                diagnostics=diagnostics,
                completion=_completion_metadata(
                    call, diagnostics, "complete" if finish == "STOP" else "unknown"
                ),
            )
            yield AdvisorStreamEvent(kind="done", result=result)
            return

        preserved = _preserve_partial(partial, last_error, diagnostics)
        yield AdvisorStreamEvent(kind="reset")
        if preserved.text:
            yield AdvisorStreamEvent(kind="delta", delta=preserved.text)
        yield AdvisorStreamEvent(kind="done", result=preserved)


def _compatible_client(timeout_seconds: float) -> httpx.Client:
    from backend.core.provider_transport import direct_client_args

    return httpx.Client(
        timeout=httpx.Timeout(timeout_seconds, connect=10.0),
        follow_redirects=False,
        **direct_client_args(httpx.create_ssl_context()),
    )


class OpenAICompatibleAdvisorGenerator:
    """OpenAI Chat Completions adapter used by local and hosted presets."""

    supports_live_text = True
    _sends_stream_options = True

    def __init__(
        self,
        *,
        config: AdvisorProviderConfig,
        client: httpx.Client | None = None,
        catalog: ModelCatalogCache | None = None,
    ):
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._client_lock = threading.Lock()
        self._last_shared_prompt: tuple[tuple[str, str, str], float] | None = None
        self._catalog = catalog if catalog is not None else ModelCatalogCache()

    def _load_catalog(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.config.api_key}"} if self.config.api_key else {}
        response = self.client.get(f"{self.config.base_url}/models", headers=headers, timeout=10.0)
        if not response.is_success:
            raise _compatible_http_error(response, self.config)
        return response.json().get("data")

    def _resolve_model(self, requested_model: str) -> tuple[str, list[dict[str, Any]] | None]:
        """Return the concrete model and the catalog it came from, if any."""
        try:
            family = selection_family(requested_model, self.config.provider)
        except ValueError as exc:
            raise AdvisorProviderError(
                str(exc), code="PROVIDER_MODEL_NOT_FOUND", status_code=400
            ) from exc
        if family is None:
            return requested_model, None

        try:
            entries = self._catalog.get(self._load_catalog)
        except AdvisorProviderError:
            raise
        except Exception as exc:
            raise AdvisorProviderError(
                "Could not refresh the model catalog. Try again or choose a specific model version.",
                code="PROVIDER_UNAVAILABLE",
            ) from exc
        candidates = stable_family_models(entries, self.config.provider, family)
        if not candidates:
            newer = self._catalog.newer_than(entries, self._load_catalog)
            if newer is not None:
                entries = newer
                candidates = stable_family_models(entries, self.config.provider, family)
        if not candidates:
            raise AdvisorProviderError(
                "No stable model is available in the selected family. Choose a different model.",
                code="PROVIDER_MODEL_NOT_FOUND",
                status_code=400,
            )
        return candidates[0]["id"], entries

    def _replacement_model(
        self,
        requested_model: str,
        failed_model: str,
        entries: list[dict[str, Any]] | None,
        error: AdvisorProviderError,
    ) -> str | None:
        """Return the latest-stable model if a newer list no longer has the failed one."""
        # Providers disagree on 400 or 404 for a removed ID, so the list decides.
        if entries is None or error.code not in {
            "PROVIDER_MODEL_NOT_FOUND",
            "PROVIDER_REQUEST_FAILED",
        }:
            return None
        newer = self._catalog.newer_than(
            entries, self._load_catalog, timeout=_REPLACEMENT_WAIT_SECONDS
        )
        if newer is None:
            return None
        family = selection_family(requested_model, self.config.provider)
        candidates = stable_family_models(newer, self.config.provider, family or "")
        if not candidates or any(entry["id"] == failed_model for entry in candidates):
            return None
        return candidates[0]["id"]

    @property
    def client(self) -> httpx.Client:
        """Lazily create one connection pool for this generator's lifetime."""
        with self._client_lock:
            if self._client is None:
                self._client = _compatible_client(self.config.timeout_seconds)
            return self._client

    def _shared_prefix_marker(
        self, model: str, system_prompt: str, prefix: str
    ) -> dict[str, Any] | None:
        """The marker for a prefix that is worth storing.

        Claude charges extra to store it, so only once a follow-up question has come
        within the time that it is kept. A single question costs no more than before.
        """
        marker = _prompt_cache_marker(self.config, model)
        if marker is None or "cache_control" not in marker:
            return marker
        prompt = (model, system_prompt, prefix)
        now = time.monotonic()
        with self._client_lock:
            last_prompt, last_sent = self._last_shared_prompt or (None, 0.0)
            self._last_shared_prompt = (prompt, now)
        is_follow_up = last_prompt == prompt and now - last_sent < _CLAUDE_PREFIX_LIFETIME_SECONDS
        return marker if is_follow_up else None

    def close(self) -> None:
        """Close the connection pool when this generator created it."""
        with self._client_lock:
            if self._owns_client and self._client is not None:
                self._client.close()
                self._client = None

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        on_text: LiveText | None = None,
        shared_prefix_chars: int = 0,
    ) -> AdvisorGenerationResult:
        del model_routing_mode, thinking_level
        if not self.config.is_configured:
            raise AdvisorProviderError(
                f"{self.config.display_name} is not fully configured",
                code="ADVISOR_PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )

        requested_model = str(model or self.config.model).strip()
        resolved_model, catalog_entries = self._resolve_model(requested_model)
        reasoning_effort = _openai_reasoning_effort(self.config, resolved_model, purpose)
        is_official_deepseek = _is_official_deepseek(self.config)
        deepseek_effort = _deepseek_reasoning_effort(self.config, resolved_model, purpose)
        token_limit_key = "max_completion_tokens" if reasoning_effort else "max_tokens"
        output_limit, retry_ceiling = generation_output_limits(
            self.config, resolved_model, purpose, max_output_tokens
        )
        effective_user_prompt = user_prompt
        if response_schema is not None:
            effective_user_prompt = _with_json_schema_instruction(
                user_prompt,
                response_schema=response_schema,
            )

        cache_marker = (
            self._shared_prefix_marker(
                resolved_model, system_prompt, effective_user_prompt[:shared_prefix_chars]
            )
            if shared_prefix_chars > 0
            else None
        )
        marker_removed = False

        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if self.config.provider == ADVISOR_PROVIDER_OPENROUTER:
            headers["HTTP-Referer"] = "https://github.com/gitmaan/stellaris-companion"
            headers["X-OpenRouter-Title"] = "Stellaris Companion"

        request_body: dict[str, Any] = {
            "model": resolved_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": _user_content(
                        effective_user_prompt, shared_prefix_chars, cache_marker
                    ),
                },
            ],
            token_limit_key: output_limit,
            "stream": False,
        }
        if reasoning_effort:
            request_body["reasoning_effort"] = reasoning_effort
        elif deepseek_effort:
            request_body["reasoning_effort"] = deepseek_effort
            if deepseek_effort == "none" and response_schema is None:
                request_body["temperature"] = temperature
        elif response_schema is None:
            request_body["temperature"] = temperature
        if response_schema is not None:
            if is_official_deepseek:
                request_body["response_format"] = {"type": "json_object"}
            else:
                request_body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": _structured_schema_name(response_schema, schema_name),
                        "strict": True,
                        "schema": _portable_json_schema(response_schema),
                    },
                }
            if self.config.provider == ADVISOR_PROVIDER_OPENROUTER:
                request_body["provider"] = {"require_parameters": True}

        schema_fallback_used = False
        diagnostics: list[dict[str, Any]] = []
        partial: AdvisorGenerationResult | None = None
        last_error = AdvisorProviderError(
            "The provider could not complete the response", code="PROVIDER_INVALID_RESPONSE"
        )
        for attempt in range(GENERATION_MAX_ATTEMPTS):
            call: dict[str, Any] = {
                "attempt": attempt + 1,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "output_limit": request_body[token_limit_key],
            }
            diagnostics.append(call)
            try:
                response = self._post_completion(on_text, headers, request_body)
                if not response.is_success:
                    last_error = _compatible_http_error(response, self.config)
                    call["error_code"] = last_error.code
                    drop_schema = (
                        "response_format" in request_body
                        and allow_schema_fallback
                        and last_error.code != "PROVIDER_CONTEXT_LIMIT"
                        and _should_retry_without_schema(response, provider=self.config.provider)
                    )
                    # OpenRouter's 404 for unsupported parameters is not about the model.
                    schema_unsupported = drop_schema and response.status_code == 404
                    if (
                        attempt + 1 < GENERATION_MAX_ATTEMPTS
                        and not schema_unsupported
                        and (
                            replacement := self._replacement_model(
                                requested_model, resolved_model, catalog_entries, last_error
                            )
                        )
                    ):
                        resolved_model = request_body["model"] = replacement
                        continue
                    if (
                        attempt + 1 < GENERATION_MAX_ATTEMPTS
                        and cache_marker
                        and _may_reject_marker(response, last_error)
                    ):
                        cache_marker = None
                        marker_removed = True
                        request_body["messages"][1]["content"] = effective_user_prompt
                        continue
                    if attempt + 1 < GENERATION_MAX_ATTEMPTS and drop_schema:
                        request_body.pop("response_format", None)
                        request_body.pop("provider", None)
                        schema_fallback_used = True
                        continue
                    if (
                        attempt + 1 < GENERATION_MAX_ATTEMPTS
                        and response.status_code in _TRANSIENT_HTTP_STATUS_CODES
                        and last_error.code != "PROVIDER_CONTEXT_LIMIT"
                    ):
                        call["transient_retry"] = True
                        time.sleep(_TRANSIENT_RETRY_DELAY_SECONDS)
                        continue
                    break

                if marker_removed:
                    _PROMPT_CACHE_MARKER_REJECTED.add((self.config.base_url, resolved_model))
                payload = response.json()
                choice = payload["choices"][0]
                if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
                    raise ValueError("Invalid message")
                response_text = _clean_answer(_content_to_text(choice["message"].get("content")))
                finish = choice.get("finish_reason")
                if finish is not None and not isinstance(finish, str):
                    raise ValueError("Invalid finish reason")
                call["finish_reason"] = finish[:64] if finish else None
                response_model = str(payload.get("model") or resolved_model)
                call["returned_model"] = response_model
                call["returned_text_chars"] = len(response_text)
                usage = payload.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                for source, target in (
                    ("prompt_tokens", "prompt_token_count"),
                    ("completion_tokens", "candidates_token_count"),
                ):
                    call[target] = _token_count(usage.get(source))
                details = usage.get("completion_tokens_details")
                details = details if isinstance(details, dict) else {}
                call["thoughts_token_count"] = _token_count(details.get("reasoning_tokens"))
                prompt_details = usage.get("prompt_tokens_details")
                prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
                cached_raw = prompt_details.get("cached_tokens")
                if cached_raw is None:
                    cached_raw = usage.get("prompt_cache_hit_tokens")
                call["cached_token_count"] = _token_count(cached_raw)
                prompt_chars = len(system_prompt) + len(
                    _delta_content_to_text(request_body["messages"][1].get("content"))
                )
                truncation = _detect_prompt_truncation(
                    provider=self.config.provider,
                    display_name=self.config.display_name,
                    prompt_chars=prompt_chars,
                    reported_prompt_tokens=call["prompt_token_count"],
                )
                if truncation is not None:
                    estimated_tokens, warning_text = truncation
                    call["prompt_truncation_suspected"] = True
                    call["estimated_prompt_tokens"] = estimated_tokens
                    call["prompt_truncation_warning"] = warning_text
                    logger.warning(
                        "Possible silent prompt truncation on %s (%s): reported=%s estimated=%s",
                        self.config.provider,
                        response_model,
                        call["prompt_token_count"],
                        estimated_tokens,
                    )
                finish_normalized = finish.strip().lower() if finish else None
                if choice["message"].get("refusal") or finish_normalized == "content_filter":
                    partial = None
                    raise AdvisorProviderError(
                        "The provider stopped without completing the response",
                        code="PROVIDER_REQUEST_FAILED",
                    )
                if finish_normalized in ("insufficient_system_resource", "aborted"):
                    partial = None
                    last_error = AdvisorProviderError(
                        f"{self.config.display_name} is temporarily overloaded and could not finish the response. Please try again.",
                        code="PROVIDER_UNAVAILABLE",
                        status_code=503,
                    )
                    call["error_code"] = last_error.code
                    if attempt + 1 < GENERATION_MAX_ATTEMPTS:
                        call["transient_retry"] = True
                        time.sleep(_TRANSIENT_RETRY_DELAY_SECONDS)
                        continue
                    break
                if finish_normalized not in (None, "", "stop", "end_turn", "eos", "length"):
                    partial = None
                    raise AdvisorProviderError(
                        "The provider returned an unsupported completion state",
                        code="PROVIDER_REQUEST_FAILED",
                    )
                status = (
                    "truncated"
                    if finish_normalized == "length"
                    else "complete"
                    if finish_normalized in {"stop", "end_turn", "eos"}
                    else "unknown"
                )
                result = AdvisorGenerationResult(
                    text=response_text,
                    model=response_model,
                    requested_model=requested_model,
                    provider=self.config.provider,
                    schema_fallback_used=schema_fallback_used,
                    diagnostics=diagnostics,
                    completion=_completion_metadata(call, diagnostics, status),
                )
                if finish_normalized == "length":
                    last_error = _length_limit_error(response_text)
                    if response_text.strip() and purpose == "advisor" and response_schema is None:
                        partial = result
                    request_body[token_limit_key] = min(
                        request_body[token_limit_key] * 2, retry_ceiling
                    )
                    request_body["messages"][1]["content"] = _user_content(
                        effective_user_prompt
                        + "\n\nReturn a shorter, complete response within the requested format.",
                        shared_prefix_chars,
                        cache_marker,
                    )
                    continue
                if not response_text.strip():
                    raise AdvisorProviderError(
                        f"{self.config.display_name} returned an empty response",
                        code="PROVIDER_EMPTY_RESPONSE",
                    )
                if response_schema is not None:
                    validate_structured_response(response_text, response_schema)
                return result
            except httpx.TimeoutException:
                last_error = AdvisorProviderError(
                    f"{self.config.display_name} timed out while generating a response",
                    code="PROVIDER_TIMEOUT",
                    status_code=504,
                )
                call["error_code"] = last_error.code
                break
            except httpx.RequestError:
                last_error = AdvisorProviderError(
                    f"Could not connect to {self.config.display_name}",
                    code="PROVIDER_UNAVAILABLE",
                    status_code=503,
                )
                call["error_code"] = last_error.code
                if attempt + 1 < GENERATION_MAX_ATTEMPTS:
                    call["transient_retry"] = True
                    time.sleep(_TRANSIENT_RETRY_DELAY_SECONDS)
                    continue
                break
            except (AdvisorProviderError, KeyError, IndexError, TypeError, ValueError) as exc:
                last_error = (
                    exc
                    if isinstance(exc, AdvisorProviderError)
                    else AdvisorProviderError(
                        f"{self.config.display_name} returned an invalid response",
                        code="PROVIDER_INVALID_RESPONSE",
                    )
                )
                call["error_code"] = last_error.code
                if last_error.code not in {"PROVIDER_INVALID_RESPONSE", "PROVIDER_EMPTY_RESPONSE"}:
                    break
                request_body["messages"][1]["content"] = _user_content(
                    effective_user_prompt
                    + "\n\nReturn a non-empty, complete response. Return only JSON when a schema is provided.",
                    shared_prefix_chars,
                    cache_marker,
                )
            finally:
                logger.info("%s generation: %s", self.config.provider, json.dumps(call))
        return _preserve_partial(partial, last_error, diagnostics)

    def _post_completion(
        self, on_text: LiveText | None, headers: dict[str, str], body: dict[str, Any]
    ) -> httpx.Response:
        """Make one call; with on_text, stream it and return the same response payload."""
        url = f"{self.config.base_url}/chat/completions"
        if on_text is not None and self.supports_live_text:
            on_text(None)
            stream_headers = {**headers, "Accept": "text/event-stream"}
            stream_body = {**body, "stream": True}
            if self._sends_stream_options:
                stream_body["stream_options"] = {"include_usage": True}
            response, accepted = self._stream_completion(on_text, url, stream_headers, stream_body)
            if (
                not accepted
                and "stream_options" in stream_body
                and response.status_code in (400, 422)
                and "stream_options" in (response.text or "").lower()
            ):
                # Only the usage report was refused, so live text still works without it.
                self._sends_stream_options = False
                del stream_body["stream_options"]
                response, accepted = self._stream_completion(
                    on_text, url, stream_headers, stream_body
                )
            # 406 and 501 are how some servers refuse streaming itself.
            if accepted or not (
                response.status_code in (406, 501)
                or _should_retry_without_schema(response, provider=self.config.provider)
            ):
                return response
            # The call was refused, not billed. Streaming is the reason only if the same
            # call works without it; the schema or prompt size can be refused as well.
            plain = self.client.post(url, headers=headers, json=body)
            self.supports_live_text = not plain.is_success
            return plain
        return self.client.post(url, headers=headers, json=body)

    def _stream_completion(
        self, on_text: LiveText, url: str, headers: dict[str, str], body: dict[str, Any]
    ) -> tuple[httpx.Response, bool]:
        """Return the answer and whether the server accepted the call.

        An error inside an accepted stream has its own status but may be billed,
        so it is not retried as a non-streaming call.
        """
        with self.client.stream("POST", url, headers=headers, json=body) as response:
            if not response.is_success:
                response.read()
                return response, False
            content_type = (response.headers.get("content-type") or "").lower()
            if "event-stream" not in content_type:
                # Some servers label their events as plain text, or not at all.
                response.read()
                if not response.text.lstrip().startswith(("data:", "event:", ":")):
                    return response, True
            return _read_completion_stream(response, on_text), True

    def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        shared_prefix_chars: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[AdvisorStreamEvent]:
        """Stream SSE deltas from OpenAI-compatible Chat Completions endpoints."""
        _check_cancelled(cancel_event)
        if response_schema is not None:
            result = self.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                model_routing_mode=model_routing_mode,
                thinking_level=thinking_level,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                purpose=purpose,
                response_schema=response_schema,
                schema_name=schema_name,
                allow_schema_fallback=allow_schema_fallback,
                shared_prefix_chars=shared_prefix_chars,
            )
            _check_cancelled(cancel_event)
            if result.text:
                yield AdvisorStreamEvent(kind="delta", delta=result.text)
            yield AdvisorStreamEvent(kind="done", result=result)
            return

        del model_routing_mode, thinking_level, schema_name, allow_schema_fallback
        if not self.config.is_configured:
            raise AdvisorProviderError(
                f"{self.config.display_name} is not fully configured",
                code="ADVISOR_PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )

        requested_model = str(model or self.config.model).strip()
        resolved_model, catalog_entries = self._resolve_model(requested_model)
        reasoning_effort = _openai_reasoning_effort(self.config, resolved_model, purpose)
        deepseek_effort = _deepseek_reasoning_effort(self.config, resolved_model, purpose)
        token_limit_key = "max_completion_tokens" if reasoning_effort else "max_tokens"
        output_limit, retry_ceiling = generation_output_limits(
            self.config, resolved_model, purpose, max_output_tokens
        )

        cache_marker = (
            self._shared_prefix_marker(
                resolved_model, system_prompt, user_prompt[:shared_prefix_chars]
            )
            if shared_prefix_chars > 0
            else None
        )
        marker_removed = False

        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if self.config.provider == ADVISOR_PROVIDER_OPENROUTER:
            headers["HTTP-Referer"] = "https://github.com/gitmaan/stellaris-companion"
            headers["X-OpenRouter-Title"] = "Stellaris Companion"

        request_body: dict[str, Any] = {
            "model": resolved_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": _user_content(user_prompt, shared_prefix_chars, cache_marker),
                },
            ],
            token_limit_key: output_limit,
        }
        request_body["stream"] = self.supports_live_text
        if not self.supports_live_text:
            headers["Accept"] = "application/json"
        if self.supports_live_text and self._sends_stream_options:
            # Request usage telemetry across all OpenAI-compatible servers (including
            # Ollama / LM Studio / Custom) so silent prompt-truncation detection works;
            # endpoints that reject `stream_options` fall back automatically on HTTP 400.
            request_body["stream_options"] = {"include_usage": True}

        if reasoning_effort:
            request_body["reasoning_effort"] = reasoning_effort
        elif deepseek_effort:
            request_body["reasoning_effort"] = deepseek_effort
            if deepseek_effort == "none":
                request_body["temperature"] = temperature
        else:
            request_body["temperature"] = temperature

        diagnostics: list[dict[str, Any]] = []
        partial: AdvisorGenerationResult | None = None
        emitted_any_delta = False
        last_error = AdvisorProviderError(
            "The provider could not complete the response", code="PROVIDER_INVALID_RESPONSE"
        )

        # Use a per-stream client when we own the transport so cancel_event can
        # close the TCP socket immediately even before the first response byte.
        dedicated_client = (
            _compatible_client(self.config.timeout_seconds)
            if (cancel_event is not None and self._owns_client)
            else None
        )
        active_client = dedicated_client if dedicated_client is not None else self.client

        def _close_dedicated_client() -> None:
            if dedicated_client is not None:
                with contextlib.suppress(Exception):
                    dedicated_client.close()

        try:
            with _watch_cancel(cancel_event, _close_dedicated_client):
                attempt = -1
                while attempt + 1 < GENERATION_MAX_ATTEMPTS:
                    attempt += 1
                    _check_cancelled(cancel_event)
                    call: dict[str, Any] = {
                        "attempt": attempt + 1,
                        "requested_model": requested_model,
                        "resolved_model": resolved_model,
                        "output_limit": request_body[token_limit_key],
                        "stream": request_body["stream"],
                    }
                    diagnostics.append(call)
                    if emitted_any_delta:
                        yield AdvisorStreamEvent(kind="reset")
                        emitted_any_delta = False

                    response_started = False
                    try:
                        with active_client.stream(
                            "POST",
                            f"{self.config.base_url}/chat/completions",
                            headers=headers,
                            json=request_body,
                        ) as response:
                            response_started = True
                            with _watch_cancel(cancel_event, response.close):
                                if not response.is_success:
                                    response.read()
                                    last_error = _compatible_http_error(response, self.config)
                                    call["error_code"] = last_error.code
                                    if attempt + 1 < GENERATION_MAX_ATTEMPTS and (
                                        replacement := self._replacement_model(
                                            requested_model,
                                            resolved_model,
                                            catalog_entries,
                                            last_error,
                                        )
                                    ):
                                        resolved_model = request_body["model"] = replacement
                                        continue
                                    err_lower = (response.text or "").lower()
                                    # A refused way of answering was never billed, so
                                    # it leaves the two generation calls untouched.
                                    if (
                                        "stream_options" in request_body
                                        and response.status_code in (400, 422)
                                        and "stream_options" in err_lower
                                    ):
                                        request_body.pop("stream_options", None)
                                        self._sends_stream_options = False
                                        diagnostics.pop()
                                        attempt -= 1
                                        continue
                                    # 406 and 501 are how some servers refuse streaming itself.
                                    if (
                                        request_body["stream"]
                                        and last_error.code != "PROVIDER_CONTEXT_LIMIT"
                                        and (
                                            response.status_code in (406, 501)
                                            or response.status_code in (400, 422)
                                            and _refuses_streaming(response)
                                        )
                                    ):
                                        request_body.pop("stream_options", None)
                                        request_body["stream"] = False
                                        headers["Accept"] = "application/json"
                                        diagnostics.pop()
                                        attempt -= 1
                                        continue
                                    if (
                                        attempt + 1 < GENERATION_MAX_ATTEMPTS
                                        and cache_marker
                                        and _may_reject_marker(response, last_error)
                                    ):
                                        cache_marker = None
                                        marker_removed = True
                                        request_body["messages"][1]["content"] = user_prompt
                                        continue
                                    if (
                                        attempt + 1 < GENERATION_MAX_ATTEMPTS
                                        and response.status_code in _TRANSIENT_HTTP_STATUS_CODES
                                        and last_error.code != "PROVIDER_CONTEXT_LIMIT"
                                    ):
                                        call["transient_retry"] = True
                                        _sleep_or_cancel(
                                            _TRANSIENT_RETRY_DELAY_SECONDS, cancel_event
                                        )
                                        continue
                                    break

                                if marker_removed:
                                    _PROMPT_CACHE_MARKER_REJECTED.add(
                                        (self.config.base_url, resolved_model)
                                    )
                                content_type = (response.headers.get("content-type") or "").lower()
                                chunks_text: list[str] = []
                                answer = _AnswerText()
                                finish: str | None = None
                                refusal_seen = False
                                saw_done_marker = False
                                is_json_fallback = False
                                response_model = resolved_model
                                usage: dict[str, Any] = {}

                                json_body: str | None = None
                                lines = _iter_sse_lines(response, cancel_event)
                                if "application/json" in content_type:
                                    json_body = response.read().decode("utf-8")
                                elif "event-stream" not in content_type:
                                    # Some servers label either kind of answer as plain text.
                                    first = next((line for line in lines if line.strip()), "")
                                    if first.lstrip().startswith("{"):
                                        json_body = "\n".join([first, *lines])
                                    else:
                                        lines = itertools.chain([first], lines)

                                if json_body is not None:
                                    is_json_fallback = True
                                    payload = json.loads(json_body)
                                    if payload.get("error") and not payload.get("choices"):
                                        raise AdvisorProviderError(
                                            _redact_sensitive_text(
                                                _stream_error_message(payload["error"]),
                                                self.config.api_key,
                                            ),
                                            code="PROVIDER_REQUEST_FAILED",
                                        )
                                    choice = payload["choices"][0]
                                    if not isinstance(choice, dict) or not isinstance(
                                        choice.get("message"), dict
                                    ):
                                        raise ValueError("Invalid message")
                                    if choice["message"].get("refusal"):
                                        refusal_seen = True
                                    raw_finish = choice.get("finish_reason")
                                    if raw_finish is not None and not isinstance(raw_finish, str):
                                        raise ValueError("Invalid finish reason")
                                    finish = raw_finish
                                    if payload.get("model"):
                                        response_model = str(payload["model"])
                                    if isinstance(payload.get("usage"), dict):
                                        usage = payload["usage"]
                                    finish_check = finish.strip().lower() if finish else None
                                    if refusal_seen or finish_check == "content_filter":
                                        partial = None
                                        raise AdvisorProviderError(
                                            "The provider stopped without completing the response",
                                            code="PROVIDER_REQUEST_FAILED",
                                        )
                                    if finish_check in ("insufficient_system_resource", "aborted"):
                                        partial = None
                                        raise AdvisorProviderError(
                                            f"{self.config.display_name} is temporarily overloaded and could not finish the response. Please try again.",
                                            code="PROVIDER_UNAVAILABLE",
                                            status_code=503,
                                        )
                                    if finish_check not in (
                                        None,
                                        "",
                                        "stop",
                                        "end_turn",
                                        "eos",
                                        "length",
                                    ):
                                        partial = None
                                        raise AdvisorProviderError(
                                            "The provider returned an unsupported completion state",
                                            code="PROVIDER_REQUEST_FAILED",
                                        )
                                    text_piece = _clean_answer(
                                        _content_to_text(choice["message"].get("content"))
                                    )
                                    if text_piece:
                                        chunks_text.append(text_piece)
                                        emitted_any_delta = True
                                        yield AdvisorStreamEvent(kind="delta", delta=text_piece)
                                else:
                                    data_lines: list[str] = []

                                    def _consume_event(
                                        raw_lines: list[str],
                                        output: list[str],
                                        cleaner: _AnswerText = answer,
                                    ) -> tuple[
                                        str | None,
                                        bool,
                                        str | None,
                                        str | None,
                                        dict[str, Any] | None,
                                        bool,
                                    ]:
                                        data_str = "\n".join(raw_lines).strip()
                                        if not data_str:
                                            return None, False, None, None, None, False
                                        if data_str == "[DONE]":
                                            return None, False, None, None, None, True
                                        event_obj = json.loads(data_str)
                                        if not isinstance(event_obj, dict):
                                            return None, False, None, None, None, False
                                        if error := event_obj.get("error"):
                                            # Only explicit upstream failures can preserve
                                            # an interrupted reply. Refusals and unknown
                                            # failures keep the standard error path.
                                            interrupted = (
                                                isinstance(error, dict)
                                                and _upstream_interruption(error)
                                                and any(chunk.strip() for chunk in output)
                                            )
                                            raise AdvisorProviderError(
                                                _redact_sensitive_text(
                                                    _stream_error_message(error),
                                                    self.config.api_key,
                                                ),
                                                code="PROVIDER_STREAM_INTERRUPTED"
                                                if interrupted
                                                else "PROVIDER_REQUEST_FAILED",
                                            )
                                        ev_model = (
                                            str(event_obj["model"])
                                            if isinstance(event_obj.get("model"), str)
                                            and event_obj["model"]
                                            else None
                                        )
                                        ev_usage = (
                                            event_obj["usage"]
                                            if isinstance(event_obj.get("usage"), dict)
                                            else None
                                        )
                                        choices = event_obj.get("choices")
                                        ev_delta: str | None = None
                                        ev_refusal = False
                                        ev_finish: str | None = None
                                        if isinstance(choices, list) and choices:
                                            choice0 = choices[0]
                                            if isinstance(choice0, dict):
                                                delta_obj = choice0.get("delta")
                                                if isinstance(delta_obj, dict):
                                                    if delta_obj.get("refusal"):
                                                        ev_refusal = True
                                                    content_part = delta_obj.get("content")
                                                    if content_part is not None:
                                                        piece = cleaner.feed(
                                                            _delta_content_to_text(content_part)
                                                        )
                                                        if piece:
                                                            ev_delta = piece
                                                raw_fr = choice0.get("finish_reason")
                                                if isinstance(raw_fr, str) and raw_fr:
                                                    ev_finish = raw_fr
                                        return (
                                            ev_delta,
                                            ev_refusal,
                                            ev_finish,
                                            ev_model,
                                            ev_usage,
                                            False,
                                        )

                                    def _check_frame_terminal(
                                        ev_refusal: bool, ev_finish: str | None
                                    ) -> None:
                                        nonlocal partial
                                        norm = ev_finish.strip().lower() if ev_finish else None
                                        if ev_refusal or norm == "content_filter":
                                            partial = None
                                            raise AdvisorProviderError(
                                                "The provider stopped without completing the response",
                                                code="PROVIDER_REQUEST_FAILED",
                                            )
                                        if norm in ("insufficient_system_resource", "aborted"):
                                            partial = None
                                            raise AdvisorProviderError(
                                                f"{self.config.display_name} is temporarily overloaded and could not finish the response. Please try again.",
                                                code="PROVIDER_UNAVAILABLE",
                                                status_code=503,
                                            )
                                        if norm not in (
                                            None,
                                            "",
                                            "stop",
                                            "end_turn",
                                            "eos",
                                            "length",
                                        ):
                                            partial = None
                                            raise AdvisorProviderError(
                                                "The provider returned an unsupported completion state",
                                                code="PROVIDER_REQUEST_FAILED",
                                            )

                                    for line in lines:
                                        if line == "":
                                            if data_lines:
                                                (
                                                    ev_delta,
                                                    ev_refusal,
                                                    ev_finish,
                                                    ev_model,
                                                    ev_usage,
                                                    is_done,
                                                ) = _consume_event(data_lines, chunks_text)
                                                data_lines = []
                                                if is_done:
                                                    saw_done_marker = True
                                                    break
                                                if ev_model:
                                                    response_model = ev_model
                                                if ev_usage:
                                                    usage = ev_usage
                                                if ev_refusal:
                                                    refusal_seen = True
                                                if ev_finish:
                                                    finish = ev_finish
                                                # Check refusal/filter BEFORE forwarding delta text.
                                                _check_frame_terminal(ev_refusal, ev_finish)
                                                if ev_delta:
                                                    chunks_text.append(ev_delta)
                                                    emitted_any_delta = True
                                                    yield AdvisorStreamEvent(
                                                        kind="delta", delta=ev_delta
                                                    )
                                            continue
                                        if line.startswith("data:"):
                                            data_lines.append(line[5:].lstrip(" "))
                                    if not saw_done_marker and data_lines:
                                        # An event cut off half-way is an interrupted answer,
                                        # not an invalid one that could be asked for again.
                                        try:
                                            if "\n".join(data_lines).strip() != "[DONE]":
                                                json.loads("\n".join(data_lines))
                                        except ValueError:
                                            data_lines = []
                                    if not saw_done_marker and data_lines:
                                        (
                                            ev_delta,
                                            ev_refusal,
                                            ev_finish,
                                            ev_model,
                                            ev_usage,
                                            is_done,
                                        ) = _consume_event(data_lines, chunks_text)
                                        if is_done:
                                            saw_done_marker = True
                                        else:
                                            if ev_model:
                                                response_model = ev_model
                                            if ev_usage:
                                                usage = ev_usage
                                            if ev_refusal:
                                                refusal_seen = True
                                            if ev_finish:
                                                finish = ev_finish
                                            _check_frame_terminal(ev_refusal, ev_finish)
                                            if ev_delta:
                                                chunks_text.append(ev_delta)
                                                emitted_any_delta = True
                                                yield AdvisorStreamEvent(
                                                    kind="delta", delta=ev_delta
                                                )

                        if rest := answer.feed("", final=True):
                            chunks_text.append(rest)
                            emitted_any_delta = True
                            yield AdvisorStreamEvent(kind="delta", delta=rest)
                        if not request_body["stream"]:
                            self.supports_live_text = False
                        response_text = "".join(chunks_text).strip()
                        call["finish_reason"] = finish[:64] if finish else None
                        call["returned_model"] = response_model
                        call["returned_text_chars"] = len(response_text)
                        for source, target in (
                            ("prompt_tokens", "prompt_token_count"),
                            ("completion_tokens", "candidates_token_count"),
                        ):
                            call[target] = _token_count(usage.get(source))
                        details = usage.get("completion_tokens_details")
                        details = details if isinstance(details, dict) else {}
                        call["thoughts_token_count"] = _token_count(details.get("reasoning_tokens"))
                        prompt_chars = len(system_prompt) + len(
                            _delta_content_to_text(request_body["messages"][1].get("content"))
                        )
                        truncation = _detect_prompt_truncation(
                            provider=self.config.provider,
                            display_name=self.config.display_name,
                            prompt_chars=prompt_chars,
                            reported_prompt_tokens=call["prompt_token_count"],
                        )
                        if truncation is not None:
                            estimated_tokens, warning_text = truncation
                            call["prompt_truncation_suspected"] = True
                            call["estimated_prompt_tokens"] = estimated_tokens
                            call["prompt_truncation_warning"] = warning_text
                            logger.warning(
                                "Possible silent prompt truncation on %s (%s): reported=%s estimated=%s",
                                self.config.provider,
                                response_model,
                                call["prompt_token_count"],
                                estimated_tokens,
                            )

                        finish_normalized = finish.strip().lower() if finish else None
                        if refusal_seen or finish_normalized == "content_filter":
                            partial = None
                            raise AdvisorProviderError(
                                "The provider stopped without completing the response",
                                code="PROVIDER_REQUEST_FAILED",
                            )
                        if finish_normalized in ("insufficient_system_resource", "aborted"):
                            partial = None
                            raise AdvisorProviderError(
                                f"{self.config.display_name} is temporarily overloaded and could not finish the response. Please try again.",
                                code="PROVIDER_UNAVAILABLE",
                                status_code=503,
                            )
                        if finish_normalized not in (
                            None,
                            "",
                            "stop",
                            "end_turn",
                            "eos",
                            "length",
                        ):
                            partial = None
                            raise AdvisorProviderError(
                                "The provider returned an unsupported completion state",
                                code="PROVIDER_REQUEST_FAILED",
                            )
                        if (
                            not is_json_fallback
                            and finish_normalized is None
                            and not saw_done_marker
                        ):
                            last_error = AdvisorProviderError(
                                f"{self.config.display_name} stream ended unexpectedly before completion",
                                code="PROVIDER_INVALID_RESPONSE",
                            )
                            call["error_code"] = last_error.code
                            break
                        status = (
                            "truncated"
                            if finish_normalized == "length"
                            else "complete"
                            if finish_normalized in {"stop", "end_turn", "eos"}
                            else "unknown"
                        )
                        result = AdvisorGenerationResult(
                            text=response_text,
                            model=response_model,
                            requested_model=requested_model,
                            provider=self.config.provider,
                            schema_fallback_used=False,
                            diagnostics=diagnostics,
                            completion=_completion_metadata(call, diagnostics, status),
                        )
                        if finish_normalized == "length":
                            last_error = _length_limit_error(response_text)
                            if response_text.strip() and purpose == "advisor":
                                partial = result
                            request_body[token_limit_key] = min(
                                request_body[token_limit_key] * 2, retry_ceiling
                            )
                            request_body["messages"][1]["content"] = _user_content(
                                user_prompt
                                + "\n\nReturn a shorter, complete response within the requested format.",
                                shared_prefix_chars,
                                cache_marker,
                            )
                            continue
                        if not response_text.strip():
                            raise AdvisorProviderError(
                                f"{self.config.display_name} returned an empty response",
                                code="PROVIDER_EMPTY_RESPONSE",
                            )
                        yield AdvisorStreamEvent(kind="done", result=result)
                        return
                    except AdvisorRequestCancelledError:
                        raise
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        _check_cancelled(cancel_event)
                        timed_out = isinstance(exc, httpx.ConnectTimeout)
                        last_error = AdvisorProviderError(
                            f"Could not connect to {self.config.display_name}",
                            code="PROVIDER_TIMEOUT" if timed_out else "PROVIDER_UNAVAILABLE",
                            status_code=504 if timed_out else 503,
                        )
                        call["error_code"] = last_error.code
                        # A connect failure before headers cannot have started
                        # generation. Never replay an established stream.
                        if response_started or attempt + 1 >= GENERATION_MAX_ATTEMPTS:
                            break
                        call["transient_retry"] = True
                        _sleep_or_cancel(_TRANSIENT_RETRY_DELAY_SECONDS, cancel_event)
                        continue
                    except httpx.TimeoutException:
                        _check_cancelled(cancel_event)
                        last_error = AdvisorProviderError(
                            f"{self.config.display_name} timed out while generating a response",
                            code="PROVIDER_TIMEOUT",
                            status_code=504,
                        )
                        call["error_code"] = last_error.code
                        break
                    except (
                        AdvisorProviderError,
                        KeyError,
                        IndexError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        _check_cancelled(cancel_event)
                        last_error = (
                            exc
                            if isinstance(exc, AdvisorProviderError)
                            else AdvisorProviderError(
                                f"{self.config.display_name} returned an invalid response",
                                code="PROVIDER_INVALID_RESPONSE",
                            )
                        )
                        call["error_code"] = last_error.code
                        # A completed whitespace-only reply qualifies for the
                        # same one-time repair as an empty reply.
                        if last_error.code != "PROVIDER_EMPTY_RESPONSE" and (
                            emitted_any_delta or last_error.code != "PROVIDER_INVALID_RESPONSE"
                        ):
                            break
                        request_body["messages"][1]["content"] = _user_content(
                            user_prompt + "\n\nReturn a non-empty, complete response.",
                            shared_prefix_chars,
                            cache_marker,
                        )
                    except (httpx.RequestError, RuntimeError):
                        _check_cancelled(cancel_event)
                        last_error = AdvisorProviderError(
                            f"Could not connect to {self.config.display_name}",
                            code="PROVIDER_UNAVAILABLE",
                            status_code=503,
                        )
                        call["error_code"] = last_error.code
                        # A dropped connection does not prove that the
                        # provider rejected the request before billing it.
                        break
                    finally:
                        logger.info(
                            "%s stream generation: %s", self.config.provider, json.dumps(call)
                        )
        finally:
            _close_dedicated_client()

        preserved = _preserve_partial(partial, last_error, diagnostics)
        yield AdvisorStreamEvent(kind="reset")
        if preserved.text:
            yield AdvisorStreamEvent(kind="delta", delta=preserved.text)
        yield AdvisorStreamEvent(kind="done", result=preserved)


class ChatGPTAdvisorGenerator:
    """Use the desktop OAuth owner for Responses inference and completed output."""

    supports_live_text = True

    def __init__(self, *, config: AdvisorProviderConfig, client: httpx.Client | None = None):
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._client_lock = threading.Lock()

    def _get_or_create_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                # The desktop bridge is HTTP-only. Skip loading CA files, but
                # keep TLS verification enabled so unexpected HTTPS fails closed.
                self._client = httpx.Client(
                    timeout=self.config.timeout_seconds + 10,
                    follow_redirects=False,
                    trust_env=False,
                    verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
                )
            return self._client

    def close(self) -> None:
        """Close the pooled HTTP client when owned by this generator."""
        with self._client_lock:
            if self._owns_client and self._client is not None:
                self._client.close()
                self._client = None

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        on_text: LiveText | None = None,
    ) -> AdvisorGenerationResult:
        del model_routing_mode, thinking_level, temperature, max_output_tokens
        if not self.config.is_configured:
            raise AdvisorProviderError(
                "Connect ChatGPT in Settings to continue.",
                code="ADVISOR_PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )
        requested_model = model or self.config.model
        body: dict[str, Any] = {
            "instructions": system_prompt,
            "input": user_prompt,
            "purpose": purpose,
        }
        # The desktop owns the saved selection. Leaving it out for normal
        # requests lets model switches take effect without a backend restart.
        if model:
            body["model"] = model
        if response_schema:
            body["input"] = _with_json_schema_instruction(
                user_prompt, response_schema=response_schema
            )
            body["schema"] = _portable_json_schema(response_schema)
            body["schemaName"] = _structured_schema_name(response_schema, schema_name)
            body["allowSchemaFallback"] = allow_schema_fallback
        try:
            response = self._post_generation(on_text, body)
            payload = response.json()
        except (httpx.RequestError, ValueError, OSError) as exc:
            raise AdvisorProviderError(
                "ChatGPT is temporarily unavailable. Please try again.",
                code="CHATGPT_UNAVAILABLE",
                status_code=503,
            ) from exc
        if not response.is_success:
            allowed_codes = {
                "CHATGPT_LIMIT",
                "CHATGPT_RECONNECT",
                "CHATGPT_PERMISSION",
                "CHATGPT_INELIGIBLE",
                "CHATGPT_UNAVAILABLE",
                "CHATGPT_CANCELLED",
                "CHATGPT_INVALID_RESPONSE",
                "CHATGPT_MODEL",
                "PROVIDER_CONTEXT_LIMIT",
            }
            code = payload.get("code") if isinstance(payload, dict) else None
            if code not in allowed_codes:
                code = "CHATGPT_UNAVAILABLE"
            raise AdvisorProviderError(
                "ChatGPT could not complete this request. Please try again or check your connection in Settings.",
                code=code,
                status_code=response.status_code,
            )
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("text"), str)
            or not payload["text"].strip()
        ):
            raise AdvisorProviderError(
                "ChatGPT did not finish the response. Please try again.",
                code="CHATGPT_INVALID_RESPONSE",
            )
        raw_usage = payload.get("usage")
        completion_data: dict[str, Any] = {
            "status": "complete",
            "finish_reason": "response.completed",
            "attempts": 2 if payload.get("schemaFallbackUsed") is True else 1,
            "recovered": payload.get("schemaFallbackUsed") is True,
            "returned_text_chars": len(payload["text"]),
        }
        if isinstance(raw_usage, dict):
            input_details = raw_usage.get("input_tokens_details")
            input_details = input_details if isinstance(input_details, dict) else {}
            output_details = raw_usage.get("output_tokens_details")
            output_details = output_details if isinstance(output_details, dict) else {}
            usage_payload: dict[str, Any] = {
                "input_tokens": _token_count(raw_usage.get("input_tokens")),
                "output_tokens": _token_count(raw_usage.get("output_tokens")),
                "reasoning_tokens": _token_count(output_details.get("reasoning_tokens")),
            }
            cached_tokens = _token_count(input_details.get("cached_tokens"))
            if cached_tokens is not None:
                usage_payload["cached_tokens"] = cached_tokens
            completion_data["usage"] = usage_payload
        return AdvisorGenerationResult(
            text=payload["text"],
            model=payload.get("model") or requested_model,
            requested_model=payload.get("model") or requested_model,
            provider=ADVISOR_PROVIDER_CHATGPT,
            schema_fallback_used=payload.get("schemaFallbackUsed") is True,
            completion=completion_data,
        )

    def _post_generation(self, on_text: LiveText | None, body: dict[str, Any]) -> httpx.Response:
        """Make one call; with on_text, stream it and return the same response payload."""
        client = self._get_or_create_client()
        headers = {"Authorization": f"Bearer {self.config.api_key}"}
        if on_text is not None and self.supports_live_text:
            on_text(None)
            event = ""
            with client.stream(
                "POST", f"{self.config.base_url}/generate-stream", json=body, headers=headers
            ) as response:
                if response.status_code != 404:
                    if not response.is_success:
                        response.read()
                        return response
                    for line in _iter_sse_lines(response, None):
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:"):
                            payload = json.loads(line[5:])
                            if event == "delta":
                                on_text(str(payload.get("delta") or ""))
                            elif event == "reset":
                                on_text(None)
                            elif event == "done":
                                return httpx.Response(200, json=payload)
                            elif event == "error":
                                status = _token_count(payload.get("status")) or 503
                                return httpx.Response(status, json=payload)
                    raise httpx.RemoteProtocolError("Stream ended before it was complete")
            self.supports_live_text = False
        return client.post(f"{self.config.base_url}/generate", json=body, headers=headers)

    def generate_stream(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        model: str | None = None,
        model_routing_mode: str | None = None,
        thinking_level: str = "dynamic",
        temperature: float = 1.0,
        max_output_tokens: int | None = None,
        purpose: str = "advisor",
        response_schema: type[BaseModel] | None = None,
        schema_name: str | None = None,
        allow_schema_fallback: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[AdvisorStreamEvent]:
        """Stream incremental text deltas from the local ChatGPT bridge."""
        _check_cancelled(cancel_event)
        if response_schema is not None:
            result = self.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                model_routing_mode=model_routing_mode,
                thinking_level=thinking_level,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                purpose=purpose,
                response_schema=response_schema,
                schema_name=schema_name,
                allow_schema_fallback=allow_schema_fallback,
            )
            _check_cancelled(cancel_event)
            if result.text:
                yield AdvisorStreamEvent(kind="delta", delta=result.text)
            yield AdvisorStreamEvent(kind="done", result=result)
            return

        del model_routing_mode, thinking_level, temperature, max_output_tokens
        del schema_name, allow_schema_fallback
        if not self.config.is_configured:
            raise AdvisorProviderError(
                "Connect ChatGPT in Settings to continue.",
                code="ADVISOR_PROVIDER_NOT_CONFIGURED",
                status_code=400,
            )
        requested_model = model or self.config.model
        body: dict[str, Any] = {
            "instructions": system_prompt,
            "input": user_prompt,
            "purpose": purpose,
        }
        if model:
            body["model"] = model
        allowed_codes = {
            "CHATGPT_LIMIT",
            "CHATGPT_RECONNECT",
            "CHATGPT_PERMISSION",
            "CHATGPT_INELIGIBLE",
            "CHATGPT_UNAVAILABLE",
            "CHATGPT_CANCELLED",
            "CHATGPT_INVALID_RESPONSE",
            "CHATGPT_MODEL",
            "PROVIDER_CONTEXT_LIMIT",
        }
        fallback_non_stream = False
        dedicated_client = (
            # Same as the pooled client: the bridge is on loopback, so never send
            # it (or its token) through a proxy from the environment.
            httpx.Client(
                timeout=httpx.Timeout(self.config.timeout_seconds, connect=10.0),
                follow_redirects=False,
                trust_env=False,
                verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
            )
            if (cancel_event is not None and self._owns_client)
            else None
        )

        def _close_chatgpt_client() -> None:
            if dedicated_client is not None:
                with contextlib.suppress(Exception):
                    dedicated_client.close()

        try:
            client = (
                dedicated_client if dedicated_client is not None else self._get_or_create_client()
            )
            with _watch_cancel(cancel_event, _close_chatgpt_client):
                with client.stream(
                    "POST",
                    f"{self.config.base_url}/generate-stream",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {self.config.api_key}",
                        "Accept": "text/event-stream",
                    },
                ) as response:
                    with _watch_cancel(cancel_event, response.close):
                        if response.status_code == 404:
                            fallback_non_stream = True
                        elif not response.is_success:
                            raw = response.read()
                            payload = {}
                            try:
                                payload = json.loads(raw.decode("utf-8"))
                            except Exception:
                                payload = {}
                            code = payload.get("code") if isinstance(payload, dict) else None
                            if code not in allowed_codes:
                                code = "CHATGPT_UNAVAILABLE"
                            raise AdvisorProviderError(
                                "ChatGPT could not complete this request. Please try again or check your connection in Settings.",
                                code=code,
                                status_code=response.status_code,
                            )
                        else:
                            event_name = "message"
                            data_lines: list[str] = []
                            done_payload: dict[str, Any] | None = None

                            def _dispatch_bridge_event(
                                ev_type: str, lines_buf: list[str]
                            ) -> tuple[str | None, bool, dict[str, Any] | None]:
                                raw_data = "\n".join(lines_buf).strip()
                                if not raw_data:
                                    return None, False, None
                                parsed = json.loads(raw_data)
                                if not isinstance(parsed, dict):
                                    return None, False, None
                                if ev_type == "delta":
                                    d = parsed.get("delta")
                                    return (d if isinstance(d, str) and d else None), False, None
                                if ev_type == "reset":
                                    return None, True, None
                                if ev_type == "done":
                                    return None, False, parsed
                                if ev_type == "error":
                                    code = parsed.get("code")
                                    if code not in allowed_codes:
                                        code = "CHATGPT_UNAVAILABLE"
                                    status_val = parsed.get("status")
                                    status_code = (
                                        int(status_val)
                                        if isinstance(status_val, int) and 400 <= status_val <= 599
                                        else 503
                                    )
                                    raise AdvisorProviderError(
                                        "ChatGPT could not complete this request. Please try again or check your connection in Settings.",
                                        code=code,
                                        status_code=status_code,
                                    )
                                return None, False, None

                            for line in _iter_sse_lines(response, cancel_event):
                                if line == "":
                                    if data_lines:
                                        delta, is_reset, maybe_done = _dispatch_bridge_event(
                                            event_name, data_lines
                                        )
                                        event_name = "message"
                                        data_lines = []
                                        if is_reset:
                                            yield AdvisorStreamEvent(kind="reset")
                                        elif delta:
                                            yield AdvisorStreamEvent(kind="delta", delta=delta)
                                        elif maybe_done is not None:
                                            done_payload = maybe_done
                                            break
                                    continue
                                if line.startswith("event:"):
                                    event_name = line[6:].strip() or "message"
                                elif line.startswith("data:"):
                                    data_lines.append(line[5:].lstrip(" "))
                            if done_payload is None and data_lines:
                                delta, is_reset, maybe_done = _dispatch_bridge_event(
                                    event_name, data_lines
                                )
                                if is_reset:
                                    yield AdvisorStreamEvent(kind="reset")
                                elif delta:
                                    yield AdvisorStreamEvent(kind="delta", delta=delta)
                                elif maybe_done is not None:
                                    done_payload = maybe_done

                            if (
                                done_payload is None
                                or not isinstance(done_payload.get("text"), str)
                                or not done_payload["text"].strip()
                            ):
                                raise AdvisorProviderError(
                                    "ChatGPT did not finish the response. Please try again.",
                                    code="CHATGPT_INVALID_RESPONSE",
                                )
                            result = AdvisorGenerationResult(
                                text=done_payload["text"],
                                model=done_payload.get("model") or requested_model,
                                requested_model=done_payload.get("model") or requested_model,
                                provider=ADVISOR_PROVIDER_CHATGPT,
                                schema_fallback_used=done_payload.get("schemaFallbackUsed") is True,
                                completion={
                                    "status": "complete",
                                    "finish_reason": "response.completed",
                                    "attempts": 2
                                    if done_payload.get("schemaFallbackUsed") is True
                                    else 1,
                                    "recovered": done_payload.get("schemaFallbackUsed") is True,
                                    "returned_text_chars": len(done_payload["text"]),
                                },
                            )
                            yield AdvisorStreamEvent(kind="done", result=result)
                            return
        except AdvisorRequestCancelledError:
            raise
        except AdvisorProviderError:
            raise
        except (httpx.RequestError, ValueError, OSError, RuntimeError) as exc:
            _check_cancelled(cancel_event)
            raise AdvisorProviderError(
                "ChatGPT is temporarily unavailable. Please try again.",
                code="CHATGPT_UNAVAILABLE",
                status_code=503,
            ) from exc
        finally:
            _close_chatgpt_client()

        if fallback_non_stream:
            result = self.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                model=model,
                purpose=purpose,
            )
            _check_cancelled(cancel_event)
            if result.text:
                yield AdvisorStreamEvent(kind="delta", delta=result.text)
            yield AdvisorStreamEvent(kind="done", result=result)


def create_advisor_generator(
    *,
    config: AdvisorProviderConfig,
    gemini_client: Any | None = None,
    catalog: ModelCatalogCache | None = None,
) -> AdvisorGenerator | None:
    """Create the configured generator, or None when required settings are missing."""
    if not config.is_configured:
        return None
    if config.provider == ADVISOR_PROVIDER_GEMINI:
        if gemini_client is None:
            return None
        return GeminiAdvisorGenerator(config=config, client=gemini_client, catalog=catalog)
    if config.provider == ADVISOR_PROVIDER_CHATGPT:
        return ChatGPTAdvisorGenerator(config=config)
    return OpenAICompatibleAdvisorGenerator(config=config, catalog=catalog)


class SharedProviderPool:
    """Process-local cache reusing provider clients and ModelCatalogCache across Chronicle calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._config: AdvisorProviderConfig | None = None
        self._generator: AdvisorGenerator | None = None
        self._catalog: ModelCatalogCache | None = None
        self._retired: list[AdvisorGenerator] = []

    def get(
        self,
        config: AdvisorProviderConfig,
        *,
        gemini_client_factory: Any | None = None,
    ) -> AdvisorGenerator | None:
        if not config.is_configured:
            return None
        with self._lock:
            if self._generator is not None and self._config == config:
                return self._generator
            old = self._generator
            self._generator = None
            self._config = None
            self._catalog = ModelCatalogCache()
            gemini_client = None
            if config.provider == ADVISOR_PROVIDER_GEMINI:
                if callable(gemini_client_factory):
                    gemini_client = gemini_client_factory(config.api_key)
                else:
                    gemini_client = LazyGeminiClient(config.api_key, config.timeout_seconds)
            generator = create_advisor_generator(
                config=config,
                gemini_client=gemini_client,
                catalog=self._catalog,
            )
            if generator is not None:
                self._config = config
                self._generator = generator
            if old is not None:
                # Defer closing replaced generators until pool.close() so in-flight
                # requests holding a reference to their HTTP client are never interrupted.
                self._retired.append(old)
        return generator

    def close(self) -> None:
        with self._lock:
            to_close: list[AdvisorGenerator] = []
            if self._generator is not None:
                to_close.append(self._generator)
            to_close.extend(self._retired)
            self._retired.clear()
            self._generator = None
            self._config = None
            self._catalog = None
        for item in to_close:
            close = getattr(item, "close", None)
            if callable(close):
                close()


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _upstream_interruption(error: dict[str, Any]) -> bool:
    # A generic type (e.g. api_error) can accompany a specific status code.
    # Unknown failures and refusals must still clear any partial content.
    kinds = {str(error.get(key) or "").strip().lower() for key in ("type", "code")}
    kinds -= {"", "error", "api_error"}
    return bool(kinds) and kinds <= {
        "500",
        "502",
        "503",
        "504",
        "server_error",
        "upstream_error",
        "internal_server_error",
        "service_unavailable",
        "timeout",
    }


def _compatible_http_error(
    response: httpx.Response, config: AdvisorProviderConfig
) -> AdvisorProviderError:
    message = _redact_sensitive_text(_compatible_error_message(response), config.api_key)
    if response.status_code == 413 or _is_context_limit_error(message):
        return AdvisorProviderError(
            f"The selected {config.display_name} model cannot fit the current campaign "
            "briefing in its context window",
            code="PROVIDER_CONTEXT_LIMIT",
            status_code=400,
        )
    code = {
        401: "PROVIDER_AUTH_FAILED",
        403: "PROVIDER_AUTH_FAILED",
        402: "PROVIDER_BILLING_FAILED",
        408: "PROVIDER_TIMEOUT",
        504: "PROVIDER_TIMEOUT",
        429: "PROVIDER_RATE_LIMITED",
        404: "PROVIDER_MODEL_NOT_FOUND",
        500: "PROVIDER_UNAVAILABLE",
        502: "PROVIDER_UNAVAILABLE",
        503: "PROVIDER_UNAVAILABLE",
    }.get(response.status_code, "PROVIDER_REQUEST_FAILED")
    return AdvisorProviderError(f"{config.display_name}: {message}", code=code)


def _compatible_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text.strip()[:500] or f"HTTP {response.status_code}"
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error.get("detail")
        if message:
            return str(message)[:500]
    if error:
        return str(error)[:500]
    return f"HTTP {response.status_code}"


def _redact_sensitive_text(value: Any, *secrets: str, limit: int = 500) -> str:
    message = str(value)
    candidates = {
        candidate
        for secret in secrets
        for candidate in (str(secret or ""), str(secret or "").strip())
        if candidate
    }
    for candidate in sorted(candidates, key=len, reverse=True):
        message = message.replace(candidate, "[redacted]")
    return message[:limit]


def _is_context_limit_error(message: str) -> bool:
    normalized = " ".join(str(message or "").lower().replace("_", " ").split())
    markers = (
        "context length",
        "context window",
        "maximum context",
        "too many tokens",
        "token limit",
        "prompt is too long",
        "input is too long",
        "request is too large",
        "exceeds the model's context",
        "exceeds this model's context",
    )
    return any(marker in normalized for marker in markers)


def _gemini_error_code(error: Exception | str) -> str:
    message = str(error)
    status = getattr(error, "code", None) or getattr(error, "status_code", None)
    if isinstance(error, (httpx.TimeoutException, TimeoutError)) or status in {408, 504}:
        return "PROVIDER_TIMEOUT"
    if isinstance(error, httpx.RequestError) or status in {500, 502, 503}:
        return "PROVIDER_UNAVAILABLE"
    if status == 404:
        return "PROVIDER_MODEL_NOT_FOUND"
    if status in {401, 403}:
        return "PROVIDER_AUTH_FAILED"
    failure = classify_model_error(message)
    if failure is not None:
        if failure.reason == "billing":
            return "PROVIDER_BILLING_FAILED"
        return "PROVIDER_RATE_LIMITED"

    normalized = " ".join(str(message or "").lower().replace("_", " ").split())
    auth_markers = (
        "api key not valid",
        "invalid api key",
        "api key invalid",
        "unauthenticated",
        "permission denied",
    )
    if any(marker in normalized for marker in auth_markers):
        return "PROVIDER_AUTH_FAILED"
    if "not found" in normalized or "not supported for generatecontent" in normalized:
        return "PROVIDER_MODEL_NOT_FOUND"
    if "deadline exceeded" in normalized or "timed out" in normalized:
        return "PROVIDER_TIMEOUT"
    if "service unavailable" in normalized or "temporarily unavailable" in normalized:
        return "PROVIDER_UNAVAILABLE"
    return "PROVIDER_REQUEST_FAILED"


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(part for part in parts if part).strip()
    return ""


def _delta_content_to_text(content: Any) -> str:
    """Extract incremental streaming delta text without stripping token whitespace."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


class _AnswerText:
    """Clean an answer as it arrives.

    Joins a character that was sent as two halves, and leaves out the thinking that
    some servers write into the answer as a leading ``<think>`` block.
    """

    def __init__(self) -> None:
        self._held = ""
        self._part = "start"

    def feed(self, piece: str, *, final: bool = False) -> str:
        """Return the text that is ready to show; the rest waits for the next piece."""
        text, self._held = self._held + piece, ""
        half = ""
        if not final and text and "\ud800" <= text[-1] <= "\udbff":
            text, half = text[:-1], text[-1]
        text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        if self._part == "start" and (body := text.lstrip()):
            if body.startswith("<think>"):
                self._part, text = "thinking", body[len("<think>") :]
            elif not final and "<think>".startswith(body):
                self._held = body + half
                return text[: len(text) - len(body)]
            else:
                self._part = "answer"
        if self._part == "thinking":
            _, end, answer = text.partition("</think>")
            if not end:
                self._held = text[-len("</think>") :] + half
                return ""
            self._part, text = "answer", answer.lstrip()
        self._held = half
        return text


def _clean_answer(text: str) -> str:
    return _AnswerText().feed(text, final=True).strip()


def _stream_error_message(error: Any) -> str:
    message = error.get("message") if isinstance(error, dict) else error
    return str(message or "The provider stopped with an error")


def _read_completion_stream(response: httpx.Response, on_text: LiveText) -> httpx.Response:
    """Report a streamed completion as it arrives and return it as one ordinary response."""
    payload: dict[str, Any] = {}
    pieces: list[str] = []
    answer = _AnswerText()
    finish: Any = None
    refusal = ""
    done = False

    def consume(data: str) -> None:
        nonlocal finish, refusal, done
        if data == "[DONE]":
            done = True
            return
        event = json.loads(data)
        if not isinstance(event, dict):
            raise ValueError("Invalid stream event")
        for name in ("model", "usage", "error"):
            if event.get(name):
                payload[name] = event[name]
        choice = (event.get("choices") or [{}])[0]
        if not isinstance(choice, dict) or not isinstance(choice.get("delta") or {}, dict):
            raise ValueError("Invalid stream choice")
        delta = choice.get("delta") or {}
        finish = choice.get("finish_reason") or finish
        refusal += str(delta.get("refusal") or "")
        piece = answer.feed(_delta_content_to_text(delta.get("content")))
        if piece:
            pieces.append(piece)
            if not refusal and finish != "content_filter":
                on_text(piece)

    data_lines: list[str] = []
    try:
        for line in _iter_sse_lines(response, None):
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
            elif not line and data_lines:
                consume("\n".join(data_lines))
                data_lines = []
                if done or "error" in payload:
                    break
        if data_lines:
            consume("\n".join(data_lines))
    except httpx.RequestError:
        if finish is None:
            raise
    if "error" in payload:
        # Without streaming, the server would have answered with this error's status.
        error = payload["error"]
        details = error if isinstance(error, dict) else {}
        code = str(details.get("code") or "")
        if re.fullmatch(r"[45]\d\d", code):
            status = int(code)
        elif code in {"rate_limit_exceeded", "insufficient_quota"}:
            status = 429
        else:
            status = 400 if details.get("type") == "invalid_request_error" else 502
        return httpx.Response(status, json={"error": error})
    if finish is None and not done:
        raise httpx.RemoteProtocolError("Stream ended before the response was complete")
    text = "".join(pieces) + answer.feed("", final=True)
    message = {"content": text, "refusal": refusal or None}
    payload["choices"] = [{"message": message, "finish_reason": finish}]
    return httpx.Response(response.status_code, json=payload)


def _should_retry_without_schema(response: httpx.Response, *, provider: str) -> bool:
    """Allow one prompt-JSON fallback for structured-parameter incompatibility."""
    message = _compatible_error_message(response)
    if _is_context_limit_error(message):
        return False
    if response.status_code in {400, 422}:
        return True
    if provider != ADVISOR_PROVIDER_OPENROUTER:
        return False
    if response.status_code not in {404, 503}:
        return False

    normalized = " ".join(message.lower().replace("_", " ").split())
    route_markers = (
        "no endpoints can handle requested parameters",
        "no endpoints found that can handle requested parameters",
        "no available model provider meets your routing requirements",
        "routing requirements",
        "require parameters",
    )
    return any(marker in normalized for marker in route_markers)


def _portable_json_schema(response_schema: type[BaseModel]) -> dict[str, Any]:
    """Normalize Pydantic output for strict OpenAI-compatible schema validators."""
    schema = deepcopy(response_schema.model_json_schema())

    def normalize(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                normalize(item)
            return
        if not isinstance(node, dict):
            return

        node.pop("default", None)
        properties = node.get("properties")
        if isinstance(properties, dict):
            node["additionalProperties"] = False
            node["required"] = list(properties)
        for value in node.values():
            normalize(value)

    normalize(schema)
    return schema


def _structured_schema_name(
    response_schema: type[BaseModel],
    explicit_name: str | None,
) -> str:
    raw_name = str(explicit_name or response_schema.__name__ or "structured_response")
    normalized = "".join(
        character.lower() if character.isalnum() else "_" for character in raw_name
    )
    normalized = "_".join(part for part in normalized.split("_") if part)
    return (normalized or "structured_response")[:64]


def _with_json_schema_instruction(
    user_prompt: str,
    *,
    response_schema: type[BaseModel],
) -> str:
    schema_json = json.dumps(
        _portable_json_schema(response_schema),
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return (
        f"{user_prompt.rstrip()}\n\n"
        "=== REQUIRED OUTPUT FORMAT ===\n"
        "Return only one JSON object matching this JSON Schema. "
        "Do not wrap it in Markdown or add commentary.\n"
        f"{schema_json}"
    )
