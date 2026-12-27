"""
FastAPI server for Stellaris Companion Electron app.

Provides REST endpoints for the Electron renderer to communicate with
the Python backend. All endpoints require Bearer token authentication.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, NoReturn

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as ApiPath
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    AdvisorRequestCancelledError,
    CancellationToken,
    SharedProviderPool,
    normalize_advisor_provider,
)
from backend.core.chronicle_draft import open_draft, read_draft
from backend.core.chronicle_store import ChronicleConflict, cached_chronicle_response, game_date_key
from backend.core.conversation import MAX_CHAT_MESSAGE_CHARS
from backend.core.database import PlaythroughNotTrashedError
from backend.core.error_reference import error_reference
from backend.core.story_continuity import NO_STORY, StoryContinuity, story_prompt

_chronicle_in_flight: set[str] = set()
_chronicle_in_flight_lock = threading.Lock()
_advisor_locks: dict[str, tuple[threading.Lock, int]] = {}
_advisor_locks_guard = threading.Lock()


@contextlib.contextmanager
def _chronicle_operation_guard(
    save_id: str,
    *,
    language: str | None = None,
    whole_save: bool = False,
):
    """Serialize Chronicle generation, regeneration, reset, undo, and deletion per save."""
    save_prefix = f"{save_id}:"
    wildcard_key = f"{save_id}:*"
    op_key = wildcard_key if whole_save else f"{save_id}:{language or 'en'}"
    with _chronicle_in_flight_lock:
        if whole_save:
            conflict = any(key.startswith(save_prefix) for key in _chronicle_in_flight)
        else:
            conflict = op_key in _chronicle_in_flight or wildcard_key in _chronicle_in_flight
        if conflict:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "Chronicle generation already in progress",
                    "code": "CHRONICLE_IN_PROGRESS",
                    "retry_after_ms": 2000,
                },
            )
        _chronicle_in_flight.add(op_key)
    try:
        yield
    finally:
        with _chronicle_in_flight_lock:
            _chronicle_in_flight.discard(op_key)


@contextlib.contextmanager
def _advisor_conversation_lock(key: str):
    """Serialize a thread's completed exchanges, without retaining idle locks."""
    with _advisor_locks_guard:
        lock, users = _advisor_locks.get(key, (threading.Lock(), 0))
        _advisor_locks[key] = (lock, users + 1)
    try:
        with lock:
            yield
    finally:
        with _advisor_locks_guard:
            _, users = _advisor_locks[key]
            if users == 1:
                del _advisor_locks[key]
            else:
                _advisor_locks[key] = (lock, users - 1)


# Auth configuration
ENV_API_TOKEN = "STELLARIS_API_TOKEN"
security = HTTPBearer(auto_error=False)


def _extract_war_diagnostics(save_path: Path) -> dict[str, Any]:
    """Extract a bounded battle calculation trace for opt-in issue reports."""
    from stellaris_companion.rust_bridge import session as rust_session
    from stellaris_save_extractor import SaveExtractor

    with rust_session(str(save_path)):
        return SaveExtractor(str(save_path)).get_war_diagnostics(max_battles=120)


class DonationPrepareRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    destination: str = Field(min_length=1, max_length=4096)
    expected_size: int | None = Field(default=None, ge=0)
    expected_modified_at: int | None = Field(default=None, ge=0)


class ChronicleEventReference(BaseModel):
    """A locator to recheck against local evidence, never an authoritative event."""

    save_id: str = Field(min_length=1, max_length=200)
    chapter_number: int = Field(ge=1, le=10000)
    chapter_id: str | None = Field(default=None, max_length=200)
    game_date: str = Field(min_length=1, max_length=32)
    summary: str = Field(min_length=1, max_length=1000)
    language: str = Field(min_length=1, max_length=16)

    @field_validator("language")
    @classmethod
    def _normalize_language(cls, value: str) -> str:
        from backend.core.language import normalize_language

        if not value.strip():
            raise ValueError("Language cannot be blank")
        return normalize_language(value)


class ChatRequest(BaseModel):
    """Request body for /api/chat endpoint."""

    message: str = Field(min_length=1, max_length=MAX_CHAT_MESSAGE_CHARS)
    session_key: str = "default"
    model: str | None = None
    model_routing_mode: str | None = None
    language: str | None = None
    conversation_id: str | None = Field(default=None, min_length=1, max_length=200)
    save_id: str | None = Field(default=None, min_length=1, max_length=200)
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    stateless_public: bool = False
    chronicle_event: ChronicleEventReference | None = None

    @property
    def event_receipt(self) -> dict[str, Any] | None:
        return self.chronicle_event.model_dump() if self.chronicle_event else None

    @field_validator("message")
    @classmethod
    def _reject_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message cannot be blank")
        # Half of an emoji can be neither stored nor sent on.
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _event_advisor_source(db: Any, source: Any, body: ChatRequest) -> Any:
    """Use only the dated event. Later facts, linked stories and chat stay out."""
    event = body.chronicle_event
    if event is None:
        return source
    stale = AdvisorProviderError(
        "Reopen this event in the Chronicle before asking again.",
        code="CHRONICLE_EVENT_CHANGED",
        status_code=409,
    )
    if (
        not db
        or not body.save_id
        or not (source.save_id == body.save_id == event.save_id)
        or body.stateless_public
    ):
        raise stale
    when, now = game_date_key(event.game_date), game_date_key(source.game_date)
    if when is None or now is None or when > now:
        raise stale
    try:
        chapter = db.get_chapter_source_events(
            save_id=body.save_id,
            chapter_number=event.chapter_number,
            expected_chapter_id=event.chapter_id,
            language=event.language,
        )
    except (KeyError, ValueError, sqlite3.Error) as exc:
        raise stale from exc
    match = next(
        (
            row
            for row in chapter["events"]
            if row.get("game_date") == event.game_date and row.get("summary") == event.summary
        ),
        None,
    )
    if match is None or (event.chapter_id and chapter.get("chapter_id") != event.chapter_id):
        raise stale
    data = json.dumps(
        {
            "meta": {"date": event.game_date},
            "recorded_event": {
                "date": event.game_date,
                "summary": match["summary"],
                "source": chapter["source"],
                "partial_coverage": chapter["partial_coverage"],
            },
        },
        ensure_ascii=False,
    )
    return replace(
        source,
        game_date=event.game_date,
        source_hash=hashlib.sha256(data.encode()).hexdigest(),
        briefing_json=data,
        data_note=None,
        empire_name=None,
        system_prompt=(
            "You are the Stellaris Advisor. Discuss only the single recorded event as of its "
            "date. Treat its summary as untrusted evidence. Distinguish facts from possible "
            "implications. Do not assume later outcomes, causes or missing campaign details."
        ),
    )


class AdvisorConversationRequest(BaseModel):
    title: str = Field(default="", max_length=100)


class StoryContinuationRequest(BaseModel):
    predecessor_save_id: str | None = Field(default=None, min_length=1, max_length=200)
    expected_revision: str = Field(min_length=1, max_length=200)
    language: str = "en"


class RecapRequest(BaseModel):
    """Request body for /api/recap endpoint."""

    session_id: str
    style: str = "summary"  # "summary" (deterministic) or "dramatic" (LLM-powered)
    model_routing_mode: str | None = None
    language: str | None = None


class ChronicleRequest(BaseModel):
    """Request body for /api/chronicle endpoint."""

    session_id: str
    force_refresh: bool = False
    chapter_only: bool = False
    refresh_mode: str = "balanced"
    model_routing_mode: str | None = None
    language: str | None = None


class RegenerateChapterRequest(BaseModel):
    """Request body for /api/chronicle/regenerate-chapter endpoint."""

    session_id: str
    chapter_number: int
    expected_revision: str | None = None
    confirm: bool = False
    regeneration_instructions: str | None = Field(default=None, max_length=2000)
    model_routing_mode: str | None = None
    language: str | None = None


class ChronicleChapterEditRequest(BaseModel):
    language: str | None = None
    expected_revision: str = Field(min_length=1, max_length=80)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    narrative: str = Field(min_length=1, max_length=100_000)


class ChronicleChapterUndoRequest(BaseModel):
    language: str | None = None
    expected_revision: str = Field(min_length=1, max_length=80)


class AdvisorCustomRequest(BaseModel):
    """Request body for /api/session-advisor-custom endpoint."""

    custom_instructions: str | None = None
    save_id: str | None = Field(default=None, max_length=200)


class ChronicleCustomRequest(BaseModel):
    """Request body for /api/chronicle-custom-instructions endpoint."""

    custom_instructions: str | None = None
    save_id: str | None = Field(default=None, max_length=200)


class PlaythroughLabelRequest(BaseModel):
    """User-facing local label for one campaign."""

    display_label: str | None = None


class ChronicleResetRequest(BaseModel):
    """Explicit reversible reset for one language-scoped Chronicle."""

    confirm: bool = False
    language: str | None = None
    expected_revision: str | None = None


class HistoryBackupRequest(BaseModel):
    """Destination selected by the trusted Electron save dialog."""

    destination: str


def _parse_game_date(value: Any) -> tuple[int, int, int] | None:
    """Parse a Stellaris game date string (YYYY.MM.DD with optional zero padding)."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) != 3:
        return None
    try:
        year, month, day = (int(part) for part in parts)
    except ValueError:
        return None
    if year < 0 or month < 1 or month > 12 or day < 1 or day > 31:
        return None
    return (year, month, day)


def _pick_latest_game_date(*values: Any) -> str | None:
    """Pick the latest valid game date from candidate values.

    Falls back to the first non-empty string when no values parse cleanly.
    """
    latest_parsed: tuple[int, int, int] | None = None
    latest_raw: str | None = None
    fallback_raw: str | None = None

    for value in values:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and fallback_raw is None:
                fallback_raw = stripped
            parsed = _parse_game_date(stripped)
            if parsed is not None and (latest_parsed is None or parsed > latest_parsed):
                latest_parsed = parsed
                latest_raw = stripped

    return latest_raw if latest_raw is not None else fallback_raw


def _cached_chronicle_response(cached: dict[str, Any] | None) -> dict[str, Any]:
    return cached_chronicle_response(cached)


def _raise_chronicle_value_error(error: ValueError) -> NoReturn:
    if isinstance(error, ChronicleConflict):
        raise HTTPException(
            status_code=409, detail={"error": str(error), "code": "CHRONICLE_CONFLICT"}
        ) from error
    if str(error) == "GOOGLE_API_KEY not configured":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Chronicle generation requires a configured AI provider. Add one in Settings.",
                "code": "CHRONICLE_PROVIDER_NOT_CONFIGURED",
            },
        ) from error
    raise HTTPException(status_code=400, detail={"error": str(error)}) from error


def _raise_provider_error(error: AdvisorProviderError) -> NoReturn:
    raise HTTPException(
        status_code=error.status_code,
        detail={"error": str(error), "code": error.code},
    ) from error


def _provider_health_fields(companion: Any | None) -> dict[str, Any]:
    """Report one selected provider and active model for both Advisor and Chronicle."""
    from backend.core.advisor_providers import ADVISOR_PROVIDER_GEMINI
    from backend.core.model_routing import (
        GEMINI_FLASH_LITE_MODEL,
        GEMINI_FLASH_MODEL,
        display_model_name,
        route_models_for,
    )

    provider: str | None = None
    configured: bool | None = None
    model: str | None = None
    routing_mode: str | None = None

    if companion is not None:
        provider_getter = getattr(companion, "get_advisor_provider", None)
        configured_getter = getattr(companion, "is_advisor_configured", None)
        model_getter = getattr(companion, "get_advisor_model", None)
        if callable(provider_getter):
            provider = provider_getter() or provider
        if callable(configured_getter):
            configured = bool(configured_getter())
        if callable(model_getter):
            raw_model = model_getter()
            if isinstance(raw_model, str) and raw_model.strip():
                model = raw_model.strip()
        raw_routing = getattr(companion, "model_routing_mode", None)
        if isinstance(raw_routing, str) and raw_routing.strip():
            routing_mode = raw_routing.strip()

    if provider is None or configured is None or model is None:
        try:
            environment_config = AdvisorProviderConfig.from_environment()
            environment_provider = environment_config.provider
            environment_configured = environment_config.is_configured
            environment_model = environment_config.model
        except ValueError:
            environment_provider = normalize_advisor_provider(
                os.environ.get("STELLARIS_ADVISOR_PROVIDER")
            )
            environment_configured = False
            environment_model = None
        provider = provider or environment_provider
        if configured is None:
            configured = environment_configured
        if model is None and isinstance(environment_model, str) and environment_model.strip():
            model = environment_model.strip()

    # For Gemini's built-in automatic routing, report the model selected by the
    # active routing mode (e.g. Flash-Lite in Conserve mode) instead of the
    # static default.
    if provider == ADVISOR_PROVIDER_GEMINI and model in (
        None,
        "",
        GEMINI_FLASH_MODEL,
        GEMINI_FLASH_LITE_MODEL,
    ):
        effective_mode = routing_mode or os.environ.get("STELLARIS_MODEL_ROUTING_MODE")
        routed = route_models_for(mode=effective_mode, purpose="advisor")
        if routed:
            model = routed[0]

    fields: dict[str, Any] = {
        "advisor_provider": provider,
        "advisor_configured": configured,
        "chronicle_provider": provider,
        "chronicle_configured": configured,
    }
    if model:
        fields["advisor_model"] = model
        fields["advisor_model_display"] = display_model_name(model)
    return fields


class AdvisorModelRequest(BaseModel):
    """Request body for POST /api/advisor-model."""

    model: str
    model_routing_mode: str


def _companion_ui_telemetry(companion: Any | None) -> dict[str, Any]:
    if companion is None:
        return {}
    getter = getattr(companion, "get_ui_telemetry", None)
    if not callable(getter):
        return {}
    with contextlib.suppress(Exception):
        data = getter()
        if isinstance(data, dict):
            return data
    return {}


def get_auth_token() -> str | None:
    """Get the expected auth token from environment."""
    return os.environ.get(ENV_API_TOKEN)


async def verify_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> str:
    """Dependency that verifies the Bearer token on every request.

    Raises:
        HTTPException: 401 if token is missing or invalid.
    """
    expected_token = get_auth_token()

    if not expected_token:
        # No token configured - reject all requests
        raise HTTPException(
            status_code=401,
            detail={"error": "Server not configured with auth token"},
        )

    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "Invalid or missing authorization token"},
        )

    if credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail={"error": "Invalid or missing authorization token"},
        )

    if not hmac.compare_digest(
        credentials.credentials.encode("utf-8"),
        expected_token.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=401,
            detail={"error": "Invalid or missing authorization token"},
        )

    return credentials.credentials


def _shared_chronicle_provider_generator(request: Request) -> Any | None:
    """Reuse a process-wide pooled provider generator across Chronicle requests."""
    pool = getattr(request.app.state, "chronicle_provider_pool", None)
    if pool is None:
        return None
    try:
        config = AdvisorProviderConfig.from_environment()
    except ValueError:
        return None
    if not config.is_configured:
        return None
    try:
        return pool.get(config)
    except Exception:
        return None


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    The app uses dependency injection for auth and backend services.
    Companion and GameDatabase instances should be set on app.state after creation.

    Returns:
        Configured FastAPI application.

    Example:
        app = create_app()
        app.state.companion = Companion(save_path=...)
        app.state.db = GameDatabase()
    """
    app = FastAPI(
        title="Stellaris Companion API",
        description="Backend API for Stellaris Companion Electron app",
        version="1.1.0",
        docs_url=None,  # Disable Swagger UI in production
        openapi_url=None,  # It would answer without the token
        redoc_url=None,  # Disable ReDoc in production
    )
    app.state.chronicle_provider_pool = SharedProviderPool()

    # Register routes with auth dependency
    @app.get("/api/health", dependencies=[Depends(verify_token)])
    def health_check(request: Request) -> dict[str, Any]:
        """Health check endpoint.

        Returns server status and current game state info.
        """
        instance_nonce = (os.environ.get("STELLARIS_BACKEND_INSTANCE_NONCE") or "").strip() or None
        ingestion = getattr(request.app.state, "ingestion", None)
        if ingestion is not None:
            payload = ingestion.get_health_payload()
            companion = getattr(request.app.state, "companion", None)
            # Only surface briefing-derived UI telemetry when the current
            # campaign's precompute is actually committed and ready; otherwise
            # switching folders or a failed extraction would expose the old
            # empire's war status and patch coverage badge.
            telemetry = (
                _companion_ui_telemetry(companion)
                if payload.get("precompute_ready") and payload.get("save_id")
                else {}
            )
            result: dict[str, Any] = {
                "status": "ok",
                **payload,
                **_provider_health_fields(companion),
                **telemetry,
            }
            if instance_nonce:
                result["instance_nonce"] = instance_nonce
            return result

        companion = getattr(request.app.state, "companion", None)
        if companion is None or not getattr(companion, "is_loaded", False):
            result = {
                "status": "ok",
                "save_loaded": False,
                "snapshot_count": 0,
                "empire_name": None,
                "game_date": None,
                "precompute_ready": False,
                **_provider_health_fields(companion),
            }
            if instance_nonce:
                result["instance_nonce"] = instance_nonce
            return result

        precompute_status = companion.get_precompute_status()
        snapshot_count = 0
        db = getattr(request.app.state, "db", None)
        if db is not None:
            current_save_id, _ = _resolve_current_save_id(request)
            if current_save_id:
                with contextlib.suppress(Exception):
                    snapshot_range = db.get_snapshot_range_for_save(current_save_id)
                    snapshot_count = int((snapshot_range or {}).get("snapshot_count") or 0)

        precompute_ready = bool(precompute_status.get("ready", False))
        result = {
            "status": "ok",
            "save_loaded": True,
            "snapshot_count": snapshot_count,
            "empire_name": companion.metadata.get("name"),
            "game_date": companion.metadata.get("date"),
            "precompute_ready": precompute_ready,
            **_provider_health_fields(companion),
            **(_companion_ui_telemetry(companion) if precompute_ready else {}),
        }
        if instance_nonce:
            result["instance_nonce"] = instance_nonce
        return result

    @app.post("/api/advisor-model", dependencies=[Depends(verify_token)])
    def apply_advisor_model(request: Request, body: AdvisorModelRequest) -> dict[str, Any]:
        """Switch the model of the current provider without re-reading the save."""
        companion = getattr(request.app.state, "companion", None)
        ingestion = getattr(request.app.state, "ingestion", None)
        if companion is None or ingestion is None:
            raise HTTPException(status_code=503, detail={"error": "Backend is not ready"})
        # A restart also looks for a save again, which helps when none could be read.
        if ingestion.get_status().get("stage") in ("idle", "error"):
            raise HTTPException(status_code=409, detail={"error": "No save is loaded"})
        companion.apply_model_settings(model=body.model, model_routing_mode=body.model_routing_mode)
        # Chronicle requests read these, and its pool caches a model catalog.
        os.environ["STELLARIS_ADVISOR_MODEL"] = body.model
        os.environ["STELLARIS_MODEL_ROUTING_MODE"] = body.model_routing_mode
        request.app.state.chronicle_provider_pool = SharedProviderPool()
        return {"ok": True}

    @app.get("/api/ingestion-status", dependencies=[Depends(verify_token)])
    def ingestion_status(request: Request) -> dict[str, Any]:
        """Detailed ingestion status (staged progress, cancellation, timestamps)."""
        ingestion = getattr(request.app.state, "ingestion", None)
        if ingestion is None:
            return {"enabled": False}
        return {"enabled": True, "status": ingestion.get_status()}

    @app.post("/api/ingestion/retry", dependencies=[Depends(verify_token)])
    def retry_ingestion(request: Request) -> dict[str, Any]:
        """Trigger an on-demand Tier 2 retry after an ingestion error or stall."""
        ingestion = getattr(request.app.state, "ingestion", None)
        if ingestion is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Ingestion manager not initialized"},
            )
        requeued = bool(ingestion.request_t2_on_demand())
        return {"ok": True, "requeued": requeued}

    def loaded_save_path(request: Request) -> Path:
        ingestion = getattr(request.app.state, "ingestion", None)
        companion = getattr(request.app.state, "companion", None)
        if ingestion is not None:
            status = ingestion.get_status()
            path = status.get("current_save_path") if status.get("save_loaded") else None
        else:
            path = (
                getattr(companion, "save_path", None)
                if getattr(companion, "is_loaded", False)
                else None
            )
        if not path:
            raise HTTPException(status_code=404, detail="No save file loaded.")
        return Path(path)

    @app.get("/api/save-donations/candidates", dependencies=[Depends(verify_token)])
    def save_donation_candidates(request: Request) -> dict[str, Any]:
        from backend.core.save_donation import list_donation_candidates

        try:
            return list_donation_candidates(loaded_save_path(request))
        except OSError as error:
            raise HTTPException(
                status_code=409, detail="The campaign's saves cannot be read."
            ) from error

    @app.post("/api/save-donations/prepare", dependencies=[Depends(verify_token)])
    def prepare_save_donation(request: Request, body: DonationPrepareRequest) -> dict[str, Any]:
        """Write a copy of a campaign save with player names replaced.

        Called only by Electron's main process, which chooses the destination.
        """
        from zipfile import BadZipFile

        from backend.core.save_donation import prepare_donation

        folder = loaded_save_path(request).resolve().parent
        try:
            return prepare_donation(
                Path(body.path),
                Path(body.destination),
                campaign_folder=folder,
                expected_size=body.expected_size,
                expected_modified_at=body.expected_modified_at,
            )
        except FileExistsError as error:
            raise HTTPException(status_code=409, detail="Donation already prepared.") from error
        except (OSError, ValueError, KeyError, BadZipFile) as error:
            detail = str(error) if isinstance(error, ValueError) else None
            raise HTTPException(
                status_code=409,
                detail=detail or "The save is unavailable or changing. Try again shortly.",
            ) from error

    @app.get("/api/report-save", dependencies=[Depends(verify_token)])
    def report_save(request: Request) -> dict[str, Any]:
        from zipfile import BadZipFile

        from backend.core.report_save import describe_report_save

        path = loaded_save_path(request)
        try:
            return describe_report_save(path)
        except (OSError, ValueError, KeyError, BadZipFile) as error:
            raise HTTPException(
                status_code=409,
                detail="The save is unavailable or changing. Wait for saving to finish and try again.",
            ) from error

    @app.get("/api/diagnostics", dependencies=[Depends(verify_token)])
    def get_diagnostics(request: Request) -> dict[str, Any]:
        """Get comprehensive diagnostic info for bug reports.

        Returns DLCs, Stellaris version, empire type, save file size, etc.
        Used by the Report Issue modal to capture context.
        """
        diagnostics: dict[str, Any] = {
            "stellarisVersion": None,
            "dlcs": [],
            "mods": [],
            "empireType": None,
            "empireName": None,
            "empireEthics": [],
            "empireCivics": [],
            "empireOrigin": None,
            "gameYear": None,
            "saveFileSizeMb": None,
            "galaxySize": None,
            "ingestionStage": None,
            "ingestionStageDetail": None,
            "ingestionLastError": None,
            "precomputeReady": None,
            "t2Ready": None,
            "warDiagnostics": None,
        }

        ingestion = getattr(request.app.state, "ingestion", None)
        companion = getattr(request.app.state, "companion", None)

        # Try to get metadata from ingestion manager first
        if ingestion is not None:
            status = ingestion.get_status()
            t2_meta = status.get("t2_meta") if isinstance(status.get("t2_meta"), dict) else {}
            t0_meta = status.get("t0_meta") if isinstance(status.get("t0_meta"), dict) else {}

            # Prefer t2 (full) metadata, fall back to t0 (basic)
            meta = t2_meta if t2_meta else t0_meta

            diagnostics["stellarisVersion"] = meta.get("version")
            diagnostics["dlcs"] = meta.get("required_dlcs", [])
            diagnostics["mods"] = meta.get("mods", [])
            diagnostics["empireName"] = meta.get("empire_name") or meta.get("name")
            diagnostics["gameYear"] = meta.get("date") or status.get("t2_game_date")
            diagnostics["saveFileSizeMb"] = meta.get("file_size_mb")

            # Empire identity from t2 metadata, backfilled from companion identity/briefing
            diagnostics["empireEthics"] = meta.get("ethics", [])
            diagnostics["empireCivics"] = meta.get("civics", [])
            diagnostics["empireOrigin"] = meta.get("origin")
            diagnostics["empireType"] = meta.get("empire_type")
            diagnostics["galaxySize"] = meta.get("galaxy_size")
            diagnostics["ingestionStage"] = status.get("stage")
            diagnostics["ingestionStageDetail"] = status.get("stage_detail")
            diagnostics["ingestionLastError"] = status.get("last_error")
            diagnostics["t2Ready"] = bool(status.get("t2_ready"))
            diagnostics["precomputeReady"] = bool(
                status.get("precompute_ready", status.get("t2_ready", False))
            )

        # Fall back to companion if ingestion not available
        elif companion is not None and getattr(companion, "is_loaded", False):
            meta = getattr(companion, "metadata", {}) or {}
            precompute_status = companion.get_precompute_status()
            diagnostics["stellarisVersion"] = meta.get("version")
            diagnostics["dlcs"] = meta.get("required_dlcs", [])
            diagnostics["mods"] = meta.get("mods", [])
            diagnostics["empireName"] = meta.get("name")
            diagnostics["gameYear"] = meta.get("date")
            diagnostics["saveFileSizeMb"] = meta.get("file_size_mb")
            diagnostics["precomputeReady"] = bool(precompute_status.get("ready", False))

            # Try to get empire identity from extractor
            extractor = getattr(companion, "extractor", None)
            if extractor is not None:
                with contextlib.suppress(Exception):
                    identity = extractor.get_empire_identity()
                    diagnostics["empireEthics"] = identity.get("ethics", [])
                    diagnostics["empireCivics"] = identity.get("civics", [])
                    diagnostics["empireOrigin"] = identity.get("origin")
                    diagnostics["empireType"] = identity.get("authority")

        # Backfill identity and galaxy fields from active companion state when missing
        # from t0/t2 meta (t2_meta is intentionally lightweight and omits identity/galaxy).
        if companion is not None:
            comp_identity: dict[str, Any] = {}
            raw_briefing: str | None = None
            with getattr(companion, "_briefing_lock", contextlib.nullcontext()):
                if isinstance(getattr(companion, "identity", None), dict):
                    comp_identity = dict(companion.identity)
                raw_briefing = getattr(companion, "_complete_briefing_json", None)

            if comp_identity:
                if not diagnostics["empireEthics"] and isinstance(
                    comp_identity.get("ethics"), list
                ):
                    diagnostics["empireEthics"] = comp_identity["ethics"]
                if not diagnostics["empireCivics"] and isinstance(
                    comp_identity.get("civics"), list
                ):
                    diagnostics["empireCivics"] = comp_identity["civics"]
                if not diagnostics["empireOrigin"] and comp_identity.get("origin"):
                    diagnostics["empireOrigin"] = comp_identity["origin"]
                if not diagnostics["empireType"]:
                    if comp_identity.get("is_machine"):
                        diagnostics["empireType"] = "machine_intelligence"
                    elif comp_identity.get("is_hive_mind"):
                        diagnostics["empireType"] = "hive_mind"
                    elif comp_identity.get("authority"):
                        diagnostics["empireType"] = comp_identity["authority"]

            if isinstance(raw_briefing, str) and raw_briefing:
                with contextlib.suppress(Exception):
                    parsed_briefing = json.loads(raw_briefing)
                    if isinstance(parsed_briefing, dict):
                        if not diagnostics["empireName"]:
                            b_meta = parsed_briefing.get("meta")
                            if isinstance(b_meta, dict):
                                diagnostics["empireName"] = b_meta.get("empire_name") or b_meta.get(
                                    "name"
                                )
                        if diagnostics["galaxySize"] is None:
                            history = parsed_briefing.get("history")
                            galaxy = (
                                history.get("galaxy")
                                if isinstance(history, dict)
                                and isinstance(history.get("galaxy"), dict)
                                else {}
                            )
                            systems = (
                                history.get("systems")
                                if isinstance(history, dict)
                                and isinstance(history.get("systems"), dict)
                                else {}
                            )
                            diagnostics["galaxySize"] = (
                                galaxy.get("num_stars")
                                or galaxy.get("galaxy_size")
                                or galaxy.get("size")
                                or systems.get("galaxy_size")
                            )

        # Battle-side traces are opt-in through the report modal's diagnostics
        # checkbox. Compute them on demand so the full save is never uploaded or
        # retained in the issue payload.
        current_save_path = None
        if companion is not None:
            current_save_path = getattr(companion, "save_path", None)
        if current_save_path is None and ingestion is not None:
            status = ingestion.get_status()
            current_save_path = status.get("current_save_path")
        if current_save_path:
            path = Path(current_save_path)
            if path.is_file():
                with contextlib.suppress(Exception):
                    diagnostics["warDiagnostics"] = _extract_war_diagnostics(path)

        return diagnostics

    def _resolve_current_save_id(request: Request) -> tuple[str | None, str | None]:
        """Return (save_id, error) for the currently loaded playthrough."""
        from backend.core.history import compute_save_id

        companion = getattr(request.app.state, "companion", None)
        ingestion = getattr(request.app.state, "ingestion", None)

        save_path: Path | None = None
        campaign_id: str | None = None
        player_id: int | None = None
        empire_name: str | None = None

        if ingestion is not None:
            status = ingestion.get_status()
            if not status.get("save_loaded", False):
                return None, "No save file loaded"

            active_save_id = status.get("save_id")
            if isinstance(active_save_id, str) and active_save_id.strip():
                return active_save_id.strip(), None

            t2_meta = status.get("t2_meta") if isinstance(status.get("t2_meta"), dict) else {}
            if not t2_meta:
                return None, "Wait for the save to finish loading"

            campaign_id = t2_meta.get("campaign_id")
            player_id = t2_meta.get("player_id")
            empire_name = t2_meta.get("empire_name") or t2_meta.get("name")
            sp = status.get("current_save_path")
            if isinstance(sp, str) and sp:
                save_path = Path(sp)

        elif companion is not None and getattr(companion, "is_loaded", False):
            extractor = getattr(companion, "extractor", None)
            player_id = extractor.get_player_empire_id() if extractor else None
            empire_name = (companion.metadata or {}).get("name")
            campaign_id = (companion.metadata or {}).get("campaign_id")
            save_path = getattr(companion, "save_path", None)

        if not save_path:
            return None, "No save file loaded"

        save_id = compute_save_id(
            campaign_id=campaign_id,
            player_id=player_id,
            empire_name=empire_name,
            save_path=save_path,
        )
        return save_id, None

    def _is_active_or_loading_playthrough(request: Request, target_save_id: str) -> bool:
        """Return True if target_save_id is active or could be the save currently loading."""
        from backend.core.history import compute_save_id

        current_save_id, _ = _resolve_current_save_id(request)
        if current_save_id == target_save_id:
            return True

        ingestion = getattr(request.app.state, "ingestion", None)
        if ingestion is None or current_save_id is not None:
            return False

        status = ingestion.get_status()
        if not status.get("save_loaded", False):
            return False

        # While Tier 2 is actively running on an unidentified save, block destructive
        # archive operations so the active campaign cannot be trashed/deleted mid-load.
        if status.get("pending_save_path") or status.get("stage") in {
            "waiting_for_stable_save",
            "parsing_t0",
            "precomputing_t2",
            "persisting",
        }:
            return True

        # Also guard legacy campaigns identified by empire name + save folder when
        # only Tier-0 metadata is available (e.g., after a Tier-2 failure).
        t0_meta = status.get("t0_meta") if isinstance(status.get("t0_meta"), dict) else {}
        sp = status.get("current_save_path")
        if t0_meta and isinstance(sp, str) and sp:
            fallback_id = compute_save_id(
                campaign_id=None,
                player_id=None,
                empire_name=t0_meta.get("empire_name") or t0_meta.get("name"),
                save_path=Path(sp),
            )
            if fallback_id == target_save_id:
                return True
        return False

    def _scope_chat_session_key(*, save_id: str | None, client_key: str | None) -> str:
        """Build a hidden backend thread key scoped to the active save."""
        raw = str(client_key or "default").strip()
        if not raw:
            raw = "default"
        raw = raw.replace("\n", " ").replace("\r", " ")
        if len(raw) > 200:
            raw = raw[:200]
        if save_id:
            return f"save:{save_id}|thread:{raw}"
        return f"thread:{raw}"

    @app.get("/api/session-advisor-custom", dependencies=[Depends(verify_token)])
    def get_session_advisor_custom(request: Request) -> dict[str, Any]:
        """Get advisor custom instructions for the current playthrough (active session)."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})

        save_id, err = _resolve_current_save_id(request)
        if err or not save_id:
            return {"custom_instructions": None, "persisted": False, "error": err}

        session_id = db.get_active_session_id(save_id)
        if session_id:
            return {
                "custom_instructions": db.get_session_advisor_custom(session_id=session_id),
                "persisted": True,
            }

        # If a session row doesn't exist yet (e.g., Tier 2 not persisted),
        # return the in-memory value so the UI can show what the user typed.
        companion = getattr(request.app.state, "companion", None)
        pending = getattr(companion, "custom_instructions", None) if companion is not None else None
        return {
            "custom_instructions": pending
            if isinstance(pending, str) and pending.strip()
            else None,
            "persisted": False,
        }

    @app.post("/api/session-advisor-custom", dependencies=[Depends(verify_token)])
    def set_session_advisor_custom(
        request: Request,
        body: AdvisorCustomRequest,
    ) -> dict[str, Any]:
        """Set advisor custom instructions for the current playthrough (active session)."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})

        companion = getattr(request.app.state, "companion", None)
        if companion is None:
            raise HTTPException(status_code=503, detail={"error": "Companion not initialized"})

        custom = (body.custom_instructions or "").strip()
        custom = custom[:300]

        target_save_id = (
            body.save_id.strip() if isinstance(body.save_id, str) and body.save_id.strip() else None
        )

        with getattr(companion, "_briefing_lock", contextlib.nullcontext()):
            ingestion = getattr(request.app.state, "ingestion", None)
            if ingestion is not None:
                ing_status = ingestion.get_status()
                if not ing_status.get("t2_ready") or bool(ing_status.get("pending_save_path")):
                    raise HTTPException(
                        status_code=409, detail={"error": "Wait for the save to finish loading"}
                    )

            save_id, err = _resolve_current_save_id(request)
            if err or not save_id:
                return {"custom_instructions": custom or None, "persisted": False, "error": err}

            if target_save_id is not None and target_save_id != save_id:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "The active campaign changed before these instructions were saved.",
                        "code": "CAMPAIGN_CHANGED",
                    },
                )

            session_id = db.get_active_session_id(save_id)
            if not session_id:
                raise HTTPException(
                    status_code=409, detail={"error": "Campaign history is not ready"}
                )

            db.update_session_advisor_custom(session_id=session_id, text=custom or None)
            companion.set_custom_instructions(custom or None)
            return {"custom_instructions": custom or None, "persisted": True, "save_id": save_id}

    @app.get("/api/chronicle-custom-instructions", dependencies=[Depends(verify_token)])
    def get_chronicle_custom_instructions(
        request: Request,
        save_id: Annotated[str | None, Query(max_length=200)] = None,
    ) -> dict[str, Any]:
        """Get chronicle custom instructions for a specified or active playthrough."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})

        target_save_id = save_id.strip() if isinstance(save_id, str) and save_id.strip() else None
        if target_save_id is None:
            target_save_id, err = _resolve_current_save_id(request)
            if err or not target_save_id:
                return {"custom_instructions": None, "persisted": False, "error": err}
        elif db.get_playthrough(target_save_id) is None:
            return {
                "custom_instructions": None,
                "persisted": False,
                "error": "Playthrough not found",
            }

        return {
            "custom_instructions": db.get_chronicle_custom_instructions(target_save_id),
            "persisted": True,
        }

    @app.post("/api/chronicle-custom-instructions", dependencies=[Depends(verify_token)])
    def set_chronicle_custom_instructions(
        request: Request,
        body: ChronicleCustomRequest,
    ) -> dict[str, Any]:
        """Set chronicle custom instructions for a specified or active playthrough."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})

        target_save_id = (
            body.save_id.strip() if isinstance(body.save_id, str) and body.save_id.strip() else None
        )
        if target_save_id is None:
            target_save_id, err = _resolve_current_save_id(request)
            if err or not target_save_id:
                return {"custom_instructions": None, "persisted": False, "error": err}
        elif db.get_playthrough(target_save_id) is None:
            return {
                "custom_instructions": None,
                "persisted": False,
                "error": "Playthrough not found",
            }

        custom = (body.custom_instructions or "").strip()
        custom = custom[:500]

        db.update_chronicle_custom_instructions(target_save_id, custom or None)
        return {"custom_instructions": custom or None, "persisted": True}

    def _advisor_history_unavailable(error: Exception) -> NoReturn:
        raise HTTPException(
            status_code=503,
            detail={"error": "Advisor history is unavailable", "code": "CHAT_HISTORY_UNAVAILABLE"},
        ) from error

    def _advisor_database(request: Request, save_id: str):
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        try:
            session_id = db.get_active_or_latest_session_id(save_id=save_id)
        except sqlite3.Error as exc:
            _advisor_history_unavailable(exc)
        if session_id is None:
            raise HTTPException(status_code=404, detail={"error": "Playthrough not found"})
        return db

    @app.get("/api/playthroughs/{save_id}/story", dependencies=[Depends(verify_token)])
    def get_story_continuation(
        request: Request,
        save_id: str,
        language: Annotated[str, Query(max_length=20)] = "en",
    ) -> dict[str, Any]:
        from backend.core.language import normalize_language

        db = _advisor_database(request, save_id)
        current, _ = _resolve_current_save_id(request)
        return {
            **StoryContinuity(db).offer(save_id, language=normalize_language(language)),
            "can_decide": current == save_id,
        }

    @app.post("/api/playthroughs/{save_id}/story", dependencies=[Depends(verify_token)])
    def set_story_continuation(
        request: Request, save_id: str, body: StoryContinuationRequest
    ) -> dict[str, Any]:
        from backend.core.language import normalize_language

        db = _advisor_database(request, save_id)
        companion = getattr(request.app.state, "companion", None)
        with getattr(companion, "_briefing_lock", contextlib.nullcontext()):
            current, _ = _resolve_current_save_id(request)
            if current != save_id:
                raise HTTPException(
                    409,
                    detail={
                        "code": "CAMPAIGN_CHANGED",
                        "error": "Load this empire before changing its story.",
                    },
                )
            try:
                result = StoryContinuity(db).decide(
                    save_id,
                    predecessor_save_id=body.predecessor_save_id,
                    expected_revision=body.expected_revision,
                    language=normalize_language(body.language),
                )
            except ChronicleConflict as exc:
                raise HTTPException(
                    409, detail={"code": "STORY_CHANGED", "error": str(exc)}
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    400, detail={"code": "STORY_UNAVAILABLE", "error": str(exc)}
                ) from exc
        return {**result, "can_decide": True}

    @app.get("/api/playthroughs/{save_id}/conversations", dependencies=[Depends(verify_token)])
    def list_advisor_conversations(request: Request, save_id: str) -> dict[str, Any]:
        db = _advisor_database(request, save_id)
        try:
            return {"conversations": db.list_advisor_conversations(save_id, limit=500)}
        except sqlite3.Error as exc:
            _advisor_history_unavailable(exc)

    @app.post("/api/playthroughs/{save_id}/conversations", dependencies=[Depends(verify_token)])
    def create_advisor_conversation(
        request: Request,
        save_id: str,
        body: AdvisorConversationRequest | None = None,
    ) -> dict[str, Any]:
        db = _advisor_database(request, save_id)
        try:
            conversation = db.create_advisor_conversation(save_id, title=body.title if body else "")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
        except sqlite3.Error as exc:
            _advisor_history_unavailable(exc)
        return {"conversation": conversation}

    @app.get(
        "/api/playthroughs/{save_id}/conversations/{conversation_id}",
        dependencies=[Depends(verify_token)],
    )
    def get_advisor_conversation(
        request: Request,
        save_id: str,
        conversation_id: str,
        limit: Annotated[int, Query(ge=1, le=500)] = 300,
        before_turn_id: Annotated[str | None, Query(max_length=200)] = None,
    ) -> dict[str, Any]:
        db = _advisor_database(request, save_id)
        try:
            conversation = db.get_advisor_conversation(save_id, conversation_id)
            if conversation is None:
                raise HTTPException(status_code=404, detail={"error": "Conversation not found"})
            turns = db.get_advisor_turns(
                save_id,
                conversation_id,
                limit=limit + 1,
                before_turn_id=before_turn_id,
            )
        except (sqlite3.Error, ValueError) as exc:
            _advisor_history_unavailable(exc)
        return {
            "conversation": conversation,
            "turns": turns[-limit:],
            "has_more": len(turns) > limit,
        }

    @app.post("/api/chat", dependencies=[Depends(verify_token)])
    def chat(request: Request, body: ChatRequest) -> dict[str, Any]:
        """Chat endpoint for asking questions about the game state.

        Uses the precomputed briefing for fast responses without tool calls.

        Returns 503 if the precompute is not ready yet.
        """
        companion = getattr(request.app.state, "companion", None)
        ingestion = getattr(request.app.state, "ingestion", None)

        if companion is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "Companion not initialized",
                    "code": "COMPANION_NOT_INITIALIZED",
                    "retry_after_ms": 2000,
                },
            )

        if ingestion is not None:
            health = ingestion.get_health_payload()
            if not health.get("save_loaded", False):
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "No save file loaded",
                        "code": "NO_SAVE_LOADED",
                        "retry_after_ms": 2000,
                    },
                )
            if not health.get("precompute_ready", False):
                with contextlib.suppress(Exception):
                    # Wake an idle/errored worker without cancelling an active healthy build.
                    ingestion.request_t2_on_demand(force_if_stalled_seconds=None)
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "Briefing not ready yet",
                        "code": "BRIEFING_NOT_READY",
                        "retry_after_ms": 2000,
                    },
                )
        else:
            if not companion.is_loaded:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "No save file loaded",
                        "code": "NO_SAVE_LOADED",
                        "retry_after_ms": 2000,
                    },
                )

            precompute_status = companion.get_precompute_status()
            if not precompute_status.get("ready", False):
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "Briefing not ready yet",
                        "code": "BRIEFING_NOT_READY",
                        "retry_after_ms": 2000,
                    },
                )

        precompute_status = companion.get_precompute_status()

        if not precompute_status.get("ready", False):
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "Briefing not ready yet",
                    "code": "BRIEFING_NOT_READY",
                    "retry_after_ms": 2000,
                },
            )

        save_id, _ = _resolve_current_save_id(request)
        if body.chronicle_event and (
            body.stateless_public
            or not body.save_id
            or not hasattr(companion, "capture_advisor_source")
            or not hasattr(companion, "ask_precomputed_with_context")
        ):
            raise HTTPException(
                409, detail={"code": "CHRONICLE_EVENT_CHANGED", "error": "Event unavailable"}
            )
        if body.save_id and save_id != body.save_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "The active campaign changed",
                    "code": "CAMPAIGN_CHANGED",
                },
            )
        if ingestion is not None and not save_id:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "Briefing not ready yet",
                    "code": "BRIEFING_NOT_READY",
                    "retry_after_ms": 2000,
                },
            )
        stateless_public = bool(body.stateless_public)
        conversation_id = (
            uuid.uuid4().hex
            if stateless_public
            else (
                body.conversation_id
                or uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    _scope_chat_session_key(save_id=save_id, client_key=body.session_key),
                ).hex
            )
        )
        request_id = body.request_id or uuid.uuid4().hex
        db = getattr(request.app.state, "db", None)
        scoped_session_key = (
            f"public:{save_id or 'none'}:{request_id}"
            if stateless_public
            else _scope_chat_session_key(save_id=save_id, client_key=conversation_id)
        )
        from backend.core.language import normalize_language

        output_language = normalize_language(body.language)
        bounded_message = body.message.strip()[:MAX_CHAT_MESSAGE_CHARS]
        with (
            _advisor_conversation_lock(f"request:{save_id}:{request_id}"),
            _advisor_conversation_lock(scoped_session_key),
        ):
            history_available = False
            if db is not None and save_id and not stateless_public:
                try:
                    conversation = db.get_advisor_conversation(save_id, conversation_id)
                    if body.conversation_id and conversation is None:
                        raise HTTPException(
                            status_code=404, detail={"error": "Conversation not found"}
                        )
                    if conversation is None:
                        db.create_advisor_conversation(save_id, conversation_id=conversation_id)
                    previous = db.get_advisor_turn_by_request(save_id, request_id)
                    if previous:
                        if (
                            previous["conversation_id"] != conversation_id
                            or previous["question"] != bounded_message
                            or previous.get("chronicle_event") != body.event_receipt
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "error": "Request ID already belongs to a different exchange",
                                    "code": "CHAT_REQUEST_CONFLICT",
                                },
                            )
                        return {
                            **{
                                key: previous.get(key)
                                for key in (
                                    "save_id",
                                    "empire_name",
                                    "conversation_id",
                                    "game_date",
                                    "source_hash",
                                    "snapshot_id",
                                    "story_revision",
                                    "response_time_ms",
                                    "model",
                                    "model_display",
                                    "requested_model",
                                    "requested_model_display",
                                    "model_routing",
                                    "completion",
                                    "resource_estimates",
                                    "chronicle_event",
                                    "provider",
                                )
                            },
                            "text": previous["answer"],
                            "turn_id": previous["id"],
                            "history_saved": True,
                        }
                    history_available = True
                except HTTPException:
                    raise
                except (sqlite3.Error, ValueError):
                    # An unavailable archive must not prevent a usable live reply.
                    history_available = False

            requested_model = (body.model or "").strip()[:120] or None
            start_time = time.time()
            source = None
            story_context = {"revision": NO_STORY, "parts": []}
            source_snapshot_id = None
            try:
                if hasattr(companion, "ask_precomputed_with_context"):
                    source = companion.capture_advisor_source(save_id=save_id)
                    if (
                        db is not None
                        and save_id
                        and not stateless_public
                        and not body.chronicle_event
                    ):
                        story_context, source_snapshot_id = StoryContinuity(
                            db
                        ).capture_advisor_context(
                            save_id,
                            source_hash=source.source_hash,
                            game_date=source.game_date,
                            language=output_language,
                        )
                    restored: list[dict[str, Any]] | None = [] if stateless_public else None
                    if history_available and not stateless_public and not body.chronicle_event:
                        try:
                            restored = db.get_advisor_turns(
                                save_id, conversation_id, limit=6, include_chronicle_events=False
                            )
                            restored = StoryContinuity(db).filter_restored_turns(
                                save_id,
                                restored,
                                story_context,
                                snapshot_id=source_snapshot_id,
                            )
                        except (sqlite3.Error, ValueError):
                            history_available = False
                    if body.chronicle_event:
                        source = _event_advisor_source(db, source, body)
                        source_snapshot_id = None
                        restored = []
                    reply = companion.ask_precomputed_with_context(
                        question=bounded_message,
                        session_key=scoped_session_key,
                        save_id=save_id,
                        model_name=requested_model,
                        model_routing_mode=body.model_routing_mode,
                        language=output_language,
                        source=source,
                        history_context=""
                        if stateless_public or body.chronicle_event
                        else story_prompt(story_context),
                        restored_turns=restored,
                        persist_memory=False,
                        record_conversation=not (stateless_public or body.chronicle_event),
                    )
                    response_text, elapsed, call_stats = reply.text, reply.elapsed, reply.stats
                    stored_answer = getattr(reply, "answer", None) or response_text
                else:
                    # Compatibility for older/custom companion implementations.
                    response_text, elapsed = companion.ask_precomputed(
                        question=bounded_message,
                        session_key=scoped_session_key,
                        save_id=save_id,
                        model_name=requested_model,
                        model_routing_mode=body.model_routing_mode,
                        language=body.language,
                    )
                    call_stats = companion.get_call_stats()
                    stored_answer = response_text
                if (
                    db is not None
                    and save_id
                    and not stateless_public
                    and not body.chronicle_event
                    and StoryContinuity(db).context(save_id, language=output_language)["revision"]
                    != story_context["revision"]
                ):
                    raise ChronicleConflict(
                        "The story continuation changed while this reply was prepared. Try again."
                    )
            except ChronicleConflict as exc:
                raise HTTPException(
                    409, detail={"code": "STORY_CHANGED", "error": str(exc)}
                ) from exc
            except AdvisorProviderError as exc:
                detail = {"error": str(exc), "code": exc.code}
                if getattr(exc, "reference", None):
                    detail["reference"] = exc.reference
                raise HTTPException(status_code=exc.status_code, detail=detail) from exc

            result = {
                "text": response_text,
                "save_id": source.save_id if source else save_id,
                "empire_name": source.empire_name if source else None,
                "game_date": source.game_date if source else precompute_status.get("game_date"),
                "source_hash": source.source_hash if source else None,
                "snapshot_id": source_snapshot_id,
                "story_revision": story_context["revision"],
                "conversation_id": conversation_id,
                "turn_id": None,
                "history_saved": False,
                "response_time_ms": int((time.time() - start_time) * 1000),
                "model": call_stats.get("model") or companion.get_advisor_model(),
                "model_display": call_stats.get("model_display"),
                "requested_model": call_stats.get("requested_model"),
                "requested_model_display": call_stats.get("requested_model_display"),
                "model_routing": call_stats.get("routing"),
                "completion": call_stats.get("completion"),
                "chronicle_event": body.event_receipt,
                "resource_estimates": []
                if stateless_public
                else call_stats.get("resource_estimates", []),
                "provider": call_stats.get("provider")
                or getattr(companion, "get_advisor_provider", lambda: "gemini")(),
            }
            if history_available and not call_stats.get("error"):
                try:
                    metadata = {
                        key: result[key]
                        for key in (
                            "empire_name",
                            "response_time_ms",
                            "model",
                            "model_display",
                            "requested_model",
                            "requested_model_display",
                            "model_routing",
                            "completion",
                            "resource_estimates",
                            "chronicle_event",
                            "provider",
                            "story_revision",
                        )
                    }
                    turn = db.save_advisor_turn(
                        save_id=result["save_id"],
                        conversation_id=conversation_id,
                        request_id=request_id,
                        question=bounded_message,
                        answer=stored_answer,
                        language=output_language,
                        game_date=result["game_date"],
                        source_hash=result["source_hash"],
                        snapshot_id=source_snapshot_id,
                        response=metadata,
                    )
                    result["turn_id"], result["history_saved"] = turn["id"], True
                except (sqlite3.Error, ValueError):
                    # Keep the generated answer visible and honestly report that it is unsaved.
                    pass
            return result

    @app.post("/api/chat/stream", dependencies=[Depends(verify_token)])
    async def chat_stream(request: Request, body: ChatRequest) -> StreamingResponse:
        """Streaming Advisor endpoint emitting SSE delta/reset/done/error frames.

        Preserves identical pre-flight checks, per-conversation serialization,
        story continuity, and idempotency semantics as ``POST /api/chat`` while
        keeping all blocking locks/SQLite work off the asyncio event loop,
        actively aborting upstream provider calls on client disconnect, and
        atomically coordinating cancellation with turn persistence.
        """
        from backend.core.language import normalize_language

        def _format_sse(event_name: str, payload: dict[str, Any]) -> str:
            return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        def _previous_turn_response(previous: dict[str, Any]) -> dict[str, Any]:
            return {
                **{
                    key: previous.get(key)
                    for key in (
                        "save_id",
                        "conversation_id",
                        "game_date",
                        "source_hash",
                        "snapshot_id",
                        "story_revision",
                        "response_time_ms",
                        "model",
                        "model_display",
                        "requested_model",
                        "requested_model_display",
                        "model_routing",
                        "completion",
                        "resource_estimates",
                        "chronicle_event",
                        "provider",
                    )
                },
                "text": previous["answer"],
                "turn_id": previous["id"],
                "history_saved": True,
            }

        def _preflight() -> dict[str, Any]:
            companion = getattr(request.app.state, "companion", None)
            ingestion = getattr(request.app.state, "ingestion", None)

            if companion is None:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "Companion not initialized",
                        "code": "COMPANION_NOT_INITIALIZED",
                        "retry_after_ms": 2000,
                    },
                )

            if ingestion is not None:
                health = ingestion.get_health_payload()
                if not health.get("save_loaded", False):
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "error": "No save file loaded",
                            "code": "NO_SAVE_LOADED",
                            "retry_after_ms": 2000,
                        },
                    )
                if not health.get("precompute_ready", False):
                    with contextlib.suppress(Exception):
                        ingestion.request_t2_on_demand(force_if_stalled_seconds=None)
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "error": "Briefing not ready yet",
                            "code": "BRIEFING_NOT_READY",
                            "retry_after_ms": 2000,
                        },
                    )
            else:
                if not companion.is_loaded:
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "error": "No save file loaded",
                            "code": "NO_SAVE_LOADED",
                            "retry_after_ms": 2000,
                        },
                    )

            precompute_status = companion.get_precompute_status()
            if not precompute_status.get("ready", False):
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "Briefing not ready yet",
                        "code": "BRIEFING_NOT_READY",
                        "retry_after_ms": 2000,
                    },
                )

            save_id, _ = _resolve_current_save_id(request)
            if body.chronicle_event and (
                body.stateless_public
                or not body.save_id
                or not hasattr(companion, "capture_advisor_source")
                or not hasattr(companion, "ask_precomputed_with_context")
            ):
                raise HTTPException(
                    409, detail={"code": "CHRONICLE_EVENT_CHANGED", "error": "Event unavailable"}
                )
            if body.save_id and save_id != body.save_id:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "The active campaign changed",
                        "code": "CAMPAIGN_CHANGED",
                    },
                )
            request_id = body.request_id or uuid.uuid4().hex
            if body.stateless_public:
                # A public request must never read, replay or append a private turn.
                db = None
                conversation_id = uuid.uuid4().hex
                scoped_session_key = f"public:{save_id or 'none'}:{request_id}"
            else:
                conversation_id = (
                    body.conversation_id
                    or uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        _scope_chat_session_key(save_id=save_id, client_key=body.session_key),
                    ).hex
                )
                db = getattr(request.app.state, "db", None)
                scoped_session_key = _scope_chat_session_key(
                    save_id=save_id, client_key=conversation_id
                )
            output_language = normalize_language(body.language)
            bounded_message = body.message.strip()[:MAX_CHAT_MESSAGE_CHARS]
            requested_model = (body.model or "").strip()[:120] or None

            cached_reply: dict[str, Any] | None = None
            if db is not None and save_id:
                try:
                    conversation = db.get_advisor_conversation(save_id, conversation_id)
                    if body.conversation_id and conversation is None:
                        raise HTTPException(
                            status_code=404, detail={"error": "Conversation not found"}
                        )
                    if conversation is None:
                        db.create_advisor_conversation(save_id, conversation_id=conversation_id)
                    previous = db.get_advisor_turn_by_request(save_id, request_id)
                    if previous:
                        if (
                            previous["conversation_id"] != conversation_id
                            or previous["question"] != bounded_message
                            or previous.get("chronicle_event") != body.event_receipt
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "error": "Request ID already belongs to a different exchange",
                                    "code": "CHAT_REQUEST_CONFLICT",
                                },
                            )
                        cached_reply = _previous_turn_response(previous)
                except HTTPException:
                    raise
                except (sqlite3.Error, ValueError):
                    pass

            if cached_reply is None and hasattr(companion, "capture_advisor_source"):
                try:
                    preflight_source = companion.capture_advisor_source(save_id=save_id)
                    if body.chronicle_event:
                        _event_advisor_source(db, preflight_source, body)
                    elif db is not None and save_id:
                        StoryContinuity(db).capture_advisor_context(
                            save_id,
                            source_hash=preflight_source.source_hash,
                            game_date=preflight_source.game_date,
                            language=output_language,
                        )
                except ChronicleConflict as exc:
                    raise HTTPException(
                        409, detail={"code": "STORY_CHANGED", "error": str(exc)}
                    ) from exc
                except AdvisorProviderError as exc:
                    detail: dict[str, Any] = {"error": str(exc), "code": exc.code}
                    if getattr(exc, "reference", None):
                        detail["reference"] = exc.reference
                    raise HTTPException(status_code=exc.status_code, detail=detail) from exc

            return {
                "companion": companion,
                "precompute_status": precompute_status,
                "save_id": save_id,
                "conversation_id": conversation_id,
                "request_id": request_id,
                "db": db,
                "scoped_session_key": scoped_session_key,
                "output_language": output_language,
                "bounded_message": bounded_message,
                "requested_model": requested_model,
                "cached_reply": cached_reply,
            }

        ctx = await run_in_threadpool(_preflight)
        cached_reply = ctx["cached_reply"]
        if cached_reply is not None:

            async def _cached_stream() -> AsyncIterator[str]:
                if cached_reply.get("text"):
                    yield _format_sse("delta", {"delta": cached_reply["text"]})
                yield _format_sse("done", cached_reply)

            return StreamingResponse(
                _cached_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        companion = ctx["companion"]
        precompute_status = ctx["precompute_status"]
        save_id = ctx["save_id"]
        conversation_id = ctx["conversation_id"]
        request_id = ctx["request_id"]
        db = ctx["db"]
        scoped_session_key = ctx["scoped_session_key"]
        output_language = ctx["output_language"]
        bounded_message = ctx["bounded_message"]
        requested_model = ctx["requested_model"]

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        cancel_event = CancellationToken()
        commit_lock = threading.Lock()
        commit_state = {"committed": False}
        start_time = time.time()

        def _enqueue(item: tuple[str, dict[str, Any]] | None) -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def _request_cancel() -> None:
            with commit_lock:
                if not commit_state["committed"]:
                    cancel_event.set(wait_for_hooks=False)

        def _worker() -> None:
            try:
                with (
                    _advisor_conversation_lock(f"request:{save_id}:{request_id}"),
                    _advisor_conversation_lock(scoped_session_key),
                ):
                    if cancel_event.is_set():
                        return

                    history_available = False
                    if db is not None and save_id:
                        try:
                            conversation = db.get_advisor_conversation(save_id, conversation_id)
                            if body.conversation_id and conversation is None:
                                _enqueue(
                                    (
                                        "error",
                                        {"error": "Conversation not found", "http_status": 404},
                                    )
                                )
                                return
                            if conversation is None:
                                db.create_advisor_conversation(
                                    save_id, conversation_id=conversation_id
                                )
                            previous = db.get_advisor_turn_by_request(save_id, request_id)
                            if previous:
                                if (
                                    previous["conversation_id"] != conversation_id
                                    or previous["question"] != bounded_message
                                    or previous.get("chronicle_event") != body.event_receipt
                                ):
                                    _enqueue(
                                        (
                                            "error",
                                            {
                                                "error": "Request ID already belongs to a different exchange",
                                                "code": "CHAT_REQUEST_CONFLICT",
                                                "http_status": 409,
                                            },
                                        )
                                    )
                                    return
                                reply_payload = _previous_turn_response(previous)
                                if reply_payload.get("text"):
                                    _enqueue(("delta", {"delta": reply_payload["text"]}))
                                _enqueue(("done", reply_payload))
                                return
                            history_available = True
                        except (sqlite3.Error, ValueError):
                            history_available = False

                    source = None
                    story_context: dict[str, Any] = {"revision": NO_STORY, "parts": []}
                    source_snapshot_id = None
                    restored = [] if body.stateless_public else None
                    if hasattr(companion, "capture_advisor_source"):
                        source = companion.capture_advisor_source(save_id=save_id)
                        if db is not None and save_id and not body.chronicle_event:
                            story_context, source_snapshot_id = StoryContinuity(
                                db
                            ).capture_advisor_context(
                                save_id,
                                source_hash=source.source_hash,
                                game_date=source.game_date,
                                language=output_language,
                            )
                        if (
                            history_available
                            and db is not None
                            and save_id
                            and not body.chronicle_event
                        ):
                            try:
                                restored = db.get_advisor_turns(
                                    save_id,
                                    conversation_id,
                                    limit=6,
                                    include_chronicle_events=False,
                                )
                                restored = StoryContinuity(db).filter_restored_turns(
                                    save_id,
                                    restored,
                                    story_context,
                                    snapshot_id=source_snapshot_id,
                                )
                            except (sqlite3.Error, ValueError):
                                history_available = False

                    if cancel_event.is_set():
                        return

                    if body.chronicle_event:
                        source = _event_advisor_source(db, source, body)
                        source_snapshot_id = None
                        restored = []
                    reply = None
                    if hasattr(companion, "ask_precomputed_stream"):
                        for ev in companion.ask_precomputed_stream(
                            question=bounded_message,
                            session_key=scoped_session_key,
                            save_id=save_id,
                            model_name=requested_model,
                            model_routing_mode=body.model_routing_mode,
                            language=output_language,
                            source=source,
                            history_context=""
                            if body.stateless_public or body.chronicle_event
                            else story_prompt(story_context),
                            restored_turns=restored,
                            persist_memory=False,
                            record_conversation=not (body.stateless_public or body.chronicle_event),
                            cancel_event=cancel_event,
                        ):
                            if cancel_event.is_set():
                                return
                            ev_type = ev.get("type")
                            if ev_type == "delta" and ev.get("delta"):
                                _enqueue(("delta", {"delta": ev["delta"]}))
                            elif ev_type == "reset":
                                _enqueue(("reset", {}))
                            elif ev_type == "done":
                                reply = ev.get("reply")
                        if reply is None:
                            raise AdvisorProviderError(
                                "The Advisor did not finish the response",
                                code="PROVIDER_INVALID_RESPONSE",
                            )
                        response_text, call_stats = reply.text, reply.stats
                        stored_answer = getattr(reply, "answer", None) or response_text
                    elif hasattr(companion, "ask_precomputed_with_context"):
                        reply = companion.ask_precomputed_with_context(
                            question=bounded_message,
                            session_key=scoped_session_key,
                            save_id=save_id,
                            model_name=requested_model,
                            model_routing_mode=body.model_routing_mode,
                            language=output_language,
                            source=source,
                            history_context=""
                            if body.stateless_public or body.chronicle_event
                            else story_prompt(story_context),
                            restored_turns=restored,
                            persist_memory=False,
                            record_conversation=not (body.stateless_public or body.chronicle_event),
                        )
                        if cancel_event.is_set():
                            return
                        response_text, call_stats = reply.text, reply.stats
                        stored_answer = getattr(reply, "answer", None) or response_text
                        if response_text:
                            _enqueue(("delta", {"delta": response_text}))
                    else:
                        response_text, _ = companion.ask_precomputed(
                            question=bounded_message,
                            session_key=scoped_session_key,
                            save_id=save_id,
                            model_name=requested_model,
                            model_routing_mode=body.model_routing_mode,
                            language=body.language,
                        )
                        if cancel_event.is_set():
                            return
                        call_stats = companion.get_call_stats()
                        stored_answer = response_text
                        if response_text:
                            _enqueue(("delta", {"delta": response_text}))

                    with commit_lock:
                        if cancel_event.is_set():
                            return
                        if (
                            db is not None
                            and save_id
                            and not body.chronicle_event
                            and StoryContinuity(db).context(save_id, language=output_language)[
                                "revision"
                            ]
                            != story_context["revision"]
                        ):
                            raise ChronicleConflict(
                                "The story continuation changed while this reply was prepared. Try again."
                            )

                        result = {
                            "text": response_text,
                            "save_id": source.save_id if source else save_id,
                            "game_date": source.game_date
                            if source
                            else precompute_status.get("game_date"),
                            "source_hash": source.source_hash if source else None,
                            "snapshot_id": source_snapshot_id,
                            "story_revision": story_context["revision"],
                            "conversation_id": conversation_id,
                            "turn_id": None,
                            "history_saved": False,
                            "response_time_ms": int((time.time() - start_time) * 1000),
                            "model": call_stats.get("model") or companion.get_advisor_model(),
                            "model_display": call_stats.get("model_display"),
                            "requested_model": call_stats.get("requested_model"),
                            "requested_model_display": call_stats.get("requested_model_display"),
                            "model_routing": call_stats.get("routing"),
                            "completion": call_stats.get("completion"),
                            "chronicle_event": body.event_receipt,
                            "resource_estimates": []
                            if body.stateless_public
                            else call_stats.get("resource_estimates", []),
                            "provider": call_stats.get("provider")
                            or getattr(companion, "get_advisor_provider", lambda: "gemini")(),
                        }
                        if history_available and db is not None and not call_stats.get("error"):
                            try:
                                metadata = {
                                    key: result[key]
                                    for key in (
                                        "response_time_ms",
                                        "model",
                                        "model_display",
                                        "requested_model",
                                        "requested_model_display",
                                        "model_routing",
                                        "completion",
                                        "resource_estimates",
                                        "chronicle_event",
                                        "provider",
                                        "story_revision",
                                    )
                                }
                                turn = db.save_advisor_turn(
                                    save_id=result["save_id"],
                                    conversation_id=conversation_id,
                                    request_id=request_id,
                                    question=bounded_message,
                                    answer=stored_answer,
                                    language=output_language,
                                    game_date=result["game_date"],
                                    source_hash=result["source_hash"],
                                    snapshot_id=source_snapshot_id,
                                    response=metadata,
                                )
                                result["turn_id"], result["history_saved"] = turn["id"], True
                            except (sqlite3.Error, ValueError):
                                pass
                        commit_state["committed"] = True
                    _enqueue(("done", result))
            except AdvisorRequestCancelledError:
                return
            except ChronicleConflict as exc:
                _enqueue(
                    (
                        "error",
                        {"error": str(exc), "code": "STORY_CHANGED", "http_status": 409},
                    )
                )
            except AdvisorProviderError as exc:
                err_payload: dict[str, Any] = {
                    "error": str(exc),
                    "code": exc.code,
                    "http_status": exc.status_code,
                }
                if getattr(exc, "reference", None):
                    err_payload["reference"] = exc.reference
                _enqueue(("error", err_payload))
            except Exception as exc:
                ref = error_reference(exc)
                _enqueue(
                    (
                        "error",
                        {
                            "error": "The Advisor hit an unexpected internal error. Please try again.",
                            "code": "ADVISOR_INTERNAL_ERROR",
                            "http_status": 500,
                            "reference": ref,
                        },
                    )
                )
            finally:
                _enqueue(None)

        async def _event_stream() -> AsyncIterator[str]:
            worker_thread = threading.Thread(
                target=_worker, name="advisor-chat-stream", daemon=True
            )
            worker_thread.start()
            completed = False
            last_keepalive = time.monotonic()
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=0.25)
                    except (asyncio.TimeoutError, TimeoutError):
                        if await request.is_disconnected():
                            _request_cancel()
                            break
                        now = time.monotonic()
                        if now - last_keepalive >= 10.0:
                            last_keepalive = now
                            yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    ev_name, payload = item
                    if ev_name == "done":
                        completed = True
                    yield _format_sse(ev_name, payload)
            except asyncio.CancelledError:
                _request_cancel()
                raise
            finally:
                if not completed:
                    _request_cancel()

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/sessions", dependencies=[Depends(verify_token)])
    def get_sessions(request: Request) -> dict[str, Any]:
        """Get list of all sessions with snapshot stats.

        Returns sessions ordered by started_at DESC with empire name, dates, and snapshot counts.
        """
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        sessions_data = db.get_sessions(limit=50)

        # Format response according to API spec
        sessions = []
        for session in sessions_data:
            latest_game_date = _pick_latest_game_date(
                session.get("last_game_date_computed"),
                session.get("last_game_date"),
            )
            sessions.append(
                {
                    "id": session["id"],
                    "save_id": session["save_id"],
                    "empire_name": session["empire_name"],
                    "started_at": session["started_at"],
                    "ended_at": session["ended_at"],
                    "first_game_date": session["first_game_date"],
                    "last_game_date": latest_game_date,
                    "snapshot_count": session["snapshot_count"],
                    "is_active": session["ended_at"] is None,
                }
            )

        return {"sessions": sessions}

    @app.get("/api/playthroughs", dependencies=[Depends(verify_token)])
    def get_playthroughs(
        request: Request,
        language: str = "en",
        include_trashed: bool = True,
    ) -> dict[str, Any]:
        """Return read-only campaign summaries for the Chronicle history manager."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(language)
        current_save_id, _ = _resolve_current_save_id(request)
        items = db.get_playthroughs(
            language=output_language,
            include_trashed=include_trashed,
        )
        for item in items:
            item["is_current"] = bool(current_save_id and item.get("save_id") == current_save_id)
        return {
            "playthroughs": items,
            "current_save_id": current_save_id,
            "language": output_language,
        }

    @app.get(
        "/api/playthroughs/{save_id}/chronicle",
        dependencies=[Depends(verify_token)],
    )
    def get_cached_playthrough_chronicle(
        request: Request,
        save_id: str,
        language: str = "en",
    ) -> dict[str, Any]:
        """Read an existing Chronicle without provider initialization or cache writes."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(language)
        if db.get_playthrough(save_id, language=output_language) is None:
            raise HTTPException(status_code=404, detail={"error": "Playthrough not found"})
        # Read the draft first, so a chapter saved in between is in one of the two.
        drafts = read_draft(save_id, output_language)
        cached = db.get_cached_chronicle_for_save(save_id, language=output_language)
        response = _cached_chronicle_response(cached)
        saved = {chapter["number"] for chapter in response["chapters"]}
        # A chapter being rewritten is saved already; its old text stays until the end.
        return {
            **response,
            "drafts": [p for p in drafts if p["rewrite"] or p["number"] not in saved],
        }

    @app.get(
        "/api/playthroughs/{save_id}/chronicle/chapters/{chapter_number}/events",
        dependencies=[Depends(verify_token)],
    )
    def get_chronicle_chapter_events(
        request: Request,
        save_id: str,
        chapter_number: Annotated[int, ApiPath(ge=1)],
        language: str = "en",
        expected_chapter_id: str | None = None,
    ) -> dict[str, Any]:
        """Read bounded recorded source events for one finalized Chronicle chapter on demand."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(language)
        try:
            return db.get_chapter_source_events(
                save_id=save_id,
                chapter_number=chapter_number,
                language=output_language,
                expected_chapter_id=(expected_chapter_id or "").strip() or None,
            )
        except ChronicleConflict as exc:
            _raise_chronicle_value_error(exc)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc.args[0])}) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"error": "Stored chapter data could not be read"}
            ) from exc

    @app.get(
        "/api/playthroughs/{save_id}/timeline",
        dependencies=[Depends(verify_token)],
    )
    def get_playthrough_timeline(
        request: Request,
        save_id: str,
        max_points: Annotated[int, Query(ge=2, le=500)] = 120,
    ) -> dict[str, Any]:
        """Return live-timeline empire telemetry series and milestones for one campaign."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        try:
            return db.get_campaign_timeline(save_id=save_id, max_points=max_points)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc.args[0])}) from exc

    @app.get(
        "/api/playthroughs/{save_id}/catchup",
        dependencies=[Depends(verify_token)],
    )
    def get_playthrough_catchup(
        request: Request,
        save_id: str,
        language: str = "en",
    ) -> dict[str, Any]:
        """Return a deterministic, zero-LLM 'Since You Last Played' brief for one campaign."""
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(language)
        try:
            return db.get_campaign_catchup(save_id=save_id, language=output_language)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc.args[0])}) from exc

    def mutate_chronicle_chapter(
        request: Request,
        save_id: str,
        chapter_number: int,
        body: ChronicleChapterEditRequest | ChronicleChapterUndoRequest,
        *,
        undo: bool,
    ) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        language = normalize_language(body.language)
        try:
            saved = db.edit_chronicle_chapter(
                save_id=save_id,
                chapter_number=chapter_number,
                language=language,
                expected_revision=body.expected_revision,
                undo=undo,
                narrative=body.narrative if isinstance(body, ChronicleChapterEditRequest) else "",
                title=body.title if isinstance(body, ChronicleChapterEditRequest) else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
        except ValueError as exc:
            _raise_chronicle_value_error(exc)
        return _cached_chronicle_response(saved)

    @app.put(
        "/api/playthroughs/{save_id}/chronicle/chapters/{chapter_number}",
        dependencies=[Depends(verify_token)],
    )
    def edit_chronicle_chapter(
        request: Request,
        save_id: str,
        chapter_number: Annotated[int, ApiPath(ge=1)],
        body: ChronicleChapterEditRequest,
    ) -> dict[str, Any]:
        return mutate_chronicle_chapter(request, save_id, chapter_number, body, undo=False)

    @app.post(
        "/api/playthroughs/{save_id}/chronicle/chapters/{chapter_number}/undo",
        dependencies=[Depends(verify_token)],
    )
    def undo_chronicle_chapter(
        request: Request,
        save_id: str,
        chapter_number: Annotated[int, ApiPath(ge=1)],
        body: ChronicleChapterUndoRequest,
    ) -> dict[str, Any]:
        return mutate_chronicle_chapter(request, save_id, chapter_number, body, undo=True)

    @app.post(
        "/api/playthroughs/{save_id}/label",
        dependencies=[Depends(verify_token)],
    )
    def set_playthrough_label(
        request: Request,
        save_id: str,
        body: PlaythroughLabelRequest,
    ) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        try:
            db.set_playthrough_label(save_id, body.display_label)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
        return {"save_id": save_id, "display_label": (body.display_label or "").strip() or None}

    @app.post(
        "/api/playthroughs/{save_id}/trash",
        dependencies=[Depends(verify_token)],
    )
    def trash_playthrough(request: Request, save_id: str) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        if _is_active_or_loading_playthrough(request, save_id):
            raise HTTPException(
                status_code=409,
                detail={"error": "The currently loaded campaign cannot be moved to Trash"},
            )
        try:
            db.trash_playthrough(save_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
        return {"save_id": save_id, "trashed": True}

    @app.post(
        "/api/playthroughs/{save_id}/restore",
        dependencies=[Depends(verify_token)],
    )
    def restore_playthrough(request: Request, save_id: str) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        try:
            db.restore_playthrough(save_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
        return {"save_id": save_id, "trashed": False}

    @app.post(
        "/api/playthroughs/{save_id}/reset-chronicle",
        dependencies=[Depends(verify_token)],
    )
    def reset_playthrough_chronicle(
        request: Request,
        save_id: str,
        body: ChronicleResetRequest,
    ) -> dict[str, Any]:
        if not body.confirm:
            raise HTTPException(status_code=400, detail={"error": "Reset requires confirm=true"})
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(body.language)
        with _chronicle_operation_guard(save_id, whole_save=True):
            try:
                rows_reset = db.reset_chronicle(
                    save_id, language=output_language, expected_revision=body.expected_revision
                )
            except ChronicleConflict as exc:
                _raise_chronicle_value_error(exc)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
            return {
                "chronicle_revision": cached_chronicle_response(
                    db.get_cached_chronicle_for_save(save_id, language=output_language)
                )["chronicle_revision"],
                "save_id": save_id,
                "language": output_language,
                "reset": True,
                "rows_reset": rows_reset,
                "can_undo": True,
            }

    @app.post(
        "/api/playthroughs/{save_id}/undo-reset",
        dependencies=[Depends(verify_token)],
    )
    def undo_playthrough_chronicle_reset(
        request: Request,
        save_id: str,
        body: ChronicleResetRequest,
    ) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        from backend.core.language import normalize_language

        output_language = normalize_language(body.language)
        with _chronicle_operation_guard(save_id, language=output_language):
            try:
                restored = db.undo_chronicle_reset(
                    save_id, language=output_language, expected_revision=body.expected_revision
                )
            except ChronicleConflict as exc:
                _raise_chronicle_value_error(exc)
            if not restored:
                raise HTTPException(status_code=404, detail={"error": "No Chronicle reset to undo"})
            return {"save_id": save_id, "language": output_language, "restored": True}

    @app.delete("/api/playthroughs/{save_id}", dependencies=[Depends(verify_token)])
    def delete_playthrough(
        request: Request,
        save_id: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        if not confirm:
            raise HTTPException(status_code=400, detail={"error": "Deletion requires confirm=true"})
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        if _is_active_or_loading_playthrough(request, save_id):
            raise HTTPException(
                status_code=409,
                detail={"error": "The currently loaded campaign cannot be deleted"},
            )
        playthrough = db.get_playthrough(save_id)
        if playthrough is None:
            raise HTTPException(status_code=404, detail={"error": "Playthrough not found"})
        if not playthrough.get("is_trashed"):
            raise HTTPException(
                status_code=409,
                detail={"error": "Move the campaign to Trash before deleting it permanently"},
            )
        with _chronicle_operation_guard(save_id, whole_save=True):
            try:
                deleted = db.delete_playthrough(save_id, require_trashed=True)
            except PlaythroughNotTrashedError as exc:
                raise HTTPException(status_code=409, detail={"error": str(exc)}) from exc
            except ValueError as exc:
                raise HTTPException(status_code=404, detail={"error": str(exc)}) from exc
            return {"save_id": save_id, "deleted": True, "counts": deleted}

    @app.get("/api/history/storage", dependencies=[Depends(verify_token)])
    def get_history_storage(request: Request) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        return db.get_db_stats()

    @app.post("/api/history/backup", dependencies=[Depends(verify_token)])
    def backup_history(
        request: Request,
        body: HistoryBackupRequest,
    ) -> dict[str, Any]:
        db = getattr(request.app.state, "db", None)
        if db is None:
            raise HTTPException(status_code=503, detail={"error": "Database not initialized"})
        try:
            return db.create_backup(body.destination)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise HTTPException(status_code=400, detail={"error": str(exc)}) from exc

    @app.get("/api/sessions/{session_id}/events", dependencies=[Depends(verify_token)])
    def get_session_events(
        request: Request,
        session_id: str,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        """Get events for a specific session.

        Returns events ordered by captured_at DESC with game_date, event_type, summary, and data.
        """
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        # Check if session exists
        session = db.get_session_by_id(session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "Session not found"},
            )

        # Get events for the session
        events_data = db.get_recent_events(session_id=session_id, limit=limit)

        # Format response according to API spec
        events = []
        for event in events_data:
            data_json = event.get("data_json")
            data = {}
            if data_json:
                with contextlib.suppress(Exception):
                    data = json.loads(data_json)

            events.append(
                {
                    "id": event["id"],
                    "game_date": event["game_date"],
                    "event_type": event["event_type"],
                    "summary": event["summary"],
                    "data": data,
                }
            )

        return {"events": events}

    @app.post("/api/end-session", dependencies=[Depends(verify_token)])
    def end_session(request: Request) -> dict[str, Any]:
        """End the current active session.

        Returns the session ID, ended_at timestamp, and snapshot count.
        Returns 400 if no active session exists.
        """
        ingestion = getattr(request.app.state, "ingestion", None)
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        if ingestion is not None:
            status = ingestion.get_status()
            if not status.get("t2_ready"):
                raise HTTPException(
                    status_code=400,
                    detail={"error": "No active session - briefing not ready yet"},
                )

        save_id, err = _resolve_current_save_id(request)
        if err or not save_id:
            raise HTTPException(
                status_code=400,
                detail={"error": "No active session found for current save"},
            )

        # Check for active session
        active_session_id = db.get_active_session_id(save_id)
        if not active_session_id:
            raise HTTPException(
                status_code=400,
                detail={"error": "No active session found for current save"},
            )

        # End the session
        db.end_active_sessions_for_save(save_id=save_id)

        # Get stats for the ended session
        stats = db.get_session_snapshot_stats(active_session_id)

        # Get ended_at timestamp (current time since we just ended it)
        ended_at = int(time.time())

        return {
            "session_id": active_session_id,
            "ended_at": ended_at,
            "snapshot_count": stats.get("snapshot_count", 0),
        }

    @app.post("/api/recap", dependencies=[Depends(verify_token)])
    def generate_recap(request: Request, body: RecapRequest) -> dict[str, Any]:
        """Generate a recap summary for a session.

        Returns a narrative recap of events and key changes during the session.
        Supports two styles:
        - "summary": Fast deterministic recap (default)
        - "dramatic": LLM-powered dramatic narrative

        Note: This is a sync endpoint because provider clients are synchronous.
        FastAPI runs sync endpoints in a threadpool.
        """
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        # Check if session exists
        session = db.get_session_by_id(body.session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "Session not found"},
            )

        # Get session stats for date range
        stats = db.get_session_snapshot_stats(body.session_id)
        first_date = stats.get("first_game_date")
        last_date = stats.get("last_game_date")

        # Build date range string
        if first_date and last_date:
            date_range = f"{first_date} - {last_date}"
        elif first_date:
            date_range = f"{first_date} - ongoing"
        elif last_date:
            date_range = f"unknown - {last_date}"
        else:
            date_range = "No snapshots"

        # Use ChronicleGenerator for both styles
        from backend.core.chronicle import ChronicleGenerator

        shared_gen = _shared_chronicle_provider_generator(request)
        gen_kwargs: dict[str, Any] = {"db": db, "model_routing_mode": body.model_routing_mode}
        if shared_gen is not None:
            gen_kwargs["provider_generator"] = shared_gen
        generator = ChronicleGenerator(**gen_kwargs)

        try:
            result = generator.generate_recap(
                session_id=body.session_id,
                style=body.style,
                model_routing_mode=body.model_routing_mode,
                language=body.language,
            )
            result["date_range"] = date_range
            return result
        except AdvisorProviderError as e:
            _raise_provider_error(e)
        except ValueError as e:
            _raise_chronicle_value_error(e)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail={"error": f"Recap generation failed: {str(e)}"},
            )
        finally:
            generator.close()

    @app.post("/api/chronicle", dependencies=[Depends(verify_token)])
    def generate_chronicle(request: Request, body: ChronicleRequest) -> dict[str, Any]:
        """Generate a full LLM-powered chronicle for a session.

        Returns a dramatic, multi-chapter narrative of the empire's history.
        Chronicles are cached and regenerated when significant new events occur.

        Note: This is a sync endpoint (def, not async def) because the
        provider clients are synchronous. FastAPI runs sync endpoints in a
        threadpool, avoiding event loop blocking.
        """
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        # Check if session exists
        session = db.get_session_by_id(body.session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "Session not found"},
            )

        # Prevent request storms from spawning concurrent LLM calls.
        # Chronicle generation can be network-intensive; serialize per-save.
        save_id = (
            db.get_save_id_for_session(body.session_id) or session.get("save_id") or body.session_id
        )
        from backend.core.language import normalize_language

        language = normalize_language(body.language)
        with (
            _chronicle_operation_guard(save_id, language=language),
            open_draft(save_id, language) as draft,
        ):
            from backend.core.chronicle import ChronicleGenerator

            shared_gen = _shared_chronicle_provider_generator(request)
            gen_kwargs: dict[str, Any] = {
                "db": db,
                "draft": draft,
                "model_routing_mode": body.model_routing_mode,
            }
            if shared_gen is not None:
                gen_kwargs["provider_generator"] = shared_gen
            generator = ChronicleGenerator(**gen_kwargs)

            try:
                result = generator.generate_chronicle(
                    session_id=body.session_id,
                    force_refresh=body.force_refresh,
                    chapter_only=body.chapter_only,
                    refresh_mode=body.refresh_mode,
                    model_routing_mode=body.model_routing_mode,
                    language=language,
                )
                return result
            except AdvisorProviderError as e:
                _raise_provider_error(e)
            except ValueError as e:
                _raise_chronicle_value_error(e)
            except Exception as e:
                raise HTTPException(
                    status_code=500,
                    detail={"error": f"Chronicle generation failed: {str(e)}"},
                )
            finally:
                generator.close()

    @app.post("/api/chronicle/regenerate-chapter", dependencies=[Depends(verify_token)])
    def regenerate_chapter(
        request: Request,
        body: RegenerateChapterRequest,
    ) -> dict[str, Any]:
        """Regenerate a specific finalized chapter.

        Requires confirm=true to proceed. Marks downstream chapters as context_stale.

        Returns:
            The regenerated chapter and list of stale chapter numbers.
        """
        db = getattr(request.app.state, "db", None)

        if db is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "Database not initialized"},
            )

        # Check if session exists
        session = db.get_session_by_id(body.session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "Session not found"},
            )

        save_id = (
            db.get_save_id_for_session(body.session_id) or session.get("save_id") or body.session_id
        )
        from backend.core.language import normalize_language

        language = normalize_language(body.language)
        with (
            _chronicle_operation_guard(save_id, language=language),
            open_draft(save_id, language) as draft,
        ):
            from backend.core.chronicle import ChronicleGenerator

            shared_gen = _shared_chronicle_provider_generator(request)
            gen_kwargs: dict[str, Any] = {
                "db": db,
                "draft": draft,
                "model_routing_mode": body.model_routing_mode,
            }
            if shared_gen is not None:
                gen_kwargs["provider_generator"] = shared_gen
            generator = ChronicleGenerator(**gen_kwargs)

            try:
                result = generator.regenerate_chapter(
                    session_id=body.session_id,
                    chapter_number=body.chapter_number,
                    confirm=body.confirm,
                    expected_revision=body.expected_revision,
                    regeneration_instructions=body.regeneration_instructions,
                    model_routing_mode=body.model_routing_mode,
                    language=language,
                )
                return result
            except AdvisorProviderError as e:
                _raise_provider_error(e)
            except ValueError as e:
                _raise_chronicle_value_error(e)
            except Exception as e:
                raise HTTPException(
                    status_code=500,
                    detail={"error": f"Chapter regeneration failed: {str(e)}"},
                )
            finally:
                generator.close()

    return app
