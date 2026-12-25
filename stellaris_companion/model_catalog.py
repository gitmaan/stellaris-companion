"""Conservative family selection from provider catalogs, shared with Electron.

Only known stable naming patterns are eligible. New names fail closed until the
family definition is updated; provider 'latest' aliases can include previews.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import Future
from datetime import date, datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from typing import Any

MODEL_CATALOG = json.loads(Path(__file__).with_name("model_catalog.json").read_text())
SELECTION_PREFIX = MODEL_CATALOG["selectionPrefix"]
CatalogLoader = Callable[[], list[dict[str, Any]]]
_UNSTABLE = re.compile(r"\b(?:preview|experimental|exp|beta|alpha|deprecated)\b", re.I)


def selection_family(model: str, provider: str) -> str | None:
    if not model.startswith(SELECTION_PREFIX):
        return None
    family = model.removeprefix(SELECTION_PREFIX)
    if provider not in MODEL_CATALOG["families"].get(family, {}).get("patterns", {}):
        raise ValueError("This latest-stable model family is not supported by the provider.")
    return family


def stable_family_models(
    entries: list[dict[str, Any]], provider: str, family: str, *, today: date | None = None
) -> list[dict[str, Any]]:
    """Return eligible concrete models newest first, never an unverified alias."""
    pattern = MODEL_CATALOG["families"].get(family, {}).get("patterns", {}).get(provider)
    if not pattern:
        return []
    today = today or datetime.now(timezone.utc).date()
    candidates = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id") or entry.get("name") or "").removeprefix("models/")
        match = re.fullmatch(pattern, model_id)
        label = str(
            entry.get("display_name") or entry.get("displayName") or entry.get("name") or ""
        )
        if not match or model_id in seen or _UNSTABLE.search(label):
            continue
        expiry = entry.get("expiration_date")
        if expiry:
            try:
                if date.fromisoformat(str(expiry)[:10]) <= today:
                    continue
            except ValueError:
                continue
        if provider == "openrouter":
            architecture = entry.get("architecture")
            modalities = (
                architecture.get("output_modalities") if isinstance(architecture, dict) else None
            )
            endpoints = entry.get("endpoints")
            if isinstance(modalities, list) and "text" not in modalities:
                continue
            if isinstance(endpoints, list) and "/api/v1/chat/completions" not in endpoints:
                continue
        else:
            actions = entry.get("supported_actions") or entry.get("supportedGenerationMethods")
            if not isinstance(actions, list) or "generateContent" not in actions:
                continue
        version = [int(part) for part in match[1].split(".")]
        version = tuple((version + [0, 0, 0])[:3])
        revision = int(match[2] or 0) if len(match.groups()) > 1 else 0
        created = entry.get("created")
        created = (
            created if isinstance(created, (int, float)) and not isinstance(created, bool) else 0
        )
        candidates.append(((version, revision, created, model_id), {**entry, "id": model_id}))
        seen.add(model_id)
    return [entry for _, entry in sorted(candidates, key=lambda item: item[0], reverse=True)]


class ModelCatalogCache:
    """One cache per configured generator; refresh at most hourly, retry errors in a minute.

    Loads run on a background thread, one at a time. Only a caller with nothing
    to use yet waits for one; an expired catalog is served while it is refreshed.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._expires = 0.0
        self._entries: list[dict[str, Any]] | None = None
        self._refresh: Future[list[dict[str, Any]]] | None = None
        self._needed = False
        self._failed = False
        self._lock = Lock()

    def get(self, loader: CatalogLoader, *, has_default: bool = False) -> list[dict[str, Any]]:
        """Return the catalog, or raise when none has been loaded.

        A caller with a default of its own waits only until the first failure.
        Later attempts run in the background while it keeps using that default.
        """
        with self._lock:
            refresh = self._refresh_if_due(loader)
            if refresh is not None:
                self._needed = True
            if self._entries is not None:
                # Eligibility/expiry is checked again by the resolver.
                return self._entries
            if refresh is None or (has_default and self._failed):
                raise ValueError("Model catalog is temporarily unavailable.")
        return refresh.result()

    def prewarm(self, loader: CatalogLoader) -> None:
        """Start a due load without waiting for it."""
        with self._lock:
            self._refresh_if_due(loader)

    def newer_than(
        self, entries: list[dict[str, Any]] | None, loader: CatalogLoader
    ) -> list[dict[str, Any]] | None:
        """Replace entries that proved unusable, waiting for a refresh if one is due.

        Returns None when there is nothing newer to try.
        """
        with self._lock:
            if self._entries is not entries:
                return self._entries
            refresh = self._refresh_if_due(loader)
            if refresh is None:
                return None
            self._needed = True
        try:
            return refresh.result()
        except Exception:
            return None

    def _refresh_if_due(self, loader: CatalogLoader) -> Future[list[dict[str, Any]]] | None:
        """Return the running refresh, starting one if needed. Call with the lock held."""
        if self._refresh is None and self._clock() >= self._expires:
            refresh: Future[list[dict[str, Any]]] = Future()
            Thread(
                target=self._load, args=(loader, refresh), name="model-catalog", daemon=True
            ).start()
            self._needed = False
            self._refresh = refresh
        return self._refresh

    def _load(self, loader: CatalogLoader, refresh: Future[list[dict[str, Any]]]) -> None:
        try:
            entries = loader()
            if not isinstance(entries, list):
                raise ValueError("Provider returned an empty or invalid model catalog.")
        except Exception as exc:
            with self._lock:
                self._refresh = None
                self._failed = True
                # A prewarm nobody waited for must not cost the question its own attempt.
                if self._needed or self._entries is not None:
                    self._expires = self._clock() + 60
            refresh.set_exception(exc)
            return
        with self._lock:
            self._refresh = None
            self._entries = entries
            self._expires = self._clock() + MODEL_CATALOG["refreshSeconds"]
        refresh.set_result(entries)
