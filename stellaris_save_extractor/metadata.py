from __future__ import annotations

import re
from datetime import datetime

from stellaris_companion.campaign_evidence import resolve_content_availability

# All known major Stellaris DLCs (for detecting what's missing)
# Updated for Stellaris 4.x - add new DLCs as they release
KNOWN_MAJOR_DLCS = {
    # Expansions
    "Utopia",
    "Apocalypse",
    "Megacorp",
    "Federations",
    "Nemesis",
    "Overlord",
    "First Contact",
    "The Machine Age",
    "Nomads",
    "Willpower",
    # Story Packs
    "Leviathans",
    "Synthetic Dawn",
    "Distant Stars",
    "Ancient Relics",
    "Aquatics",
    "Toxoids",
    "Astral Planes",
    # Species Packs (less critical for mechanics)
    "Plantoids",
    "Humanoids",
    "Lithoids",
    "Necroids",
    # Free DLCs / Events
    "Horizon Signal",
    "Anniversary Portraits",
    # Paragons
    "Galactic Paragons",
    # Cosmic Storms
    "Cosmic Storms",
    # Grand Archive
    "Grand Archive",
}


class MetadataMixin:
    """Domain methods extracted from the original SaveExtractor."""

    def get_metadata(self) -> dict:
        """Get basic save metadata.

        Returns:
            Dict with empire name, date, version, required_dlcs, etc.
        """
        result = {
            "file_path": str(self.save_path),
            "file_size_mb": self.save_path.stat().st_size / (1024 * 1024),
            "modified": datetime.fromtimestamp(self.save_path.stat().st_mtime).isoformat(),
            "gamestate_loaded": getattr(self, "_gamestate", None) is not None,
        }
        if getattr(self, "_gamestate", None) is not None:
            result["gamestate_chars"] = len(self.gamestate)

        # The save's own top-level lines. Lines inside a block (the flag) are indented.
        for key, value in re.findall(r"^(version|name|date)\s*=(.*)$", self.meta, re.M):
            quoted = re.match(r'\s*"((?:\\.|[^"\\])*)"', value)
            # A name can contain quotes, which the game writes as \".
            result[key] = (
                re.sub(r'\\(["\\])', r"\1", quoted.group(1)) if quoted else value.strip().strip('"')
            )

        # Parse required_dlcs block
        result["required_dlcs"], result["required_dlcs_status"] = (
            self._parse_required_dlcs_evidence()
        )
        # A save made with mods lists them by the names the launcher shows.
        result["mods"] = self._quoted_names_block("mods")[0]

        return result

    def _parse_required_dlcs(self) -> list[str]:
        """Extract required_dlcs list from meta file.

        Parses blocks like:
            required_dlcs={
                "Federations"
                "Utopia"
            }

        Returns:
            List of DLC names (strings)
        """
        return self._parse_required_dlcs_evidence()[0]

    def _parse_required_dlcs_evidence(self) -> tuple[list[str], str]:
        """Distinguish a reported empty list from missing or malformed metadata."""
        return self._quoted_names_block("required_dlcs")

    def _quoted_names_block(self, key: str) -> tuple[list[str], str]:
        """The quoted names of a ``key={ "A" "B" }`` block of the save's header.

        Handles braces and escaped quotes inside quoted names (for example
        mod titles like ``Mod {4.5} "Beta"``). The status is ``reported``,
        ``not_recorded`` when the header has no such block, or ``invalid`` when
        the block holds anything but quoted names.
        """
        meta = getattr(self, "_meta", None) or ""
        # Ignore comments without stripping a # inside a quoted name.
        meta = re.sub(r'("(?:\\.|[^"\\])*")|#[^\n]*', lambda m: m.group(1) or "", meta)
        # At the start of a line: a name may contain the same words.
        if not re.search(rf"^\s*{re.escape(key)}\s*=", meta, re.M):
            return [], "not_recorded"

        open_match = re.search(rf"^\s*{re.escape(key)}\s*=\s*\{{", meta, re.M)
        if not open_match:
            return [], "invalid"

        # Walk to the matching closing brace while respecting quoted strings and escapes.
        in_quotes = False
        escaped = False
        close_idx: int | None = None
        for idx in range(open_match.end(), len(meta)):
            ch = meta[idx]
            if in_quotes:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_quotes = False
                continue

            if ch == '"':
                in_quotes = True
            elif ch == "{":
                return [], "invalid"
            elif ch == "}":
                close_idx = idx
                break

        if close_idx is None or in_quotes:
            return [], "invalid"

        block = meta[open_match.end() : close_idx]
        token_re = re.compile(r'"((?:\\.|[^"\\\n])*)"')
        raw_names = token_re.findall(block)
        residue = token_re.sub("", block)
        if residue.strip():
            return [], "invalid"
        names = [re.sub(r'\\(["\\])', r"\1", name) for name in raw_names]
        if any(not name.strip() for name in names):
            return [], "invalid"
        return names, "reported"

    def get_missing_dlcs(self) -> list[str]:
        """Return known standalone packs not reported by this save (legacy API).

        Absence from the save's requirement list is not proof that a feature is
        unavailable. Unknown/malformed evidence yields no negative inference.
        """
        content = resolve_content_availability(self.get_metadata())
        if content["dlc_evidence_status"] != "reported":
            return []
        indicated = set(content["reported_dlcs"]) | set(content["base_game_dlcs"])
        return sorted(KNOWN_MAJOR_DLCS - indicated)
