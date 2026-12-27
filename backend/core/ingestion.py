from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

from backend.core.briefing_reuse import (
    briefing_source_key,
    load_stored_briefing,
    remember_briefing,
)
from backend.core.chronicle_store import game_date_key
from backend.core.database import DEFAULT_KEEP_FULL_BRIEFINGS_RECENT
from backend.core.history import compute_save_id, record_snapshot_from_briefing
from backend.core.ingestion_worker import WorkerJob, file_identity, run_worker_job
from stellaris_companion.campaign_evidence import resolve_empire_identity
from stellaris_companion.save_loader import open_save
from stellaris_save_extractor import SaveExtractor

logger = logging.getLogger(__name__)

# A file that appears with a time this far in the past was not written by the game now.
_STALE_COPY_AGE_SECONDS = 300.0
_MAX_META_BYTES = 4 * 1024 * 1024
# A save nobody has written to for this long is not being written now.
_SETTLED_SAVE_AGE_SECONDS = 10.0

# A newer save waits for the running read, but not longer than this in case it hangs. The
# limit follows the last completed read, and doubles after each read that did not make it,
# so a PC on which reads take longer still gets one finished.
_FIRST_READ_LIMIT_SECONDS = 60.0
_MIN_READ_LIMIT_SECONDS = 30.0
_READ_LIMIT_FACTOR = 5.0

IngestionStage = Literal[
    "idle",
    "waiting_for_stable_save",
    "parsing_t0",
    "precomputing_t2",
    "persisting",
    "ready",
    "error",
]

_IN_PROGRESS_STAGES = frozenset(
    {"waiting_for_stable_save", "parsing_t0", "precomputing_t2", "persisting"}
)


def _is_same_campaign_forward_update(
    *,
    active_meta: dict[str, Any],
    active_path: str | None,
    new_meta: dict[str, Any],
    new_path: Path,
) -> bool:
    """Return True only when ``new_meta`` is clearly an in-place forward/same-date update.

    Any empire switch, different save folder, or timeline rewind returns False so
    stale advice from a different campaign or future timeline is blocked promptly.
    """
    if not active_meta or not active_path:
        return False

    try:
        if Path(active_path).parent.resolve(strict=False) != new_path.parent.resolve(strict=False):
            return False
    except OSError:
        return False

    active_campaign = active_meta.get("campaign_id")
    new_campaign = new_meta.get("campaign_id")
    if active_campaign and new_campaign:
        if str(active_campaign) != str(new_campaign):
            return False
    else:
        try:
            same_file = Path(active_path).resolve(strict=False) == new_path.resolve(strict=False)
        except OSError:
            same_file = False
        if not same_file:
            folder_name = new_path.parent.name.strip().lower()
            is_per_campaign_folder = bool(folder_name) and folder_name not in {
                "save games",
                "saves",
            }
            active_name_lower = Path(active_path).name.lower()
            new_name_lower = new_path.name.lower()
            both_rolling_autosaves = (
                active_name_lower.startswith("autosave")
                and active_name_lower.endswith(".sav")
                and new_name_lower.startswith("autosave")
                and new_name_lower.endswith(".sav")
            )
            if not (is_per_campaign_folder and both_rolling_autosaves):
                return False

    active_player = active_meta.get("player_id")
    new_player = new_meta.get("player_id")
    if active_player is not None and new_player is not None and active_player != new_player:
        return False

    active_name = str(active_meta.get("empire_name") or active_meta.get("name") or "").strip()
    new_name = str(new_meta.get("empire_name") or new_meta.get("name") or "").strip()
    if not active_name or not new_name or active_name != new_name:
        return False

    active_date = game_date_key(active_meta.get("date"))
    new_date = game_date_key(new_meta.get("date"))
    return not (active_date is not None and new_date is not None and new_date < active_date)


def _is_deleted(path: Path) -> bool:
    try:
        path.stat()
    except OSError as error:
        return isinstance(error, FileNotFoundError)
    return False


def _autosave_date(path: Path) -> tuple[int, int, int] | None:
    """The game date in an autosave's name, such as ``autosave_2350.02.01.sav``."""
    name = path.name.lower()
    if not (name.startswith("autosave_") and name.endswith(".sav")):
        return None
    return game_date_key(name.removeprefix("autosave_").removesuffix(".sav"))


def _is_later_autosave(path: Path, *, than: Path) -> bool:
    """True if both are autosaves in one campaign folder and ``path`` has the later date.

    Goes by the paths alone: the game may still be writing or replacing the new file, and
    on Windows an open file can get in its way. The header is checked once it is read.
    """
    if path.parent.name.strip().lower() in {"", "save games", "saves"}:
        return False
    old_date, new_date = _autosave_date(than), _autosave_date(path)
    if old_date is None or new_date is None or new_date <= old_date:
        return False
    try:
        return path.parent.resolve(strict=False) == than.parent.resolve(strict=False)
    except OSError:
        return False


def _is_ironman_rewrite(path: Path, *, of: Path) -> bool:
    """True if the game wrote its one Ironman save again.

    The worker holds the whole save in memory, and a save that changed while it was being
    loaded is read again, so the running read can finish first.
    """
    return path == of and path.name.lower() == "ironman.sav"


def _is_stale_copy(path: Path, *, newest: Path) -> bool:
    """True for a file that appeared now but was written before ``newest``.

    Cloud sync and backups restore old saves with their old times. The game's own saves
    always carry the current time, also after an earlier save was loaded.
    """
    try:
        written = path.stat().st_mtime
        return time.time() - written > _STALE_COPY_AGE_SECONDS and (
            written < newest.stat().st_mtime
        )
    except OSError:
        return False


@dataclass
class IngestionStatus:
    stage: IngestionStage = "idle"
    stage_detail: str | None = None
    updated_at: float = field(default_factory=time.time)

    save_loaded: bool = False
    save_id: str | None = None
    current_save_path: str | None = None
    current_save_mtime: float | None = None

    pending_save_path: str | None = None
    pending_requested_at: float | None = None
    pending_meta: dict[str, Any] = field(default_factory=dict)

    last_error: str | None = None

    t0_meta: dict[str, Any] = field(default_factory=dict)
    t2_ready: bool = False
    t2_meta: dict[str, Any] = field(default_factory=dict)
    t2_game_date: str | None = None
    t2_updated_at: float | None = None
    t2_last_duration_ms: float | None = None
    t2_last_save_hash: str | None = None

    cancel_count: int = 0
    worker_pid: int | None = None
    worker_tier: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _SaveRead(NamedTuple):
    request_id: int
    path: Path
    started: float
    limit: float


class IngestionManager:
    """Coordinates save ingestion with latest-only scheduling and process cancellation.

    A newer autosave of the campaign being read waits for that read, so saves that come
    faster than one read cannot cancel each other forever. Any other save cancels it.

    Tier 0: cheap metadata from save zip (meta only).
    Tier 2: full complete briefing + history/event enrichment (runs in a worker process).
    """

    def __init__(
        self,
        *,
        companion: Any,
        db: Any,
        stable_window_seconds: float = 2.4,
        stable_max_wait_seconds: float = 12.0,
    ) -> None:
        self._companion = companion
        self._db = db

        # The watcher reports a save soon after its last write, so a save that does not
        # look complete gets its quiet time here.
        self._stable_window_seconds = max(0.2, float(stable_window_seconds))
        self._stable_max_wait_seconds = max(2.0, float(stable_max_wait_seconds))

        self._lock = threading.RLock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ingestion-manager")
        self._started = False

        self._request_id = 0
        self._force_t2 = False
        self._last_save_event_at: float | None = None
        self._last_requested_save_path: Path | None = None
        # The request whose save was read without the stability wait, and the one
        # that has to wait because such a read went wrong.
        self._early_request_id: int | None = None
        self._settle_request_id: int | None = None
        # Whether the read in progress was asked for by Retry; a second try is one too.
        self._reading_forced = False

        self._current_read: _SaveRead | None = None
        self._waiting_save_path: Path | None = None
        self._read_limit_seconds = _FIRST_READ_LIMIT_SECONDS

        self._active_worker: threading.Thread | None = None
        self._active_worker_job: WorkerJob | None = None
        self._active_worker_cancel: threading.Event | None = None

        self._status = IngestionStatus()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._stop_event.clear()
            self._started = True
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the ingestion coordinator and cancel any running worker process."""
        self._stop_event.set()
        with self._lock:
            self._request_id += 1
            self._cancel_active_worker_locked()
            self._wakeup.set()
            started = self._started
        if started and self._thread.is_alive():
            self._thread.join(timeout=max(0.1, float(timeout)))

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            payload = self._status.to_dict()
        db = self._db
        if db is not None:
            try:
                payload["db"] = db.get_db_stats()
                payload["db"]["keep_full_briefings_recent"] = DEFAULT_KEEP_FULL_BRIEFINGS_RECENT
                payload["db"]["keep_full_briefings_first"] = True
            except Exception:
                payload["db"] = {
                    "keep_full_briefings_recent": DEFAULT_KEEP_FULL_BRIEFINGS_RECENT,
                    "keep_full_briefings_first": True,
                }
        return payload

    def get_health_payload(self) -> dict[str, Any]:
        with self._lock:
            save_id = self._status.save_id
            meta = (
                dict(self._status.t2_meta or {})
                if self._status.t2_ready
                else dict(self._status.t0_meta or {})
            )
            empire_name = meta.get("empire_name") or meta.get("name")
            game_date = meta.get("date") or self._status.t2_game_date
            payload = {
                "save_loaded": bool(self._status.save_loaded),
                "save_id": save_id,
                "snapshot_count": 0,
                "empire_name": empire_name,
                "game_date": game_date,
                "precompute_ready": bool(self._status.t2_ready),
                "ingestion": {
                    "stage": self._status.stage,
                    "stage_detail": self._status.stage_detail,
                    "updated_at": self._status.updated_at,
                    "last_error": self._status.last_error,
                    "current_save_path": self._status.current_save_path,
                    "pending_save_path": self._status.pending_save_path,
                    "worker_pid": self._status.worker_pid,
                    "worker_tier": self._status.worker_tier,
                    "t2_game_date": self._status.t2_game_date,
                    "t2_updated_at": self._status.t2_updated_at,
                    "t2_last_duration_ms": self._status.t2_last_duration_ms,
                    "cancel_count": self._status.cancel_count,
                },
            }
        db = self._db
        if db is not None:
            with contextlib.suppress(Exception):
                payload["ingestion"]["db"] = db.get_db_stats()
            if save_id:
                with contextlib.suppress(Exception):
                    snapshot_range = db.get_snapshot_range_for_save(save_id)
                    payload["snapshot_count"] = int(snapshot_range.get("snapshot_count") or 0)

        # Add empire_type for themed UI messages
        try:
            identity = getattr(self._companion, "identity", None)
            if isinstance(identity, dict):
                if identity.get("is_machine"):
                    payload["empire_type"] = "machine"
                elif identity.get("is_hive_mind"):
                    payload["empire_type"] = "hive_mind"
                else:
                    payload["empire_type"] = "standard"

                # The info panel shows these as the player's game names them. One the
                # game and the catalog do not know stays an ID.
                named = resolve_empire_identity(identity)
                payload["empire_ethics"] = [entry["name"] for entry in named["ethics"]]
                payload["empire_civics"] = [entry["name"] for entry in named["civics"]]
                if named["authority"]:
                    payload["empire_authority"] = named["authority"]["name"]
                if named["origin"]:
                    payload["empire_origin"] = named["origin"]["name"]
        except Exception:
            pass

        return payload

    def _invalidate_active_briefing_locked(self) -> None:
        self._status.save_id = None
        self._status.t2_ready = False
        self._status.t2_meta = {}
        self._status.t2_game_date = None
        self._status.t2_updated_at = None

    def _is_superseded(self, request_id: int) -> bool:
        with self._lock:
            return request_id != self._request_id or self._stop_event.is_set()

    def is_stale_copy(self, save_path: Path) -> bool:
        """Whether a file that just appeared is older than the save already in use."""
        with self._lock:
            newest = self._last_requested_save_path or self._status.current_save_path
        return newest is not None and _is_stale_copy(Path(save_path), newest=Path(newest))

    def notify_save(self, save_path: Path) -> None:
        path = Path(save_path)
        briefing_lock = getattr(self._companion, "_briefing_lock", contextlib.nullcontext())
        with briefing_lock, self._lock:
            read = self._current_read
            if (
                read is not None
                and read.request_id == self._request_id
                and (
                    _is_later_autosave(path, than=read.path)
                    or _is_ironman_rewrite(path, of=read.path)
                )
            ):
                waiting = self._waiting_save_path
                if waiting is not None and _is_stale_copy(path, newest=waiting):
                    return
                if time.monotonic() - read.started < read.limit:
                    self._waiting_save_path = path
                    self._last_requested_save_path = path
                    return
                self._read_limit_seconds = read.limit * 2
            should_mark_stale = self._request_save_locked(path)

        if should_mark_stale:
            with contextlib.suppress(Exception):
                self._companion.mark_precompute_stale()

    def _request_save_locked(self, path: Path) -> bool:
        """Make ``path`` the save to read now. Returns True if the shown briefing is stale."""
        self._request_id += 1
        self._waiting_save_path = None
        self._last_save_event_at = time.time()
        self._last_requested_save_path = path
        self._status.pending_save_path = str(path)
        self._status.pending_requested_at = self._last_save_event_at
        self._status.pending_meta = {}
        self._status.stage = "waiting_for_stable_save"
        self._status.stage_detail = "save event received"
        self._status.updated_at = time.time()
        self._status.last_error = None
        self._force_t2 = False
        self._cancel_active_worker_locked()
        self._wakeup.set()

        # Keep a valid prior briefing servable only while refreshing a save in the
        # same campaign folder; cold starts or folder switches mark stale immediately.
        if self._status.t2_ready and self._status.current_save_path:
            with contextlib.suppress(OSError):
                if Path(self._status.current_save_path).parent.resolve(
                    strict=False
                ) == path.parent.resolve(strict=False):
                    return False
        self._invalidate_active_briefing_locked()
        return True

    def _finish_read(self) -> None:
        """End the current read, however it went, and request the save that waited for it."""
        should_mark_stale = False
        briefing_lock = getattr(self._companion, "_briefing_lock", contextlib.nullcontext())
        with briefing_lock, self._lock:
            read, self._current_read = self._current_read, None
            waiting, self._waiting_save_path = self._waiting_save_path, None
            if waiting is not None and not self._stop_event.is_set():
                if _is_deleted(waiting):
                    # Nothing newer to read, so keep the result of the read that ended.
                    self._last_requested_save_path = read.path if read else None
                else:
                    should_mark_stale = self._request_save_locked(waiting)
        if should_mark_stale:
            with contextlib.suppress(Exception):
                self._companion.mark_precompute_stale()

    def _cancel_overdue_read(self, read: _SaveRead, cancel_event: threading.Event) -> None:
        with self._lock:
            if read.request_id == self._request_id and self._waiting_save_path is not None:
                self._read_limit_seconds = read.limit * 2
                cancel_event.set()

    def request_t2_on_demand(self, *, force_if_stalled_seconds: float | None = 30.0) -> bool:
        """Re-queue Tier-2 ingestion when idle/errored, or force-cancel a stalled active job."""
        with self._lock:
            companion_save_path = getattr(self._companion, "save_path", None)
            target = (
                self._last_requested_save_path
                or (
                    Path(self._status.current_save_path) if self._status.current_save_path else None
                )
                or (Path(companion_save_path) if companion_save_path else None)
            )
            if self._status.pending_save_path or self._status.stage in _IN_PROGRESS_STAGES:
                in_flight_age = time.time() - self._status.updated_at
                if (
                    force_if_stalled_seconds is None
                    or in_flight_age < force_if_stalled_seconds
                    or target is None
                ):
                    self._wakeup.set()
                    return False
                self._cancel_active_worker_locked()
            if target is None:
                return False
            self._request_id += 1
            self._waiting_save_path = None
            self._force_t2 = True
            self._last_save_event_at = time.time()
            self._status.pending_save_path = str(target)
            self._status.pending_requested_at = self._last_save_event_at
            self._status.pending_meta = {}
            self._status.last_error = None
            self._set_stage_locked("waiting_for_stable_save", "retry requested")
            self._wakeup.set()
            return True

    # --- internals ---

    def _set_stage_locked(self, stage: IngestionStage, detail: str | None = None) -> None:
        self._status.stage = stage
        self._status.stage_detail = detail
        self._status.updated_at = time.time()

    def _cancel_active_worker_locked(self) -> None:
        if self._active_worker_cancel is not None:
            self._active_worker_cancel.set()
        self._active_worker_cancel = None
        self._active_worker = None
        self._active_worker_job = None

    def _read_meta_only(self, save_path: Path) -> dict[str, Any]:
        """The save's header, read the way the full extraction reads it."""
        return SaveExtractor(str(save_path)).get_metadata()

    @staticmethod
    def _is_complete_save(save_path: Path) -> bool:
        """Whether the zip's index, which is written last, is there and fits the file.

        Raises OSError when the file cannot be read now, such as while it is locked.
        """
        try:
            with open_save(save_path) as save_file, zipfile.ZipFile(save_file) as archive:
                entries = sorted(archive.infolist(), key=lambda entry: entry.header_offset)
                ends = [entry.header_offset for entry in entries[1:]] + [archive.start_dir]
                for entry, end in zip(entries, ends, strict=True):
                    if entry.header_offset + entry.compress_size >= end:
                        return False
                with archive.open("meta") as meta:
                    # Reading to the end checks it. A real header is a few kilobytes.
                    if len(meta.read(_MAX_META_BYTES + 1)) > _MAX_META_BYTES:
                        return False
                # Opening checks that the entry starts where the index says.
                archive.open("gamestate").close()
                return True
        except OSError:
            raise
        except Exception:
            return False

    def _retry_settled_locked(self, request_id: int) -> None:
        """Read the save again, this time after the full stability wait."""
        self._early_request_id = None
        self._settle_request_id = request_id
        self._force_t2 = self._reading_forced
        self._set_stage_locked("waiting_for_stable_save", "waiting for file stability")
        self._wakeup.set()

    def _wait_for_stable_save(self, save_path: Path, request_id: int) -> bool | str:
        """Wait until save file is complete, or stable and readable as a zip/meta."""
        stable_for = 0.0
        last_identity: tuple[int, int] | None = None
        checked_identity: tuple[int, int] | None = None
        may_read_early = request_id != self._settle_request_id
        deadline = time.monotonic() + self._stable_max_wait_seconds
        missing_count = 0
        skipped_quiet_time = False

        while time.monotonic() < deadline:
            if self._stop_event.is_set():
                return "stopped"
            with self._lock:
                if request_id != self._request_id:
                    return "superseded"

            try:
                stat = save_path.stat()
                missing_count = 0
            except FileNotFoundError:
                missing_count += 1
                stable_for = 0.0
                last_identity = None
                time.sleep(0.2)
                continue
            except (PermissionError, OSError):
                stable_for = 0.0
                last_identity = None
                time.sleep(0.2)
                continue

            current_identity = file_identity(stat)
            settled = time.time() - stat.st_mtime >= _SETTLED_SAVE_AGE_SECONDS
            # Look once per change.
            if may_read_early and not settled and current_identity != checked_identity:
                with contextlib.suppress(OSError):
                    complete = self._is_complete_save(save_path)
                    checked_identity = current_identity
                    if complete and file_identity(save_path.stat()) == current_identity:
                        self._early_request_id = request_id
                        return True
            if last_identity is None:
                last_identity = current_identity
                # At startup the newest save is usually old. Only its meta has to be
                # readable, which fails for an incomplete copy with an old time.
                if settled and not skipped_quiet_time:
                    skipped_quiet_time = True
                    stable_for = self._stable_window_seconds
                    deadline -= self._stable_window_seconds
                else:
                    stable_for = 0.0
                    time.sleep(0.2)
                    continue

            if current_identity == last_identity:
                stable_for += 0.2
            else:
                stable_for = 0.0
                last_identity = current_identity

            if stable_for >= self._stable_window_seconds:
                try:
                    self._read_meta_only(save_path)
                    after_stat = save_path.stat()
                    if (after_stat.st_mtime_ns, after_stat.st_size) != current_identity:
                        stable_for = 0.0
                        last_identity = (after_stat.st_mtime_ns, after_stat.st_size)
                        time.sleep(0.2)
                        continue
                    return True
                except (zipfile.BadZipFile, KeyError):
                    stable_for = 0.0
                    time.sleep(0.25)
                    continue
                except Exception:
                    stable_for = 0.0
                    time.sleep(0.25)
                    continue

            time.sleep(0.2)

        return "missing" if missing_count > 0 else "timeout"

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._finish_read()
            self._wakeup.wait(timeout=0.5)
            self._wakeup.clear()
            if self._stop_event.is_set():
                break

            with self._lock:
                request_id = self._request_id
                pending = self._status.pending_save_path
                force_t2 = self._force_t2
                self._reading_forced = force_t2
                if not pending and force_t2:
                    fallback = self._last_requested_save_path or (
                        Path(self._status.current_save_path)
                        if self._status.current_save_path
                        else None
                    )
                    if fallback is not None:
                        pending = str(fallback)
                        self._status.pending_save_path = pending
                        self._status.pending_requested_at = time.time()

            if not pending:
                with self._lock:
                    if self._status.stage not in ("ready", "error", "idle"):
                        self._set_stage_locked("idle")
                continue

            save_path = Path(pending)

            with self._lock:
                if request_id != self._request_id:
                    continue
                self._set_stage_locked("waiting_for_stable_save", "waiting for file stability")

            stable_start = time.time()
            stable_result = self._wait_for_stable_save(save_path, request_id=request_id)
            if stable_result is not True:
                if stable_result in ("timeout", "missing"):
                    with self._lock:
                        if request_id == self._request_id:
                            self._status.pending_save_path = None
                            self._status.pending_requested_at = None
                            self._status.pending_meta = {}
                            self._force_t2 = False
                            if stable_result == "missing":
                                self._status.last_error = (
                                    f"Save file could not be found: {save_path.name}"
                                )
                                self._set_stage_locked("error", "save file missing")
                            else:
                                self._status.last_error = f"Timed out waiting for save file to finish writing: {save_path.name}"
                                self._set_stage_locked("error", "save stability timeout")
                continue
            logger.info(
                "[TIMING] Save stability wait: %.1fms",
                (time.time() - stable_start) * 1000,
            )

            with self._lock:
                if request_id != self._request_id:
                    continue
                self._set_stage_locked("parsing_t0", "reading meta")

            try:
                read_stat = save_path.stat()
                meta = self._read_meta_only(save_path)
                mtime = read_stat.st_mtime
            except Exception as e:
                with self._lock:
                    if request_id == self._request_id == self._early_request_id:
                        self._retry_settled_locked(request_id)
                    elif request_id == self._request_id:
                        self._status.pending_save_path = None
                        self._status.pending_requested_at = None
                        self._status.pending_meta = {}
                        self._force_t2 = False
                        self._status.last_error = f"Tier 0 failed: {e}"
                        self._set_stage_locked("error", "tier 0 failed")
                continue

            should_mark_stale = False
            briefing_lock = getattr(self._companion, "_briefing_lock", contextlib.nullcontext())
            with briefing_lock, self._lock:
                if request_id != self._request_id:
                    continue
                self._status.pending_meta = dict(meta)
                if self._status.t2_ready and self._status.t2_meta:
                    same_forward = _is_same_campaign_forward_update(
                        active_meta=self._status.t2_meta,
                        active_path=self._status.current_save_path,
                        new_meta=meta,
                        new_path=save_path,
                    )
                    if not same_forward:
                        # Campaign switch or timeline rewind: invalidate stale briefing immediately
                        # and keep save_id coherent (cleared until T2 commits the new campaign).
                        self._invalidate_active_briefing_locked()
                        self._status.save_id = None
                        self._status.save_loaded = True
                        self._status.current_save_path = str(save_path)
                        self._status.current_save_mtime = mtime
                        self._status.t0_meta = dict(meta)
                        should_mark_stale = True
                else:
                    self._status.save_id = None
                    self._status.save_loaded = True
                    self._status.current_save_path = str(save_path)
                    self._status.current_save_mtime = mtime
                    self._status.t0_meta = dict(meta)

                self._force_t2 = False
                read = _SaveRead(request_id, save_path, time.monotonic(), self._read_limit_seconds)
                self._current_read = read
                self._set_stage_locked("precomputing_t2", "building complete briefing")

            if should_mark_stale:
                with contextlib.suppress(Exception):
                    self._companion.mark_precompute_stale()

            # Tier 2: Start immediately after T0 - notify_save() handles rapid saves
            t2_start = time.time()
            source_key = briefing_source_key(save_path)
            # A retry always reads the save again.
            t2 = None if force_t2 else load_stored_briefing(self._db, source_key, meta)
            reused = t2 is not None
            if t2 is not None:
                t2["duration_ms"] = (time.time() - t2_start) * 1000
                logger.info("[TIMING] Stored briefing reused: %.1fms", t2["duration_ms"])
            else:
                t2 = self._run_worker_tier("t2", save_path=save_path, read=read)
                if t2 is None:
                    continue
                logger.info("[TIMING] T2 worker complete: %.1fms", (time.time() - t2_start) * 1000)
            # A change after the save was loaded does not affect this result, and the game's
            # next write is read by itself.
            loaded_identity = t2.get("loaded_identity")
            if loaded_identity is not None and loaded_identity != file_identity(read_stat):
                with self._lock:
                    if request_id == self._request_id:
                        self._retry_settled_locked(request_id)
                continue

            briefing_json = t2.get("briefing_json")
            t2_meta = t2.get("meta")
            identity = t2.get("identity")
            situation = t2.get("situation")
            save_hash = t2.get("save_hash")
            game_date = t2.get("game_date")
            duration_ms = t2.get("duration_ms")
            merged_meta = dict(meta) if isinstance(meta, dict) else {}
            if isinstance(t2_meta, dict):
                merged_meta.update(t2_meta)

            if not isinstance(briefing_json, str) or not briefing_json:
                with self._lock:
                    if request_id == self._request_id:
                        self._status.pending_save_path = None
                        self._status.pending_requested_at = None
                        self._status.pending_meta = {}
                        self._force_t2 = False
                        self._status.last_error = "Tier 2 returned empty briefing"
                        self._set_stage_locked("error", "tier 2 failed")
                continue

            if self._is_superseded(request_id):
                continue
            with self._lock:
                if request_id != self._request_id or self._stop_event.is_set():
                    continue
                self._set_stage_locked("persisting", "saving snapshot and activating cache")

            # Persist + activate cache (main process only).
            persist_start = time.time()
            persist_error = None
            custom_instructions = None
            save_id = compute_save_id(
                campaign_id=merged_meta.get("campaign_id"),
                player_id=merged_meta.get("player_id"),
                empire_name=merged_meta.get("empire_name") or merged_meta.get("name"),
                save_path=save_path,
            )
            superseded_during_persist = False
            session_id = None
            try:
                parsed = json.loads(briefing_json)
                if isinstance(parsed, dict):
                    inserted, snapshot_id, session_id = record_snapshot_from_briefing(
                        db=self._db,
                        save_path=save_path,
                        save_hash=save_hash if isinstance(save_hash, str) else None,
                        briefing=parsed,
                        briefing_json=briefing_json,
                        is_superseded=lambda rid=request_id: self._is_superseded(rid),
                        commit_lock=self._lock,
                    )
                    if self._is_superseded(request_id):
                        superseded_during_persist = True
                    elif session_id is not None:
                        custom_instructions = self._db.get_session_advisor_custom(
                            session_id=session_id,
                        )
            except Exception as e:
                if self._is_superseded(request_id):
                    superseded_during_persist = True
                else:
                    persist_error = f"Campaign history could not be saved: {e}"
                    logger.warning("snapshot_persist_failed error=%s", e)
            if superseded_during_persist or self._is_superseded(request_id):
                continue
            logger.info("[TIMING] DB persist: %.1fms", (time.time() - persist_start) * 1000)

            activate_start = time.time()
            # Acquire companion._briefing_lock before self._lock (matching server.py lock order)
            # so a newer notify_save() cannot race activation and install stale results.
            with briefing_lock, self._lock:
                if request_id != self._request_id or self._stop_event.is_set():
                    continue
                try:
                    self._companion.apply_precomputed_briefing(
                        save_path=save_path,
                        briefing_json=briefing_json,
                        game_date=str(game_date) if game_date is not None else None,
                        identity=identity if isinstance(identity, dict) else None,
                        situation=situation if isinstance(situation, dict) else None,
                        metadata=merged_meta or None,
                        save_hash=save_hash if isinstance(save_hash, str) else None,
                        custom_instructions=custom_instructions,
                    )
                except Exception as e:
                    self._status.pending_save_path = None
                    self._status.pending_requested_at = None
                    self._status.pending_meta = {}
                    self._status.last_error = f"Failed to activate cache: {e}"
                    self._set_stage_locked("error", "activation failed")
                    continue

                self._status.save_loaded = True
                self._status.save_id = save_id
                self._status.current_save_path = str(save_path)
                self._status.current_save_mtime = mtime
                self._status.t0_meta = dict(meta)
                self._status.pending_save_path = None
                self._status.pending_requested_at = None
                self._status.pending_meta = {}
                self._status.t2_ready = True
                self._status.t2_meta = merged_meta
                self._status.t2_game_date = str(game_date) if game_date is not None else None
                self._status.t2_updated_at = time.time()
                self._status.t2_last_duration_ms = (
                    float(duration_ms) if duration_ms is not None else None
                )
                self._status.t2_last_save_hash = save_hash if isinstance(save_hash, str) else None
                self._status.last_error = persist_error
                self._set_stage_locked("ready", "complete briefing ready")

            logger.info(
                "[TIMING] Cache activation: %.1fms",
                (time.time() - activate_start) * 1000,
            )
            logger.info("[TIMING] T2 complete - status now 'ready'")

            if not reused and persist_error is None and session_id is not None:
                remember_briefing(
                    self._db,
                    source_key,
                    save_path,
                    session_id=session_id,
                    payload=t2,
                    save_meta=meta,
                )

    def _run_worker_tier(
        self, tier: Literal["t2"], *, save_path: Path, read: _SaveRead
    ) -> dict[str, Any] | None:
        request_id = read.request_id
        cancel_event = threading.Event()
        job: WorkerJob = {
            "tier": tier,
            "save_path": str(save_path),
            "requested_at": time.time(),
        }
        with self._lock:
            if request_id != self._request_id or self._stop_event.is_set():
                return None
            self._active_worker_job = job
            self._active_worker_cancel = cancel_event
            self._status.worker_tier = tier
            self._status.worker_pid = None

        def _record_pid(pid: int) -> None:
            with self._lock:
                if request_id == self._request_id and self._active_worker_cancel is cancel_event:
                    self._status.worker_pid = pid

        overdue = threading.Timer(read.limit, self._cancel_overdue_read, args=(read, cancel_event))
        overdue.daemon = True
        overdue.start()

        result: dict[str, Any]
        try:
            result = run_worker_job(job=job, cancel_event=cancel_event, on_pid=_record_pid)
        except Exception as e:
            result = {"ok": False, "error": str(e)}
        finally:
            overdue.cancel()
            with self._lock:
                if self._active_worker_cancel is cancel_event:
                    self._cancel_active_worker_locked()
                self._status.worker_pid = None
                self._status.worker_tier = None

        with self._lock:
            if request_id != self._request_id or self._stop_event.is_set():
                return None

            if result.get("error") == "cancelled":
                self._status.cancel_count += 1
                return None

            if not result.get("ok"):
                if request_id == self._early_request_id:
                    self._retry_settled_locked(request_id)
                    return None
                err = result.get("error") or "unknown error"
                self._status.pending_save_path = None
                self._status.pending_requested_at = None
                self._status.pending_meta = {}
                self._force_t2 = False
                self._status.last_error = f"{tier} failed: {err}"
                self._set_stage_locked("error", f"{tier} failed")
                return None

            self._read_limit_seconds = max(
                _MIN_READ_LIMIT_SECONDS, _READ_LIMIT_FACTOR * (time.monotonic() - read.started)
            )

        payload = result.get("payload") if isinstance(result.get("payload"), dict) else None
        return payload or {}
