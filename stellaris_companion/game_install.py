"""Find the player's own Stellaris install and how it is set up.

The game on this machine is the authority on what things are called: it has the
names for the installed version, in the language the player plays in, including
any mods they have enabled. This module only locates it and reads three small
settings files; nothing is copied and nothing leaves the machine.
The places it looks are the ones ``game_folders`` lists, shared with the search for saves.

``STELLARIS_GAME_DIR`` points at an install the search does not find. When it is
set, only that folder is used; set it to an empty string to use no install at all.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .game_folders import steam_libraries, user_dirs

GAME_DIR_ENV = "STELLARIS_GAME_DIR"
DEFAULT_LANGUAGE = "english"

_LANGUAGE = re.compile(r'^\s*language\s*=\s*"?l_(\w+)"?', re.M)
_MOD_PATH = re.compile(r'^\s*path\s*=\s*"([^"]+)"', re.M)
_WINDOWS_DRIVE = re.compile(r"^([a-zA-Z]):[\\/](.*)$")


@dataclass(frozen=True)
class GameInstall:
    """An installed game: its folder, version, language and enabled mods."""

    game_dir: Path
    version: str | None = None
    language: str = DEFAULT_LANGUAGE
    mod_dirs: tuple[Path, ...] = ()

    @property
    def content_dirs(self) -> tuple[Path, ...]:
        """The game folder, then each enabled mod in load order."""
        return (self.game_dir, *self.mod_dirs)


def find_game_install() -> GameInstall | None:
    """The Stellaris install on this machine, or None when there is none to read."""
    override = os.environ.get(GAME_DIR_ENV)
    if override is None:
        candidates = _candidate_game_dirs()
    else:
        candidates = [Path(override).expanduser()] if override.strip() else []
    game_dir = next((path for path in candidates if is_game_dir(path)), None)
    if game_dir is None:
        return None
    user_dir = _find_user_dir()
    return GameInstall(
        game_dir=game_dir,
        version=read_game_version(game_dir),
        language=_read_language(user_dir),
        mod_dirs=_enabled_mod_dirs(user_dir),
    )


def is_game_dir(path: Path) -> bool:
    try:
        return (path / "localisation").is_dir() and (path / "common").is_dir()
    except OSError:
        return False


def read_game_version(game_dir: Path) -> str | None:
    """The version the launcher shows, such as ``Cygnus v4.5.3 (4e91)``."""
    try:
        settings = json.loads(_read(game_dir / "launcher-settings.json"))
    except (OSError, ValueError):
        return None
    version = settings.get("version") if isinstance(settings, dict) else None
    return version.strip() if isinstance(version, str) and version.strip() else None


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _chosen_save_dir() -> Path | None:
    """The save folder the player pointed the app at, when it is not a standard one."""
    chosen = os.environ.get("STELLARIS_SAVE_DIR")
    return Path(chosen).expanduser() if chosen and chosen.strip() else None


def _candidate_game_dirs() -> list[Path]:
    candidates = [library / "steamapps" / "common" / "Stellaris" for library in steam_libraries()]
    # A save folder inside a Steam library Steam's own list does not mention.
    chosen = _chosen_save_dir()
    for parent in chosen.parents if chosen else ():
        if parent.name == "steamapps":
            candidates.append(parent / "common" / "Stellaris")
    if sys.platform == "win32":
        for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
            base = os.environ.get(variable)
            if base:
                candidates.append(Path(base) / "GOG Galaxy" / "Games" / "Stellaris")
        candidates.append(Path("C:/GOG Games/Stellaris"))
    return list(dict.fromkeys(candidates))


def _find_user_dir() -> Path | None:
    """The folder holding the player's settings, saves and mods."""
    chosen = _chosen_save_dir()
    for user_dir in [*([chosen.parent] if chosen else []), *user_dirs()]:
        try:
            if (user_dir / "settings.txt").is_file():
                return user_dir
        except OSError:
            continue
    return None


def _read_language(user_dir: Path | None) -> str:
    if user_dir is None:
        return DEFAULT_LANGUAGE
    try:
        match = _LANGUAGE.search(_read(user_dir / "settings.txt"))
    except OSError:
        return DEFAULT_LANGUAGE
    return match.group(1).lower() if match else DEFAULT_LANGUAGE


def _proton_drive_c(user_dir: Path) -> Path | None:
    """Return the enclosing Proton ``drive_c`` folder if ``user_dir`` is inside one."""
    for candidate in (user_dir, *user_dir.parents):
        if candidate.name.lower() == "drive_c":
            return candidate
    return None


def _resolve_mod_path(raw_path: str, user_dir: Path) -> Path:
    """Resolve a ``.mod`` path entry, mapping Linux Proton ``Z:/`` and ``C:/`` paths."""
    if sys.platform.startswith("linux"):
        drive_match = _WINDOWS_DRIVE.match(raw_path.strip())
        if drive_match:
            drive = drive_match.group(1).lower()
            rest = drive_match.group(2).replace("\\", "/").lstrip("/")
            if drive == "z":
                return Path("/") / rest
            if drive == "c":
                drive_c = _proton_drive_c(user_dir)
                if drive_c is not None:
                    direct = drive_c / rest
                    if direct.exists():
                        return direct
                    if rest.startswith("Users/"):
                        lowered = drive_c / ("users/" + rest[6:])
                        if lowered.exists():
                            return lowered
                    return direct
    mod_dir = Path(raw_path).expanduser()
    if not mod_dir.is_absolute():
        mod_dir = user_dir / mod_dir
    return mod_dir


def _enabled_mod_dirs(user_dir: Path | None) -> tuple[Path, ...]:
    """Folders of the mods in the playset the launcher last started the game with."""
    if user_dir is None:
        return ()
    try:
        playset = json.loads(_read(user_dir / "dlc_load.json"))
    except (OSError, ValueError):
        return ()
    enabled = playset.get("enabled_mods") if isinstance(playset, dict) else None
    mod_dirs: list[Path] = []
    for descriptor in enabled if isinstance(enabled, list) else []:
        if not isinstance(descriptor, str):
            continue
        try:
            match = _MOD_PATH.search(_read(user_dir / descriptor))
        except OSError:
            continue
        if not match:
            continue
        mod_dir = _resolve_mod_path(match.group(1), user_dir)
        try:
            if mod_dir.is_dir() and mod_dir not in mod_dirs:
                mod_dirs.append(mod_dir)
        except OSError:
            continue
    return tuple(mod_dirs)
