"""
Save Loader for Stellaris Companion
===================================

Utilities for finding and loading Stellaris save files.
Supports both local project saves and standard Stellaris save locations.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from .game_folders import save_dirs
from .paths import get_repo_root

_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)


def _open_shared(path: str, _flags: int) -> int:
    """Open a file on Windows so that others can still write, rename or delete it."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    generic_read, share_read_write_delete, open_existing = 0x80000000, 0x1 | 0x2 | 0x4, 3
    handle = create_file(path, generic_read, share_read_write_delete, None, open_existing, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return msvcrt.open_osfhandle(handle, os.O_RDONLY)


def open_save(path: Path) -> BinaryIO:
    """Open a save for reading without getting in the way of the game."""
    return open(str(path), "rb", opener=_open_shared if os.name == "nt" else None)


def get_platform_save_paths() -> list[Path]:
    """Where saves are kept on this platform; a new list on every call."""
    return save_dirs()


def _is_packaged() -> bool:
    """True when running as a PyInstaller-frozen app."""
    import sys

    return bool(getattr(sys, "frozen", False))


def find_most_recent_save_in_directory(save_dir: Path) -> Path | None:
    """Find the most recent .sav within a Stellaris 'save games' directory.

    Optimized for the Stellaris layout:
      save games/<empire>/<save>.sav

    This scans at most two levels deep to avoid the cost of an unbounded rglob.
    """
    try:
        if not save_dir.exists() or not save_dir.is_dir():
            return None
    except OSError:
        return None

    latest: Path | None = None
    latest_mtime = -1.0

    def consider(entry: os.DirEntry[str]) -> None:
        nonlocal latest, latest_mtime
        try:
            st = entry.stat()
        except (OSError, PermissionError):
            return
        if st.st_mtime > latest_mtime:
            latest_mtime = st.st_mtime
            latest = Path(entry.path)

    try:
        for candidate in _iter_saves_bounded(save_dir, max_depth=3):
            consider(candidate)
    except (OSError, PermissionError):
        return None

    return latest


def _iter_saves_bounded(base_path: Path, *, max_depth: int = 3) -> Iterator[os.DirEntry[str]]:
    """Yield ``*.sav`` files under ``base_path`` up to ``max_depth`` subfolders deep.

    Avoids unbounded ``rglob`` traversal over large repositories, ``.venv``,
    ``node_modules``, or Rust ``target`` trees.

    Yields directory entries: the listing already says which are folders, and on
    Windows it carries the size and time too, so large save folders on a slow or
    cloud drive need no extra lookup per file.
    """
    stack: list[tuple[str, int]] = [(str(base_path), 0)]
    while stack:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as listing:
                entries = list(listing)
        except (OSError, PermissionError):
            continue
        for entry in entries:
            try:
                if entry.is_dir():
                    if depth >= max_depth:
                        continue
                    if entry.name in _SKIP_SCAN_DIRS or entry.name.startswith("."):
                        continue
                    stack.append((entry.path, depth + 1))
                elif os.path.splitext(entry.name)[1].lower() == ".sav":
                    yield entry
            except (OSError, PermissionError):
                continue


def find_all_saves(search_paths: list[Path] | None = None) -> list[dict]:
    """Find all Stellaris save files in search paths.

    Args:
        search_paths: List of paths to search. If None, uses platform defaults
                      plus top-level project saves (never walking repo trees).

    Returns:
        List of dicts with save file info, sorted by modification time (newest first)
    """
    scan_targets: list[tuple[Path, int]] = []
    if search_paths is None:
        for path in get_platform_save_paths():
            scan_targets.append((path, 3))
        # Also check top-level project directory (dev only). Never walk the whole
        # repository tree (.venv, .git, node_modules, target).
        if not _is_packaged():
            project_dir = get_repo_root(Path(__file__))
            scan_targets.append((project_dir, 0))
            project_saves_dir = project_dir / "saves"
            if project_saves_dir.is_dir():
                scan_targets.append((project_saves_dir, 3))
    else:
        scan_targets = [(path, 3) for path in search_paths]

    saves = []
    seen_paths: set[Path] = set()

    for base_path, max_depth in scan_targets:
        try:
            if not base_path.exists():
                continue
        except OSError:
            continue

        for entry in _iter_saves_bounded(base_path, max_depth=max_depth):
            sav_file = Path(entry.path)
            try:
                resolved = sav_file.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                stat = entry.stat()
                saves.append(
                    {
                        "path": sav_file,
                        "name": sav_file.stem,
                        "size_mb": stat.st_size / (1024 * 1024),
                        "modified": datetime.fromtimestamp(stat.st_mtime),
                        "modified_timestamp": stat.st_mtime,
                    }
                )
            except (OSError, PermissionError):
                continue

    # Sort by modification time, newest first
    saves.sort(key=lambda x: x["modified_timestamp"], reverse=True)

    return saves


def find_most_recent_save(search_paths: list[Path] = None) -> Path | None:
    """Find the most recently modified save file.

    Args:
        search_paths: List of paths to search. If None, uses defaults.

    Returns:
        Path to most recent save, or None if no saves found
    """
    saves = find_all_saves(search_paths)
    if saves:
        return saves[0]["path"]
    return None


def find_saves_for_empire(empire_name: str, search_paths: list[Path] = None) -> list[dict]:
    """Find saves that match an empire name (in folder or filename).

    Args:
        empire_name: Empire name to search for (case-insensitive)
        search_paths: List of paths to search. If None, uses defaults.

    Returns:
        List of matching saves, sorted by modification time
    """
    all_saves = find_all_saves(search_paths)
    empire_lower = empire_name.lower()

    matching = []
    for save in all_saves:
        # Check if empire name is in the path (folder or filename)
        path_str = str(save["path"]).lower()
        if empire_lower in path_str:
            matching.append(save)

    return matching


def list_saves(limit: int = 10) -> None:
    """Print a list of available saves.

    Args:
        limit: Maximum number of saves to show
    """
    saves = find_all_saves()

    if not saves:
        print("No save files found.")
        return

    print(f"\nFound {len(saves)} save file(s):\n")
    print(f"{'#':<3} {'Modified':<20} {'Size':<10} {'Name/Path'}")
    print("-" * 80)

    for i, save in enumerate(saves[:limit]):
        mod_str = save["modified"].strftime("%Y-%m-%d %H:%M")
        size_str = f"{save['size_mb']:.1f} MB"
        # Show relative path if in project, full path otherwise
        path = save["path"]
        project_dir = get_repo_root(Path(__file__))
        try:
            rel_path = path.relative_to(project_dir)
            path_str = str(rel_path)
        except ValueError:
            path_str = str(path)

        print(f"{i + 1:<3} {mod_str:<20} {size_str:<10} {path_str}")

    if len(saves) > limit:
        print(f"\n... and {len(saves) - limit} more")


def load_save_interactive() -> Path | None:
    """Interactive save selection.

    Returns:
        Selected save path, or None if cancelled
    """
    saves = find_all_saves()

    if not saves:
        print("No save files found.")
        return None

    list_saves(limit=10)

    print("\nEnter number to select, or 'q' to quit:")

    while True:
        try:
            choice = input("> ").strip()

            if choice.lower() == "q":
                return None

            idx = int(choice) - 1
            if 0 <= idx < len(saves):
                return saves[idx]["path"]
            else:
                print(f"Invalid choice. Enter 1-{min(10, len(saves))}")
        except ValueError:
            print("Enter a number or 'q' to quit")
        except (EOFError, KeyboardInterrupt):
            return None


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        if sys.argv[1] == "--list":
            list_saves(limit=20)
        elif sys.argv[1] == "--recent":
            recent = find_most_recent_save()
            if recent:
                print(recent)
            else:
                print("No saves found", file=sys.stderr)
                sys.exit(1)
        elif sys.argv[1] == "--interactive":
            selected = load_save_interactive()
            if selected:
                print(f"\nSelected: {selected}")
            else:
                print("No save selected")
        else:
            print(f"Unknown option: {sys.argv[1]}")
            print(
                "Usage: python -m stellaris_companion.save_loader [--list|--recent|--interactive]"
            )
    else:
        # Default: show most recent
        recent = find_most_recent_save()
        if recent:
            print(f"Most recent save: {recent}")
            print(f"Modified: {datetime.fromtimestamp(recent.stat().st_mtime)}")
        else:
            print("No saves found")
