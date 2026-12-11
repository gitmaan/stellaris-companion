"""Local preparation of donated saves: list a campaign's saves and write a copy
whose player names are replaced, so a donation carries no player names.

Nothing here uploads. Electron uploads the prepared copy after the player consents.
"""

from __future__ import annotations

import hashlib
import re
import stat
import zipfile
from pathlib import Path
from typing import Any

MAX_SAVE_BYTES = 50 * 1024 * 1024
MAX_CANDIDATES = 20
# The player block sits near the start of the gamestate; never scan further.
PLAYER_SCAN_BYTES = 16 * 1024 * 1024
MAX_META_BYTES = 1024 * 1024
CHUNK = 1024 * 1024

_PLAYER_START = re.compile(rb"(?m)^player\s*=\s*\{")
_QUOTED = rb'"(?:[^"\\]|\\.)*"'
_NAME = re.compile(rb"(\bname\s*=\s*)" + _QUOTED)
_ANY_NAME = re.compile(rb"\bname\s*=")
_TOKEN = re.compile(_QUOTED + rb"|[{}]")
_DONATION_FILE = re.compile(
    r"^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\.sav$"
)


def _player_block(head: bytes) -> tuple[int, int] | None:
    """Return the (start, end) byte span of the top-level player block in head."""
    match = _PLAYER_START.search(head)
    if not match:
        return None
    depth = 0
    for token in _TOKEN.finditer(head, match.end() - 1):
        value = token.group()
        if value == b"{":
            depth += 1
        elif value == b"}":
            depth -= 1
            if depth == 0:
                return match.start(), token.end()
    return None


def _player_entries(block: bytes) -> int:
    """Count the entries directly inside the player block."""
    depth = 0
    entries = 0
    for token in _TOKEN.finditer(block):
        value = token.group()
        if value == b"{":
            depth += 1
            entries += depth == 2
        elif value == b"}":
            depth -= 1
    return entries


def _redact_block(block: bytes) -> bytes:
    """Replace every player name, or refuse if any name cannot be accounted for."""
    count = 0

    def replace(match: re.Match[bytes]) -> bytes:
        nonlocal count
        count += 1
        return match.group(1) + f'"Player {count}"'.encode()

    redacted = _NAME.sub(replace, block)
    if count != _player_entries(block) or len(_ANY_NAME.findall(block)) != count:
        raise ValueError("The save's player list could not be read.")
    return redacted


def _read_head(member: Any) -> tuple[bytes, tuple[int, int] | None]:
    """Read gamestate until its player block is complete, within the scan limit."""
    head = b""
    span = None
    while len(head) < PLAYER_SCAN_BYTES:
        chunk = member.read(min(CHUNK, PLAYER_SCAN_BYTES - len(head)))
        if not chunk:
            break
        head += chunk
        span = _player_block(head)
        if span:
            break
    return head, span


def _open_save(path: Path) -> zipfile.ZipFile:
    info = path.stat()
    if path.suffix.lower() != ".sav" or not stat.S_ISREG(info.st_mode):
        raise ValueError("Select a Stellaris save.")
    if not 4 <= info.st_size <= MAX_SAVE_BYTES:
        raise ValueError("Donated saves must be at most 50 MiB.")
    archive = zipfile.ZipFile(path)
    names = archive.namelist()
    if names.count("meta") != 1 or names.count("gamestate") != 1 or len(set(names)) != len(names):
        archive.close()
        raise ValueError("The file is not a Stellaris save.")
    return archive


def _meta_values(archive: zipfile.ZipFile) -> dict[str, str]:
    meta = archive.getinfo("meta")
    if meta.file_size > MAX_META_BYTES:
        raise ValueError("Save metadata is too large.")
    text = archive.read(meta).decode("utf-8", errors="replace")
    values: dict[str, str] = {}
    for key, val in re.findall(r'^\s*(name|date|version)\s*=\s*"?([^"\r\n]+)', text, re.M):
        values.setdefault(key, val)
    return values


def describe_donation_save(path: Path) -> dict[str, Any]:
    """Describe one save for the donation preview. Reads only its start."""
    with _open_save(path) as archive:
        values = _meta_values(archive)
        with archive.open("gamestate") as member:
            head, span = _read_head(member)
    players = _player_entries(head[span[0] : span[1]]) if span else 0
    return {
        "path": str(path),
        "filename": path.name,
        "sizeBytes": path.stat().st_size,
        "modifiedAt": int(path.stat().st_mtime * 1000),
        "empireName": values.get("name", "")[:200],
        "gameDate": values.get("date", "")[:32],
        "gameVersion": values.get("version", "")[:80],
        "playerCount": players,
        "multiplayer": players > 1,
    }


def list_donation_candidates(loaded_save: Path) -> dict[str, Any]:
    """The newest saves of the loaded save's campaign, newest first."""
    folder = loaded_save.resolve(strict=True).parent
    # Only real files in this folder: a link could point at another campaign's save.
    saves = [p for p in folder.glob("*.sav") if p.is_file() and not p.is_symlink()]
    saves.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    described = []
    for path in saves[:MAX_CANDIDATES]:
        try:
            described.append(describe_donation_save(path))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    return {"campaign": folder.name, "saves": described}


def prepare_donation(
    source: Path,
    destination: Path,
    *,
    campaign_folder: Path,
    expected_size: int | None = None,
    expected_modified_at: int | None = None,
) -> dict[str, Any]:
    """Write a copy of source with player names replaced to destination.

    source must be a save in campaign_folder. destination must not exist; its
    name is the donation ID. expected_size and expected_modified_at come from the
    preview the player consented to; a save that changed since is refused.
    Returns the copy's hash and size and the preview.
    """
    if source.is_symlink():
        raise ValueError("Only saves of the loaded campaign can be donated.")
    source = source.resolve(strict=True)
    if source.parent != campaign_folder.resolve(strict=True):
        raise ValueError("Only saves of the loaded campaign can be donated.")
    if not destination.is_absolute() or not _DONATION_FILE.match(destination.name):
        raise ValueError("Invalid donation destination.")
    if not destination.parent.is_dir():
        raise ValueError("Donation staging folder is missing.")
    before = source.stat()
    if (expected_size is not None and before.st_size != expected_size) or (
        expected_modified_at is not None and int(before.st_mtime * 1000) != expected_modified_at
    ):
        raise ValueError("The save changed since you chose it. Open the list again.")
    preview = describe_donation_save(source)
    # Created exclusively, so a failure below removes only this function's file.
    handle = destination.open("xb")
    try:
        with handle, _open_save(source) as archive, zipfile.ZipFile(handle, "w") as output:
            for info in archive.infolist():
                copy = zipfile.ZipInfo(info.filename, info.date_time)
                copy.compress_type = zipfile.ZIP_DEFLATED
                copy.external_attr = info.external_attr
                with (
                    archive.open(info) as member,
                    output.open(copy, "w", force_zip64=info.file_size >= 2**31) as target,
                ):
                    if info.filename == "gamestate":
                        head, span = _read_head(member)
                        if not span:
                            raise ValueError("The save's player list could not be read.")
                        block = _redact_block(head[span[0] : span[1]])
                        target.write(head[: span[0]] + block + head[span[1] :])
                    while chunk := member.read(CHUNK):
                        target.write(chunk)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("The save changed. Try again after saving finishes.")
        size = destination.stat().st_size
        if size > MAX_SAVE_BYTES:
            raise ValueError("Donated saves must be at most 50 MiB.")
        digest = hashlib.sha256()
        with destination.open("rb") as written:
            for chunk in iter(lambda: written.read(CHUNK), b""):
                digest.update(chunk)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    preview.pop("path")
    preview.pop("modifiedAt")
    return {**preview, "sha256": digest.hexdigest(), "sizeBytes": size}
