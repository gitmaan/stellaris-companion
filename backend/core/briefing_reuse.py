"""Reuse the stored briefing when the save to load is the one it was made from.

The app reads the newest save each time it or its backend starts, and usually nothing
has changed since it last did. The briefing is already on the campaign's session row, so
a small file beside the database only records which save, settings, game text and build
that row was made from. Any doubt means a normal extraction.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import zipfile
from pathlib import Path
from typing import Any

from backend.core.ingestion_worker import build_worker_payload
from stellaris_companion.game_install import find_game_install
from stellaris_companion.game_names import _localisation_fingerprint
from stellaris_companion.rust_bridge import PARSER_BINARY
from stellaris_companion.save_loader import open_save

logger = logging.getLogger(__name__)

# The packaged app ships these folders as files too, next to the compiled modules.
_CODE_ROOT = Path(__file__).resolve().parents[2]
_CODE_PACKAGES = ("backend", "stellaris_companion", "stellaris_save_extractor")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_fingerprint() -> list[str]:
    """The code, catalogs and parser that a worker started now would run."""
    files = sorted(
        path
        for package in _CODE_PACKAGES
        for path in (_CODE_ROOT / package).rglob("*")
        if path.suffix in {".py", ".json"}
    )
    if not files:
        raise FileNotFoundError(f"No extraction code under {_CODE_ROOT}")
    # Not the folder itself: an AppImage is mounted somewhere else on every start.
    parts = [f"{path.relative_to(_CODE_ROOT)}={_digest(path.read_bytes())}" for path in files]
    parts += [sys.version, _digest(PARSER_BINARY.read_bytes())]
    if getattr(sys, "frozen", False):
        # Holds the app version and build time.
        parts.append(Path(sys.executable).with_name("build-info.json").read_text("utf-8"))
    return parts


def briefing_source_key(save_path: Path) -> str | None:
    """Everything the briefing of ``save_path`` depends on, or None when it cannot be told."""
    try:
        stat = save_path.stat()
        with open_save(save_path) as save_file, zipfile.ZipFile(save_file) as archive:
            contents = [(info.filename, info.file_size, info.CRC) for info in archive.infolist()]
        install = find_game_install()
        source = [
            str(save_path),
            str(save_path.resolve()),
            stat.st_size,
            stat.st_mtime_ns,
            contents,
            os.environ.get("STELLARIS_PLAYER_NAME"),
            os.environ.get("STELLARIS_PLAYER_COUNTRY_ID"),
            repr(install),
            _localisation_fingerprint(install) if install else None,
            _build_fingerprint(),
        ]
        return _digest(json.dumps(source).encode("utf-8"))
    except Exception as exc:
        logger.debug("Stored briefing not usable: %s", exc)
        return None


def _record_path(db: Any) -> Path | None:
    path = getattr(db, "path", None)
    if not isinstance(path, Path) or path == Path(":memory:"):
        return None
    return Path(f"{path}.briefing-source.json")


def load_stored_briefing(
    db: Any, key: str | None, save_meta: dict[str, Any]
) -> dict[str, Any] | None:
    """The payload the worker gave for ``key``, or None to run the worker."""
    record_path = _record_path(db)
    if key is None or record_path is None:
        return None
    try:
        record = json.loads(record_path.read_text("utf-8"))
        if record["key"] != key:
            return None
        briefing_json = db.get_latest_session_briefing_json(session_id=record["session_id"])
        if not briefing_json or _digest(briefing_json.encode("utf-8")) != record["briefing"]:
            return None
        return build_worker_payload(json.loads(briefing_json), briefing_json, save_meta)
    except Exception as exc:
        logger.debug("Stored briefing not usable: %s", exc)
        return None


def remember_briefing(
    db: Any,
    key: str | None,
    save_path: Path,
    *,
    session_id: str,
    payload: dict[str, Any],
    save_meta: dict[str, Any],
) -> None:
    """Note that the session's latest briefing is the complete result for ``key``."""
    record_path = _record_path(db)
    if key is None or record_path is None:
        return
    try:
        briefing_json = payload["briefing_json"]
        briefing = json.loads(briefing_json)
        history = briefing.get("history")
        if not isinstance(history, dict) or history.get("unread"):
            return
        # A later load has only the stored text, so that must give the same payload.
        rebuilt = build_worker_payload(briefing, briefing_json, save_meta)
        if any(payload.get(name) != value for name, value in rebuilt.items()):
            return
        # The save, the game text or the app can be replaced while the worker reads.
        if briefing_source_key(save_path) != key:
            return
        record = {
            "key": key,
            "session_id": session_id,
            "briefing": _digest(briefing_json.encode("utf-8")),
        }
        record_path.write_text(json.dumps(record), "utf-8")
    except Exception as exc:
        logger.debug("Stored briefing not recorded: %s", exc)
