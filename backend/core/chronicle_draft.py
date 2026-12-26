"""Chronicle text that is still being written.

Drafts live in memory for the length of one generation request and are only shown to the
reader. They are never stored, exported or used as evidence.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from typing import Any

# A key, a (possibly unfinished) string value, or an object boundary.
_TOKEN = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)("?)(\s*:)?|[{}]', re.S)
_SURROGATE = re.compile("[\ud800-\udfff]")
_SECTION_TYPES = {"prose", "quote", "declaration"}


def _decode(raw: str) -> str:
    """Decode a JSON string that may stop inside an escape sequence."""
    try:
        text = json.loads(f'"{raw}"', strict=False)
    except ValueError:
        try:
            text = json.loads(f'"{raw[: raw.rfind(chr(92))]}"', strict=False)
        except ValueError:
            return ""
    # Half of an escaped emoji cannot be sent as UTF-8.
    return _SURROGATE.sub("", text)


def partial_story(raw: str) -> dict[str, Any]:
    """Return the readable part of an unfinished chapter or era object."""
    story: dict[str, Any] = {"title": "", "epigraph": "", "sections": []}
    depth = 0
    key: str | None = None
    for token in _TOKEN.finditer(raw):
        if token[0] in "{}":
            depth += 1 if token[0] == "{" else -1
            key = None
            if token[0] == "{" and depth == 2:
                story["sections"].append({"type": "prose", "text": "", "attribution": ""})
        elif token[3]:
            key = token[1]
        elif key is not None:
            target = story if depth == 1 else story["sections"][-1] if depth == 2 else {}
            if isinstance(target.get(key), str):
                value = _decode(token[1])
                if key != "type" or value in _SECTION_TYPES:
                    target[key] = value
            key = None
    story["sections"] = [section for section in story["sections"] if section["text"].strip()]
    return story


class ChronicleDraft:
    """The chapters and era one request has written but not saved yet."""

    def __init__(self) -> None:
        self._parts: list[tuple[dict[str, Any], list[str]]] = []

    def begin(
        self,
        number: int | None,
        start_date: str | None,
        end_date: str | None,
        *,
        rewrite: bool = False,
    ) -> None:
        """Start a chapter, or the current era when it has no number."""
        about = {
            "number": number,
            "start_date": start_date,
            "end_date": end_date,
            "rewrite": rewrite,
        }
        self._parts = [*self._parts, (about, [])]

    def write(self, piece: str | None) -> None:
        """Add text to the last part; None starts it again for a new attempt."""
        if self._parts:
            pieces = self._parts[-1][1]
            if piece is None:
                pieces.clear()
            else:
                pieces.append(piece)

    def clear(self) -> None:
        self._parts = []

    def read(self) -> list[dict[str, Any]]:
        parts = [{**about, **partial_story("".join(pieces))} for about, pieces in self._parts]
        return [part for part in parts if part["sections"]]


_drafts: dict[tuple[str, str], ChronicleDraft] = {}


@contextlib.contextmanager
def open_draft(save_id: str, language: str) -> Iterator[ChronicleDraft]:
    """Show a draft to readers until the request ends, however it ends."""
    draft = _drafts[(save_id, language)] = ChronicleDraft()
    try:
        yield draft
    finally:
        _drafts.pop((save_id, language), None)


def read_draft(save_id: str, language: str) -> list[dict[str, Any]]:
    draft = _drafts.get((save_id, language))
    return draft.read() if draft else []
