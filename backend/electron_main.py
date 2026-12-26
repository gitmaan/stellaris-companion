#!/usr/bin/env python3
"""
Stellaris Companion Electron Backend - Entry Point
===================================================

Starts the FastAPI server for the Electron app with save watcher.

Usage:
    python backend/electron_main.py
    python backend/electron_main.py --help
    python backend/electron_main.py --port 8742 --host 127.0.0.1

Environment Variables:
    GOOGLE_API_KEY: Google API key when Gemini is selected
    STELLARIS_ADVISOR_PROVIDER: gemini, chatgpt, ollama, lm_studio, openrouter, deepseek, or custom
    STELLARIS_ADVISOR_MODEL: Model used for non-Gemini Advisor and Chronicle calls
    STELLARIS_ADVISOR_BASE_URL: OpenAI-compatible API base URL (pinned for fixed-endpoint presets like deepseek)
    STELLARIS_ADVISOR_API_KEY: API key for DeepSeek, OpenRouter, or a custom provider
    STELLARIS_API_TOKEN: Bearer token for API authentication (required)
    STELLARIS_DB_PATH: Path to SQLite history DB (optional)
    STELLARIS_SAVE_PATH: Path to a specific save file to load (optional explicit override)
    STELLARIS_LAST_SAVE_PATH: Resume hint from last session; yields to newer saves (optional)
    STELLARIS_SAVE_DIR: Path to a Stellaris "save games" directory to search/watch (optional)

The server listens on 127.0.0.1:8742 by default (localhost only for security).
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import socket
import sqlite3
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Add project root to path for imports when running as a script.
# When invoked as a module (`python -m backend.electron_main`), this is unnecessary.
PROJECT_ROOT = Path(__file__).parent.parent
if __package__ is None and str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Load environment variables from .env file
try:
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    pass  # dotenv not installed, rely on environment variables


def configure_logging() -> None:
    """Configure console + rotating file logging (when STELLARIS_LOG_DIR is set)."""
    level_name = os.environ.get("STELLARIS_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    handlers = [logging.StreamHandler()]

    log_dir_raw = os.environ.get("STELLARIS_LOG_DIR")
    if log_dir_raw:
        log_dir = Path(log_dir_raw)
        requested_log_name = os.environ.get(
            "STELLARIS_LOG_FILE_NAME", "stellaris-companion-backend.log"
        )
        log_name = Path(requested_log_name).name or "stellaris-companion-backend.log"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            handlers.append(
                RotatingFileHandler(
                    log_dir / log_name,
                    maxBytes=5_000_000,
                    backupCount=3,
                    encoding="utf-8",
                )
            )
        except OSError as error:
            # The app works without its log file, so a read-only folder must not stop it.
            print(f"Log file unavailable: {error}", file=sys.stderr)

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


configure_logging()
logger = logging.getLogger(__name__)

_WINDOWS_JOB_HANDLE: int | None = None


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Stellaris Companion Electron Backend",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Environment Variables:
  GOOGLE_API_KEY        Google API key when Gemini is selected
  STELLARIS_ADVISOR_PROVIDER
                        Provider for Advisor and Chronicle generation
                        (gemini, chatgpt, ollama, lm_studio, openrouter, deepseek, or custom)
  STELLARIS_ADVISOR_MODEL
                        Model identifier for a non-Gemini provider
  STELLARIS_ADVISOR_BASE_URL
                        OpenAI-compatible provider API base URL
  STELLARIS_ADVISOR_API_KEY
                        API key for DeepSeek, OpenRouter, or a custom provider
  STELLARIS_API_TOKEN   Bearer token for API authentication (required)
  STELLARIS_DB_PATH     Path to SQLite history DB (optional)
  STELLARIS_SAVE_PATH   Path to a specific save file (optional)
  STELLARIS_SAVE_DIR    Path to a Stellaris "save games" directory (optional)

Examples:
  python backend/electron_main.py
  python backend/electron_main.py --port 8742
  STELLARIS_SAVE_PATH=/path/to/save.sav python backend/electron_main.py
""",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8742,
        help="Port to bind to (default: 8742)",
    )
    parser.add_argument(
        "--save-path",
        type=str,
        default=None,
        help="Path to save file to load (overrides STELLARIS_SAVE_PATH)",
    )
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=None,
        help="Parent process PID (when launched by Electron). If the parent exits, this backend will exit too.",
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Run the local MCP stdio server instead of the Electron HTTP backend.",
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default=None,
        help="History database path to use with --mcp (defaults to STELLARIS_DB_PATH or stellaris_history.db).",
    )
    parser.add_argument(
        "--language",
        type=str,
        default=None,
        help="Language scope to use with --mcp cached content. Overrides --settings-path.",
    )
    parser.add_argument(
        "--settings-path",
        type=str,
        default=None,
        help="Electron settings JSON used to resolve the current MCP language.",
    )
    return parser.parse_args()


def _enable_windows_kill_on_close_job() -> None:
    """Ensure backend subprocess tree dies if this process is terminated on Windows.

    On Windows, terminating the parent process does not necessarily terminate its children.
    A Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE provides tree cleanup without
    shelling out to taskkill.
    """
    global _WINDOWS_JOB_HANDLE
    if os.name != "nt":
        return

    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        CreateJobObjectW = kernel32.CreateJobObjectW
        CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        CreateJobObjectW.restype = wintypes.HANDLE

        SetInformationJobObject = kernel32.SetInformationJobObject
        SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.INT,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        SetInformationJobObject.restype = wintypes.BOOL

        AssignProcessToJobObject = kernel32.AssignProcessToJobObject
        AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        AssignProcessToJobObject.restype = wintypes.BOOL

        GetCurrentProcess = kernel32.GetCurrentProcess
        GetCurrentProcess.argtypes = []
        GetCurrentProcess.restype = wintypes.HANDLE

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", wintypes.ULARGE_INTEGER),
                ("WriteOperationCount", wintypes.ULARGE_INTEGER),
                ("OtherOperationCount", wintypes.ULARGE_INTEGER),
                ("ReadTransferCount", wintypes.ULARGE_INTEGER),
                ("WriteTransferCount", wintypes.ULARGE_INTEGER),
                ("OtherTransferCount", wintypes.ULARGE_INTEGER),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        job = CreateJobObjectW(None, None)
        if not job:
            return

        ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            return

        ok = AssignProcessToJobObject(job, GetCurrentProcess())
        if not ok:
            # Likely already in a job that disallows nesting. Ignore.
            return

        _WINDOWS_JOB_HANDLE = int(job)
    except Exception:
        # Best-effort; running without a job object still works but may leak child processes on hard-kill.
        return


def _is_parent_alive(parent_pid: int) -> bool:
    if parent_pid <= 0:
        return False

    if os.name != "nt":
        try:
            os.kill(parent_pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    try:
        import ctypes
        import ctypes.wintypes as wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        OpenProcess = kernel32.OpenProcess
        OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        OpenProcess.restype = wintypes.HANDLE

        GetExitCodeProcess = kernel32.GetExitCodeProcess
        GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        GetExitCodeProcess.restype = wintypes.BOOL

        CloseHandle = kernel32.CloseHandle
        CloseHandle.argtypes = [wintypes.HANDLE]
        CloseHandle.restype = wintypes.BOOL

        handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, parent_pid)
        if not handle:
            return False

        try:
            exit_code = wintypes.DWORD()
            ok = GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return True
            return exit_code.value == STILL_ACTIVE
        finally:
            CloseHandle(handle)
    except Exception:
        return True


def _start_parent_watchdog(parent_pid: int | None) -> None:
    if not parent_pid:
        return
    if parent_pid == os.getpid():
        return

    def _watch() -> None:
        while True:
            time.sleep(1.0)
            if not _is_parent_alive(parent_pid):
                logger.info("Parent process %s exited; shutting down backend.", parent_pid)
                os._exit(0)

    t = threading.Thread(target=_watch, name="parent-watchdog", daemon=True)
    t.start()


def find_initial_save() -> Path | None:
    """Find an initial save file to load.

    Returns:
        Path to a save file, or None if not found
    """
    from stellaris_companion.save_loader import find_most_recent_save

    save = find_most_recent_save()
    if save:
        logger.info(f"Found save file: {save.name}")
    return save


def _normalize_input_path(raw_path: str) -> Path | None:
    """Normalize a user-provided path string for cross-platform consistency."""
    if not raw_path:
        return None
    try:
        expanded = os.path.expandvars(raw_path)
        return Path(expanded).expanduser().resolve(strict=False)
    except OSError:
        return None


def _pick_newer_existing_save(discovered: Path | None, hint: Path | None) -> Path | None:
    """Choose the newer readable save between a discovered file and a resume hint."""
    discovered_mtime: int | None = None
    if discovered is not None:
        try:
            discovered_mtime = discovered.stat().st_mtime_ns
        except OSError:
            discovered = None

    hint_mtime: int | None = None
    if hint is not None:
        try:
            hint_mtime = hint.stat().st_mtime_ns
        except OSError:
            hint = None

    if discovered is not None and hint is not None:
        assert discovered_mtime is not None and hint_mtime is not None
        return hint if hint_mtime >= discovered_mtime else discovered
    return discovered or hint


def resolve_save_inputs(args: argparse.Namespace) -> tuple[Path | None, list[Path] | None]:
    """Resolve initial save file and watch paths from args/env.

    Precedence:
      1) CLI --save-path (file)
      2) STELLARIS_SAVE_PATH (explicit file or directory override)
      3) Newest save across STELLARIS_SAVE_DIR and optional STELLARIS_LAST_SAVE_PATH resume hint
      4) platform defaults (Python-side)
    """
    from stellaris_companion.save_loader import find_most_recent_save_in_directory

    # CLI args override everything.
    if args.save_path:
        candidate = _normalize_input_path(args.save_path)
        if candidate and candidate.exists() and candidate.is_file():
            return candidate, None
        logger.warning("Ignoring --save-path (not a readable file): %s", args.save_path)

    env_save_path = os.environ.get("STELLARIS_SAVE_PATH")
    env_last_save_path = os.environ.get("STELLARIS_LAST_SAVE_PATH")
    env_save_dir = os.environ.get("STELLARIS_SAVE_DIR")

    save_dir: Path | None = None
    save_file: Path | None = None
    resume_hint_file: Path | None = None

    if env_save_path:
        p = _normalize_input_path(env_save_path)
        try:
            if p and p.exists() and p.is_file():
                save_file = p
            elif p and p.exists() and p.is_dir():
                save_dir = p
            else:
                logger.warning("Ignoring STELLARIS_SAVE_PATH (not found): %s", env_save_path)
        except OSError:
            logger.warning("Ignoring STELLARIS_SAVE_PATH (invalid): %s", env_save_path)

    if not save_file and env_last_save_path:
        p = _normalize_input_path(env_last_save_path)
        try:
            if p and p.exists() and p.is_file():
                resume_hint_file = p
            else:
                logger.debug(
                    "Ignoring STELLARIS_LAST_SAVE_PATH (not found): %s", env_last_save_path
                )
        except OSError:
            logger.debug("Ignoring STELLARIS_LAST_SAVE_PATH (invalid): %s", env_last_save_path)

    if not save_dir and env_save_dir:
        p = _normalize_input_path(env_save_dir)
        try:
            if p and p.exists() and p.is_dir():
                save_dir = p
            else:
                logger.warning("Ignoring STELLARIS_SAVE_DIR (not found): %s", env_save_dir)
        except OSError:
            logger.warning("Ignoring STELLARIS_SAVE_DIR (invalid): %s", env_save_dir)

    watch_paths = [save_dir] if save_dir else None

    # If we have no explicit file override, always discover the newest save in the
    # configured directory (or platform defaults) so saves created while Companion was
    # closed are loaded immediately, using STELLARIS_LAST_SAVE_PATH only as a tie-breaker
    # or fallback when no configured directory overrides it.
    if not save_file:
        if save_dir is not None:
            newest_in_dir = find_most_recent_save_in_directory(save_dir)
            hint_in_dir = None
            if resume_hint_file is not None:
                try:
                    if resume_hint_file.is_relative_to(save_dir):
                        hint_in_dir = resume_hint_file
                except ValueError:
                    hint_in_dir = None
            save_file = _pick_newer_existing_save(newest_in_dir, hint_in_dir)
        elif resume_hint_file is not None:
            newest_default = find_initial_save()
            save_file = _pick_newer_existing_save(newest_default, resume_hint_file)
        if save_file:
            logger.info(f"Found initial save file: {save_file.name}")

    return save_file, watch_paths


def validate_environment() -> None:
    """Validate required environment variables.

    Raises:
        ValueError: If required environment variables are missing.
    """
    if not os.environ.get("STELLARIS_API_TOKEN"):
        raise ValueError(
            "STELLARIS_API_TOKEN environment variable not set.\n"
            "The Electron app should generate a random token per launch."
        )


def _bind_server_socket(host: str, port: int) -> tuple[socket.socket, int]:
    """Bind a listening TCP socket so ephemeral --port 0 port numbers can be reported."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        bound_port = int(sock.getsockname()[1])
        return sock, bound_port
    except Exception:
        with contextlib.suppress(OSError):
            sock.close()
        raise


def _preload_gemini(companion: Any) -> None:
    """Load the Gemini SDK in the background so the first question does not wait for it."""
    preload = getattr(companion.client, "preload", None)
    if preload is None:
        return

    def _load() -> None:
        try:
            preload()
        except Exception as e:
            # The first question tries again and reports the problem to the player.
            logger.warning("Could not load the Gemini SDK early: %s", e)

    threading.Thread(target=_load, name="gemini-preload", daemon=True).start()


def _history_failure_marker(error: BaseException | None) -> str:
    """Name why the history database did not open, for the Electron shell."""
    # A failed upgrade can wrap the database error that caused it.
    while error is not None:
        message = str(error).lower()
        if isinstance(error, sqlite3.DatabaseError):
            if "malformed" in message or "not a database" in message:
                return "HISTORY_DB_DAMAGED"
            if "locked" in message or "busy" in message:
                return "HISTORY_DB_BUSY"
        error = error.__cause__ or error.__context__
    return "HISTORY_DB_UPGRADE_FAILED"


def main() -> None:
    """Main entry point for the Electron backend."""
    args = parse_args()

    if args.mcp:
        from backend.mcp.server import run_stdio_server

        run_stdio_server(
            db_path=args.db_path,
            language=args.language,
            settings_path=args.settings_path,
        )
        return

    logger.info("Stellaris Companion Electron Backend starting...")

    _enable_windows_kill_on_close_job()

    # Validate environment
    try:
        validate_environment()
    except ValueError as e:
        logger.error(str(e))
        sys.exit(1)

    _start_parent_watchdog(args.parent_pid)

    # Determine save path + watch paths (may be None to use defaults)
    save_path, watch_paths = resolve_save_inputs(args)

    # Only fall back to global platform defaults when no explicit save directory was configured.
    if save_path is None and not watch_paths:
        save_path = find_initial_save()

    if save_path:
        logger.info(f"Using save: {save_path}")
    else:
        logger.info("No save file found - server will start without a save loaded")

    # Import heavy modules after validation
    from backend.api.server import create_app
    from backend.core.companion import Companion
    from backend.core.database import get_default_db
    from backend.core.ingestion import IngestionManager
    from backend.core.save_watcher import SaveWatcher

    # Initialize history database
    try:
        db = get_default_db()
        logger.info(f"History DB ready: {db.path}")
    except Exception as e:
        # The Electron shell recognizes these markers and shows a focused recovery
        # message instead of leaving the user with a generic disconnected state.
        # A database that is only busy gets no marker, so the shell tries again.
        logger.error(f"{_history_failure_marker(e)}: {e}")
        sys.exit(1)

    # Initialize companion (Electron ingestion manager owns save loading + precompute).
    try:
        companion = Companion(save_path=None, auto_precompute=False)
        logger.info("Companion initialized (precompute managed by ingestion coordinator)")
    except Exception as e:
        logger.error(f"Failed to initialize companion: {e}")
        sys.exit(1)

    # Initialize ingestion coordinator (latest-only + cancelable parsing).
    ingestion = IngestionManager(companion=companion, db=db)
    ingestion.start()

    if save_path:
        logger.info(f"Initial save scheduled: {save_path.name}")
        ingestion.notify_save(save_path)

    # Initialize save watcher with callback to ingestion.notify_save
    def on_save_detected(path: Path) -> None:
        logger.info(f"New save detected: {path.name}")
        if ingestion.is_stale_copy(path):
            logger.info("Ignored: it is older than the save in use, so not written by the game now")
            return
        try:
            ingestion.notify_save(path)
            # The desktop app then checks the status at once.
            if sys.stdout is not None:
                sys.stdout.write("STELLARIS_SAVE_DETECTED\n")
                sys.stdout.flush()
        except Exception as e:
            logger.error(f"Failed to schedule ingestion: {e}")

    effective_watch_paths = watch_paths
    if save_path is not None:
        from stellaris_companion.save_loader import get_platform_save_paths

        base_paths = list(watch_paths) if watch_paths else list(get_platform_save_paths())
        save_parent = save_path.parent.resolve(strict=False)
        covered = False
        for existing in base_paths:
            try:
                existing_resolved = existing.resolve(strict=False)
                if save_parent == existing_resolved or existing_resolved in save_parent.parents:
                    covered = True
                    break
            except OSError:
                continue
        if not covered and save_parent.exists():
            base_paths.append(save_parent)
        effective_watch_paths = base_paths

    save_watcher = SaveWatcher(watch_paths=effective_watch_paths, on_save_detected=on_save_detected)
    valid_paths = save_watcher.get_valid_watch_paths()
    if valid_paths:
        logger.info(f"Watching {len(valid_paths)} path(s) for new saves")
        save_watcher.start()
    else:
        logger.warning("No valid save paths found to watch")

    # Create FastAPI app and attach state
    app = create_app()
    app.state.companion = companion
    app.state.db = db
    app.state.ingestion = ingestion

    # Start uvicorn server. Imported here because every save worker re-imports this module.
    import uvicorn

    from backend.api.ready_server import ReadyAnnouncingServer

    sock, bound_port = _bind_server_socket(args.host, args.port)
    instance_nonce = (os.environ.get("STELLARIS_BACKEND_INSTANCE_NONCE") or "").strip() or None
    ready_payload = {
        "host": args.host,
        "port": bound_port,
        "pid": os.getpid(),
        "instance_nonce": instance_nonce,
    }
    logger.info(f"Starting server on {args.host}:{bound_port}")

    try:
        config = uvicorn.Config(
            app,
            host=args.host,
            port=bound_port,
            log_level="info",
        )
        server = ReadyAnnouncingServer(
            config,
            ready_payload=ready_payload,
            on_ready=lambda: _preload_gemini(companion),
        )
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        with contextlib.suppress(OSError):
            sock.close()
        # Clean up save watcher, ingestion worker, providers, and database.
        if save_watcher.is_running:
            save_watcher.stop()
        ingestion.stop()
        provider_pool = getattr(app.state, "chronicle_provider_pool", None)
        if provider_pool is not None:
            provider_pool.close()
        companion.close()
        db.close()
        logger.info("Server stopped")


if __name__ == "__main__":
    import multiprocessing

    # A packaged save worker stops here. It needs the file logging set up above.
    multiprocessing.freeze_support()
    main()
