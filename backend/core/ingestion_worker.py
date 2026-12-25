from __future__ import annotations

import contextlib
import gc
import logging
import multiprocessing as mp
import os
import time
from collections.abc import Callable
from typing import Any, Literal, TypedDict

from backend.core.json_utils import json_dumps
from backend.core.utils import compute_save_hash_from_briefing
from stellaris_save_extractor import SaveExtractor


class WorkerJob(TypedDict):
    tier: Literal["t2"]
    save_path: str
    requested_at: float


class WorkerResult(TypedDict, total=False):
    ok: bool
    error: str
    payload: dict[str, Any]
    worker_pid: int


def build_worker_payload(briefing: Any, briefing_json: str, save_meta: Any) -> dict[str, Any]:
    """What the main process needs from a briefing, besides timings."""
    briefing_meta = briefing.get("meta", {}) if isinstance(briefing, dict) else {}
    meta: dict[str, Any] = {}
    if isinstance(save_meta, dict):
        meta.update(save_meta)
    if isinstance(briefing_meta, dict):
        meta.update(briefing_meta)
    return {
        "briefing_json": briefing_json,
        "meta": meta,
        "identity": briefing.get("identity") if isinstance(briefing, dict) else None,
        "situation": briefing.get("situation") if isinstance(briefing, dict) else None,
        "save_hash": (
            compute_save_hash_from_briefing(briefing) if isinstance(briefing, dict) else None
        ),
        "game_date": meta.get("date"),
    }


def file_identity(stat: os.stat_result) -> tuple[int, int]:
    return (stat.st_mtime_ns, stat.st_size)


def _process_main(job: WorkerJob, out_q: mp.Queue[dict[str, Any]]) -> None:
    # Configure logging for subprocess (parent's config doesn't propagate)
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
    logger = logging.getLogger("stellaris.worker")

    def log_timing(label: str, elapsed: float) -> None:
        logger.debug("[TIMING] %s: %.1fms", label, elapsed * 1000)

    started = time.time()
    timings: dict[str, float] = {}

    try:
        tier = job["tier"]
        save_path = job["save_path"]

        # Use session mode to parse save once and reuse for all extractor calls
        t0 = time.time()
        from stellaris_companion.rust_bridge import session as rust_session

        timings["import_rust_bridge"] = time.time() - t0

        t0 = time.time()
        ctx = rust_session(save_path)
        parser = ctx.__enter__()
        timings["rust_session_start"] = time.time() - t0
        log_timing("Rust session started", timings["rust_session_start"])

        try:
            t0 = time.time()
            extractor = SaveExtractor(str(save_path))
            timings["extractor_init"] = time.time() - t0
            log_timing("SaveExtractor init", timings["extractor_init"])

            # Any answer means that the parser has the whole save in memory. Taken after
            # that, this tells whether the save changed while it was being loaded.
            parser.extract_sections(["version"])
            loaded_identity = file_identity(os.stat(save_path))

            if tier == "t2":
                t0 = time.time()
                briefing = extractor.get_complete_briefing()
                timings["briefing"] = time.time() - t0
                log_timing("get_complete_briefing", timings["briefing"])

            # Add history/event enrichment for DB + recap/event detection.
            try:
                t0 = time.time()
                from backend.core.history import build_history_enrichment
                from backend.core.signals import build_snapshot_signals

                # Build signals from Rust session (fast, resolved names)
                # Signals provides: leaders, wars, diplomacy - all with resolved names
                t_signals = time.time()
                signals = build_snapshot_signals(extractor=extractor, briefing=briefing)
                timings["signals_build"] = time.time() - t_signals
                log_timing("Signals build (Rust-backed)", timings["signals_build"])

                # Build history enrichment with precomputed signals
                # Signals-backed fields (leaders/wars/diplomacy) use resolved names
                # Remaining fields (galaxy/techs/policies/edicts/etc.) use gamestate if needed
                player_id = (
                    briefing.get("meta", {}).get("player_id")
                    if isinstance(briefing, dict)
                    else None
                )
                history = build_history_enrichment(
                    gamestate=None,  # Signals provide all critical data
                    player_id=player_id,
                    precomputed_signals=signals,
                )

                if history:
                    briefing = dict(briefing)
                    briefing["history"] = history
                timings["history_enrichment"] = time.time() - t0
                log_timing("History enrichment (total)", timings["history_enrichment"])
            except Exception as e:
                timings["history_enrichment"] = 0
                logger.warning("History enrichment error: %s", e, exc_info=True)
                # Say that the history was not read. A snapshot with no history at
                # all compares as "everything ended".
                if isinstance(briefing, dict):
                    from backend.core.snapshot_reader import HISTORY_SIGNALS

                    briefing = dict(briefing)
                    briefing["history"] = {"unread": sorted(HISTORY_SIGNALS)}

            t0 = time.time()
            briefing_json = json_dumps(briefing, default=str)
            timings["json_serialize"] = time.time() - t0
            log_timing("JSON serialize", timings["json_serialize"])

            extractor_meta = extractor.get_metadata() if isinstance(briefing, dict) else {}
            payload = {
                **build_worker_payload(briefing, briefing_json, extractor_meta),
                "loaded_identity": loaded_identity,
                "duration_ms": (time.time() - started) * 1000,
                "timings": timings,
            }

            timings["total"] = time.time() - started
            log_timing("TOTAL (t2)", timings["total"])

            # Log timing summary
            summary_lines = [
                f"  {k}: {v * 1000:.1f}ms" for k, v in sorted(timings.items(), key=lambda x: -x[1])
            ]
            logger.info("[TIMING SUMMARY]\n%s", "\n".join(summary_lines))
        finally:
            t0 = time.time()
            ctx.__exit__(None, None, None)
            log_timing("Rust session close", time.time() - t0)

        out_q.put({"ok": True, "payload": payload, "worker_pid": os.getpid()})
        return
    except Exception as e:
        logger.error("Worker error: %s", e, exc_info=True)
        out_q.put({"ok": False, "error": str(e), "worker_pid": os.getpid()})


def _worker_main(job: WorkerJob, out_q: mp.Queue[dict[str, Any]]) -> None:
    """Entry point of the worker process, which exits after one save."""
    # The save data stays in use until the process exits, so collecting only costs time.
    gc.disable()
    _process_main(job, out_q)
    out_q.close()
    out_q.join_thread()
    logging.shutdown()
    # The result is sent, so do not spend time freeing the save data.
    os._exit(0)


def run_worker_job(
    *,
    job: WorkerJob,
    cancel_event: Any,
    on_pid: Callable[[int], None] | None = None,
) -> WorkerResult:
    """Run a worker job in a separate process, allowing hard cancellation.

    Cancellation is process-based (terminate/kill), so stale work stops consuming CPU/RAM.
    """
    ctx = mp.get_context("spawn")
    q: mp.Queue[dict[str, Any]] = ctx.Queue(maxsize=1)
    proc = ctx.Process(target=_worker_main, args=(job, q), daemon=True)
    proc.start()

    worker_pid = proc.pid or None
    if worker_pid is not None and callable(on_pid):
        with contextlib.suppress(Exception):
            on_pid(int(worker_pid))

    got_result = False
    cancelled = False
    try:
        while True:
            if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
                cancelled = True
                with contextlib.suppress(Exception):
                    if proc.is_alive():
                        proc.terminate()
                proc.join(timeout=0.5)
                with contextlib.suppress(Exception):
                    if proc.is_alive():
                        proc.kill()
                proc.join(timeout=0.5)
                return {
                    "ok": False,
                    "error": "cancelled",
                    "worker_pid": worker_pid or 0,
                }

            try:
                msg = q.get(timeout=0.1)
                if isinstance(msg, dict):
                    got_result = True
                    msg.setdefault("worker_pid", worker_pid or 0)
                    return msg  # type: ignore[return-value]
            except Exception:
                pass

            if not proc.is_alive():
                proc.join(timeout=0.1)
                # Attempt to pull a final message if it exited quickly.
                try:
                    msg = q.get_nowait()
                    if isinstance(msg, dict):
                        got_result = True
                        msg.setdefault("worker_pid", worker_pid or 0)
                        return msg  # type: ignore[return-value]
                except Exception:
                    pass
                return {
                    "ok": False,
                    "error": "worker exited without result",
                    "worker_pid": worker_pid or 0,
                }
    finally:
        if got_result:
            # Worker already posted its result and closed the Rust session; let it exit cleanly.
            proc.join(timeout=2.0)
        if proc.is_alive():
            with contextlib.suppress(Exception):
                proc.terminate()
            proc.join(timeout=0.5)
            if proc.is_alive():
                with contextlib.suppress(Exception):
                    proc.kill()
                proc.join(timeout=0.5)
        with contextlib.suppress(Exception):
            q.close()
        with contextlib.suppress(Exception):
            if cancelled or proc.is_alive():
                q.cancel_join_thread()
            else:
                q.join_thread()
        with contextlib.suppress(Exception):
            if not proc.is_alive():
                proc.close()
