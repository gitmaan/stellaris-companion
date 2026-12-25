"""What the player's own game calls things.

A save records technologies, buildings, traditions and the rest by internal ID,
and an ID often says nothing about the name on screen: ``building_factory_3`` is
"Civilian Repli-Complexes". The installed game has the real name of every ID, for
the version the player runs, in the language they play in, with their mods. This
module reads those names from the game's own text files, the way the game loads
them, and answers "what is this ID called?".

Without an install (a save opened on another machine) there are no names here and
callers fall back to the catalogs shipped with the app, or keep the ID.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import zlib
from contextlib import suppress
from pathlib import Path

from .game_install import DEFAULT_LANGUAGE, GameInstall, find_game_install

logger = logging.getLogger(__name__)

# A name longer than this is a description or event text that shares a key shape.
MAX_NAME_LENGTH = 80
# The game can be patched, or its language or mods changed, while the app is open.
RECHECK_SECONDS = 60.0
_CACHE_ENTRIES_PER_ROW = 32
_CACHE_DIR_ENV = "STELLARIS_GAME_NAMES_CACHE_DIR"

_HEADER = re.compile(r"^l_(\w+):[ \t]*(?:#.*)?$", re.M)
_ENTRY_PREFIX = re.compile(r'^[ \t]*([^\s:#"]+):\d*[ \t]*"(.*)$')
_TRAILING_COMMENT = re.compile(r"[ \t]*(?:#.*)?$")
_ENTRY = re.compile(
    r'^[ \t]*([^\s:#"]+):\d*[ \t]*"([^\r\n]*)"[ \t]*(?:#[^"\r\n]*)?\r?$',
    re.M,
)


def _iter_localisation_entries(body: str):
    """Yield ``(key, raw_value)`` pairs from one language section.

    Supports inner unescaped quotes, trailing comments containing quotes, and
    Paradox values that end in an unescaped-style trailing backslash.
    """
    for raw_line in body.splitlines():
        line = raw_line.rstrip("\r")
        match = _ENTRY_PREFIX.match(line)
        if not match:
            continue
        key, rest = match.groups()
        chosen: int | None = None
        idx = rest.find('"')
        while idx >= 0:
            if _TRAILING_COMMENT.match(rest, idx + 1):
                before = rest[:idx]
                backslashes = idx - len(before.rstrip("\\"))
                if backslashes % 2 == 0:
                    chosen = idx
                    break
            idx = rest.find('"', idx + 1)
        if chosen is None:
            # Fallback for Paradox strings ending with a literal backslash before the closing quote.
            for idx in range(len(rest) - 1, -1, -1):
                if rest[idx] == '"' and _TRAILING_COMMENT.match(rest, idx + 1):
                    chosen = idx
                    break
        if chosen is not None:
            yield key, rest[:chosen]


# "$key$", also written with a format or a grammatical case: "$key|g$", "$2&gen$".
_REFERENCE = re.compile(r"\$([^$|&\s]+)(?:[|&][^$]*)?\$")
_GRAMMAR_TAG = re.compile(r"&!\s*[\w,]+")
_COLOUR = re.compile(r"§.")
_ICON = re.compile(r"£[^£\s]+£")

_LANGUAGE_NAMES = {
    "braz_por": "Brazilian Portuguese",
    "simp_chinese": "Simplified Chinese",
}


def _iter_localisation_files(content_dir: Path, language: str) -> list[Path]:
    """Return localisation ``.yml`` files for ``language`` in Stellaris load order."""
    root = content_dir / "localisation"
    if not root.is_dir():
        return []
    suffix = f"l_{language.lower()}"

    def raise_unless_denied(error: OSError) -> None:
        if not isinstance(error, PermissionError):
            raise error

    found: list[tuple[bool, str, str]] = []
    # Unlike rglob, os.walk makes no Path for the files of the other languages.
    for folder, _, names in os.walk(root, onerror=raise_unless_denied):
        in_replace = "replace" in folder[len(str(root)) :].split(os.sep)
        for name in names:
            # Only Windows ignores the case of the file type.
            if name[:-4].lower().endswith(suffix) and os.path.normcase(name).endswith(".yml"):
                found.append((in_replace, name.lower(), os.path.join(folder, name)))
    return [Path(path) for _, _, path in sorted(found)]


def _read_localisation_into(
    content_dir: Path,
    language: str,
    entries: dict[str, str],
    *,
    max_length: int | None = None,
) -> None:
    """Populate ``entries`` in Stellaris load order from one content directory."""
    lang_lower = language.lower()
    for path in _iter_localisation_files(content_dir, language):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            logger.warning("Could not read game text file %s", path)
            continue
        sections = _HEADER.split(text)
        for header, body in zip(sections[1::2], sections[2::2], strict=True):
            if header.lower() == lang_lower:
                if max_length is None:
                    entries.update(_iter_localisation_entries(body))
                else:
                    for key, raw_value in _iter_localisation_entries(body):
                        plain = default_form(raw_value)
                        if len(plain) <= max_length:
                            entries[key] = plain
                        else:
                            entries.pop(key, None)


def read_localisation(
    content_dir: Path,
    language: str,
    *,
    max_length: int | None = None,
) -> dict[str, str]:
    """Every ``key: "text"`` entry one game or mod folder defines for a language.

    The game reads a file when its name ends in ``l_<language>`` and its first
    line is ``l_<language>:``; folders are only for tidiness. Files in a
    ``replace`` folder load last, which is how a mod renames something.

    When ``max_length`` is given, entries are reduced to their ``default_form``
    and long description strings are discarded during the file scan to keep
    memory usage low.
    """
    entries: dict[str, str] = {}
    _read_localisation_into(content_dir, language, entries, max_length=max_length)
    return entries


def _disk_cache_dir() -> Path | None:
    """Platform cache folder for pre-parsed game localisation maps."""
    override = os.environ.get(_CACHE_DIR_ENV)
    if override is not None:
        return Path(override).expanduser() if override.strip() else None
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "stellaris-companion" / "game_names"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else home / "AppData" / "Local"
        return base / "stellaris-companion" / "cache" / "game_names"
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache).expanduser() if xdg_cache else home / ".cache"
    return base / "stellaris-companion" / "game_names"


def _install_cache_path(install: GameInstall) -> Path | None:
    cache_dir = _disk_cache_dir()
    if cache_dir is None:
        return None
    identity = json.dumps(
        [
            str(install.game_dir),
            install.version,
            install.language,
            [str(path) for path in install.mod_dirs],
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:24]
    return cache_dir / f"{digest}.json"


def _localisation_fingerprint(install: GameInstall) -> list[list[object]]:
    """Lightweight stat fingerprint of all localisation files for an install."""
    fingerprint: list[list[object]] = []
    for content_dir in install.content_dirs:
        for path in _iter_localisation_files(content_dir, install.language):
            try:
                st = path.stat()
            except OSError:
                continue
            fingerprint.append([str(path), st.st_size, st.st_mtime_ns])
    return fingerprint


class _StoredEntries:
    """The entries of a cache file; a row of them is decoded when one of its keys is asked for."""

    def __init__(self, body: bytes) -> None:
        self._body = body
        self._line_ends = [match.start() for match in re.finditer(b"\n", body)]
        self._count = int(body[: self._line_ends[0]])
        self._rows: dict[int, dict[str, str]] = {}

    def __len__(self) -> int:
        return self._count

    def get(self, key: str) -> str | None:
        if not isinstance(key, str):
            return None
        index = _row_index(key, len(self._line_ends) - 1)
        row = self._rows.get(index)
        if row is None:
            line = self._body[self._line_ends[index] : self._line_ends[index + 1]]
            row = self._rows[index] = json.loads(line)
        return row.get(key)


def _row_index(key: str, row_count: int) -> int:
    return zlib.crc32(key.encode("utf-8", "surrogatepass")) % row_count


def _cache_header(fingerprint: list[list[object]], max_length: int) -> bytes:
    """What a cache file's first line must be: the app build and the game text it was made from."""
    packaged = getattr(sys, "frozen", False)
    # The packaged app's stamp holds its version and build time.
    build = Path(sys.executable).with_name("build-info.json") if packaged else Path(__file__)
    digest = hashlib.sha256(build.read_bytes()).hexdigest()
    return json.dumps([digest, max_length, fingerprint]).encode("ascii") + b"\n"


def _load_disk_cache(
    cache_path: Path | None,
    fingerprint: list[list[object]],
    max_length: int,
) -> _StoredEntries | None:
    if cache_path is None:
        return None
    try:
        header = _cache_header(fingerprint, max_length)
        with cache_path.open("rb") as handle:
            if handle.readline() != header:
                return None
            body = handle.read()
    except OSError:
        return None
    if body[-8:] != b"%08x" % zlib.crc32(memoryview(body)[:-8]):
        return None
    return _StoredEntries(body)


def _save_disk_cache(
    cache_path: Path | None,
    fingerprint: list[list[object]],
    max_length: int,
    entries: dict[str, str],
) -> None:
    """Write the header, the entry count, rows of entries as JSON, then a checksum of those."""
    if cache_path is None:
        return
    tmp_path: Path | None = None
    try:
        header = _cache_header(fingerprint, max_length)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        rows: list[dict[str, str]] = [{} for _ in range(len(entries) // _CACHE_ENTRIES_PER_ROW + 1)]
        for key, text in entries.items():
            rows[_row_index(key, len(rows))][key] = text
        fd, tmp_name = tempfile.mkstemp(dir=str(cache_path.parent), prefix=".names-", suffix=".tmp")
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(header)
            checksum = 0
            for part in [len(entries), *rows]:
                line = json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                handle.write(line)
                checksum = zlib.crc32(line, checksum)
            handle.write(b"%08x" % checksum)
        os.replace(tmp_path, cache_path)
    except (OSError, TypeError, ValueError):
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()


def default_form(text: str) -> str:
    """The form of a text used when it stands on its own.

    Languages with gender or case give a text several forms ("Земля|||gen:Земли")
    and tag words for agreement ("Iniciativa&!fem"). The first form is the plain one.
    """
    return _GRAMMAR_TAG.sub("", text.split("|||", 1)[0])


class GameNames:
    """Display names by game text key, with references and formatting resolved."""

    def __init__(
        self,
        entries: dict[str, str] | _StoredEntries,
        *,
        language: str = DEFAULT_LANGUAGE,
        version: str | None = None,
    ) -> None:
        self.language = language
        self.version = version
        self._entries = entries
        self._names: dict[str, str | None] = {}
        self._stored_names: dict[str, str | None] = {}

    @classmethod
    def from_install(cls, install: GameInstall) -> GameNames:
        max_len = 2 * MAX_NAME_LENGTH
        cache_path = _install_cache_path(install)
        fingerprint = _localisation_fingerprint(install) if cache_path is not None else []
        cached = _load_disk_cache(cache_path, fingerprint, max_len)
        if cached is not None:
            return cls(cached, language=install.language, version=install.version)

        entries: dict[str, str] = {}
        for content_dir in install.content_dirs:
            # Names and what they refer to are short; dropping long text during scan keeps memory small.
            # Resolve into the shared map so overlength mod overrides evict short vanilla entries.
            _read_localisation_into(content_dir, install.language, entries, max_length=max_len)
        if cache_path is not None and fingerprint:
            _save_disk_cache(cache_path, fingerprint, max_len, entries)
        return cls(entries, language=install.language, version=install.version)

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def source(self) -> str:
        """Where these names come from, for telling a model how far to trust them."""
        language = _LANGUAGE_NAMES.get(self.language, self.language.replace("_", " ").title())
        version = f", {self.version}" if self.version else ""
        return f"{language} text of the installed game{version}"

    def name(self, key: str) -> str | None:
        """The name shown for ``key``, or None when the game has no plain name for it."""
        try:
            return self._names[key]
        except KeyError:
            name = self._names[key] = self._resolve(key, ())
            return name

    def _resolve(self, key: str, seen: tuple[str, ...]) -> str | None:
        text = self._entries.get(key)
        if text is None or key in seen:
            return None
        unresolved = False

        def substitute(match: re.Match[str]) -> str:
            nonlocal unresolved
            value = self._resolve(match.group(1), (*seen, key))
            unresolved = unresolved or value is None
            return value or ""

        text = _REFERENCE.sub(substitute, default_form(text))
        text = _COLOUR.sub("", _ICON.sub("", text))
        text = " ".join(text.replace('\\"', '"').replace("\\n", " ").split())
        # "[Root.GetName]" is filled in by the running game; it is not a fixed name.
        if unresolved or not text or "[" in text or len(text) > MAX_NAME_LENGTH:
            return None
        return text


_lock = threading.Lock()
_names: GameNames | None = None
_install: GameInstall | None = None
_checked_at: float | None = None
_pinned = False


def installed_names() -> GameNames | None:
    """Names from the game installed on this machine, read on first use."""
    global _names, _install, _checked_at
    if _pinned or (_checked_at is not None and time.monotonic() - _checked_at < RECHECK_SECONDS):
        return _names
    with _lock:
        if _checked_at is None or time.monotonic() - _checked_at >= RECHECK_SECONDS:
            install = find_game_install()
            if install != _install or _checked_at is None:
                _names = _load(install)
                _install = install
            _checked_at = time.monotonic()
    return _names


def _load(install: GameInstall | None) -> GameNames | None:
    if install is None:
        logger.info("No Stellaris install found; using the name catalogs shipped with the app")
        return None
    started = time.monotonic()
    try:
        names = GameNames.from_install(install)
    except OSError:
        logger.exception("Could not read game text from %s", install.game_dir)
        return None
    if not names:
        logger.warning("No %s game text under %s", install.language, install.game_dir)
        return None
    logger.info(
        "Read %d game text entries (%s, %d mods) in %.1fs",
        len(names),
        names.source,
        len(install.mod_dirs),
        time.monotonic() - started,
    )
    return names


def use_names(names: GameNames | None) -> None:
    """Answer from ``names`` (or from no install) instead of searching this machine."""
    global _names, _pinned
    with _lock:
        _names, _pinned = names, True


def use_installed_game() -> None:
    """Undo :func:`use_names`: look for the installed game again."""
    global _names, _install, _checked_at, _pinned
    with _lock:
        _names, _install, _checked_at, _pinned = None, None, None, False


def game_name(*keys: object) -> str | None:
    """The installed game's name for the first of ``keys`` that has one."""
    names = installed_names()
    if names is None:
        return None
    for key in keys:
        if isinstance(key, str) and key.strip():
            name = names.name(key.strip())
            if name:
                return name
    return None


def names_source() -> str | None:
    """A short description of the installed game's names, or None without an install."""
    names = installed_names()
    return names.source if names else None
