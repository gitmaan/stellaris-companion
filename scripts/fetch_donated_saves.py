#!/usr/bin/env python3
"""Download donated saves into the private local test collection.

Uses the same Cloudflare Access service credential as fetch_report_saves.py.
Each donation is stored in its own folder under the ignored
artifacts/save-corpus/ directory, so check_local_saves.py treats every
donation as a separate campaign:

    python scripts/fetch_donated_saves.py
    python scripts/check_local_saves.py --all artifacts/save-corpus

Already-downloaded donations are verified and skipped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from scripts.fetch_report_saves import SERVICE, NoRedirect, credentials
except ImportError:  # Run as a script from scripts/.
    from fetch_report_saves import SERVICE, NoRedirect, credentials  # type: ignore[no-redef]

MAX_BYTES = 50 * 1024 * 1024
MAX_PAGES = 1000
UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
FIELDS = ("gameVersion", "gameDate", "empireName", "note", "appVersion")


def validate(donation: dict) -> dict:
    if not isinstance(donation, dict) or not UUID.fullmatch(str(donation.get("id", ""))):
        raise ValueError("Invalid donation reference in list.")
    if not re.fullmatch(r"[a-f0-9]{64}", str(donation.get("sha256", ""))):
        raise ValueError("Invalid checksum in list.")
    size = donation.get("sizeBytes")
    if type(size) is not int or not 4 <= size <= MAX_BYTES:
        raise ValueError("Invalid donation size in list.")
    entry = {key: donation[key] for key in ("id", "sha256", "sizeBytes")}
    for key in FIELDS:
        entry[key] = str(donation.get(key) or "")[:500]
    entry["multiplayer"] = donation.get("multiplayer") is True
    entry["createdAt"] = donation.get("createdAt")
    return entry


def verified(path: Path, donation: dict) -> bool:
    if not path.is_file() or path.is_symlink() or path.stat().st_size != donation["sizeBytes"]:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as existing:
        while chunk := existing.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest() == donation["sha256"]


def download(donation: dict, root: Path, headers: dict[str, str], opener) -> tuple[Path, bool]:
    folder = root / donation["id"]
    target = folder / f"{donation['id']}.sav"
    if folder.is_symlink() or target.is_symlink():
        raise ValueError("Refusing a symlink download target.")
    if target.exists():
        if verified(target, donation):
            return target, False
        raise ValueError(f"{target} differs from its checksum; move it before retrying.")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".download-", dir=folder)
    try:
        request = urllib.request.Request(
            f"{SERVICE}/maintainer/donations/{donation['id']}/download", headers=headers
        )
        digest = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as output, opener.open(request, timeout=120) as response:
            if response.headers.get_content_type() != "application/octet-stream":
                raise ValueError("Expected a save download. Check Access authentication.")
            while chunk := response.read(256 * 1024):
                size += len(chunk)
                if size > donation["sizeBytes"]:
                    raise ValueError("Download exceeds declared size.")
                digest.update(chunk)
                output.write(chunk)
        if size != donation["sizeBytes"] or digest.hexdigest() != donation["sha256"]:
            raise ValueError("Donation checksum verification failed.")
        os.link(temporary, target)
        return target, True
    finally:
        Path(temporary).unlink(missing_ok=True)


def list_donations(headers: dict[str, str], opener) -> list[dict]:
    donations: list[dict] = []
    cursor = None
    for _ in range(MAX_PAGES):
        query = {"limit": "200", **({"after": cursor} if cursor else {})}
        request = urllib.request.Request(
            f"{SERVICE}/maintainer/donations?{urllib.parse.urlencode(query)}", headers=headers
        )
        with opener.open(request, timeout=30) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("Donation list is too large.")
        page = json.loads(raw)
        if not isinstance(page.get("donations"), list):
            raise ValueError("Unexpected donation list.")
        donations.extend(validate(donation) for donation in page["donations"])
        cursor = page.get("next")
        if not cursor:
            return donations
        if not isinstance(cursor, str) or len(cursor) > 512:
            raise ValueError("Unexpected donation cursor.")
    raise ValueError("Too many donation pages.")


def write_manifest(root: Path, donations: list[dict]) -> None:
    receipt = root / "manifest.json"
    if receipt.is_symlink():
        raise ValueError("Refusing a symlink manifest.")
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", dir=root)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump({"source": SERVICE, "donations": donations}, output, indent=2)
            output.write("\n")
        os.replace(temporary, receipt)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=Path("artifacts/save-corpus"))
    args = parser.parse_args()
    try:
        root = args.output.absolute()
        if root.is_symlink():
            raise ValueError("The output directory must not be a symlink.")
        headers = {
            **credentials(),
            "Accept": "application/json",
            "User-Agent": "stellaris-save-donations-helper",
        }
        opener = urllib.request.build_opener(NoRedirect)
        donations = list_donations(headers, opener)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        new = 0
        for donation in donations:
            new += download(donation, root, headers, opener)[1]
        # No credentials or local source paths are recorded here.
        write_manifest(root, donations)
        print(f"{len(donations)} donated save(s), {new} new, in {root}.")
        return 0
    except (OSError, ValueError, urllib.error.URLError) as error:
        print(f"Donation retrieval failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
