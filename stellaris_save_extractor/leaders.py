from __future__ import annotations

import contextlib
import logging

# Rust bridge for fast Clausewitz parsing (required - no fallback)
from stellaris_companion.rust_bridge import (
    ParserError,
    _get_active_session,
)
from stellaris_companion.stored_names import stored_name
from stellaris_save_extractor.save_values import one, repeated, text

logger = logging.getLogger(__name__)

# Envoys are stored as leaders in the save, but the game shows them in the
# diplomacy panel (assigned to the galactic community, federations, spy networks,
# improving/harming relations) — NOT in the Leaders screen. So the leader roster
# count excludes them and they are reported separately.
ENVOY_CLASS = "envoy"


def _partition_envoys(leaders: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split a leader list into (roster, envoys) by class."""
    roster = [leader for leader in leaders if leader.get("class") != ENVOY_CLASS]
    envoys = [leader for leader in leaders if leader.get("class") == ENVOY_CLASS]
    return roster, envoys


class LeadersMixin:
    """Domain methods extracted from the original SaveExtractor."""

    def get_leaders(self) -> dict:
        """Get the player's leader information (cached per extraction).

        Requires Rust session mode for extraction.

        Returns:
            Dict with leader details including scientists, admirals, generals, governors

        Raises:
            ParserError: If no Rust session is active
        """
        cached = getattr(self, "_leaders_result_cache", None)
        if cached is not None:
            return cached
        result = self._get_leaders_rust()
        self._leaders_result_cache = result
        return result

    def _get_leaders_rust(self) -> dict:
        """Read the player's leaders from the parsed ``leaders`` section.

        Returns:
            Dict with leader details

        Raises:
            ParserError: If no Rust session is active
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_leaders()")

        result = {"leaders": [], "envoys": [], "count": 0, "envoy_count": 0, "by_class": {}}

        player_id = self.get_player_empire_id()
        class_counts = {}

        # Authoritative hired-leader roster. In 4.x the leaders section also holds
        # unrecruited recruitment-pool candidates tagged with the player's country,
        # so we fetch only owned_leaders via get_entries (absent -> None falls back
        # to the legacy country scan; empty set -> 0 leaders with zero IPC).
        owned_leader_ids = self._get_player_owned_leader_ids()

        player_leaders_data = []
        if owned_leader_ids is not None:
            if not owned_leader_ids:
                return result
            for row in session.get_entries("leaders", sorted(owned_leader_ids)):
                leader_id = row.get("_key")
                leader_data = row.get("_value") if "_value" in row else row
                if leader_id is None or not isinstance(leader_data, dict):
                    continue
                leader_class = text(leader_data.get("class"))
                if not leader_class:
                    continue
                player_leaders_data.append((str(leader_id), leader_data, leader_class))
        else:
            for leader_id, leader_data in session.iter_section("leaders"):
                # P010: entry might be string "none" for deleted entries
                if not isinstance(leader_data, dict):
                    continue

                country_id = leader_data.get("country")
                try:
                    if country_id is None or int(one(country_id)) != player_id:
                        continue
                except (ValueError, TypeError):
                    continue

                # P011: Extract class using .get() with defaults
                leader_class = text(leader_data.get("class"))
                if not leader_class:
                    continue

                player_leaders_data.append((str(leader_id), leader_data, leader_class))

        leaders_found = []
        for leader_id, leader_data, leader_class in player_leaders_data:
            leader_info = {
                "id": leader_id,
                "class": leader_class,
            }

            # Extract name from the name block
            name = self._extract_leader_name_rust(leader_data)
            if name:
                leader_info["name"] = name

            # P012: Extract level, handle float/malformed variations safely
            level = leader_data.get("level")
            if level is not None:
                with contextlib.suppress(ValueError, TypeError):
                    leader_info["level"] = int(float(one(level)))

            # Extract age safely
            age = leader_data.get("age")
            if age is not None:
                with contextlib.suppress(ValueError, TypeError):
                    leader_info["age"] = int(float(one(age)))

            traits = [str(trait) for trait in repeated(leader_data.get("traits"))]
            if traits:
                leader_info["traits"] = traits

            # Extract experience safely
            experience = leader_data.get("experience")
            if experience is not None:
                with contextlib.suppress(ValueError, TypeError):
                    leader_info["experience"] = float(one(experience))

            # Extract date fields for history diffing (hire/death events)
            # death_date: When leader died (null for living leaders)
            death_date = leader_data.get("death_date")
            if death_date:
                leader_info["death_date"] = death_date

            # date_added: When leader was added to empire roster
            date_added = leader_data.get("date_added")
            if date_added:
                leader_info["date_added"] = date_added

            # recruitment_date: When leader was recruited
            # May be stored as recruitment_date, pre_ruler_date (for rulers), or date
            recruitment_date = leader_data.get("recruitment_date")
            if not recruitment_date:
                recruitment_date = leader_data.get("pre_ruler_date")
            if not recruitment_date:
                recruitment_date = leader_data.get("date")
            if recruitment_date:
                leader_info["recruitment_date"] = recruitment_date

            leaders_found.append(leader_info)

            # Count by class
            if leader_class not in class_counts:
                class_counts[leader_class] = 0
            class_counts[leader_class] += 1

        # Sort by leader ID to ensure consistent ordering (safe for non-numeric IDs)
        leaders_found.sort(
            key=lambda x: (0, int(x["id"])) if str(x["id"]).isdigit() else (1, str(x["id"]))
        )

        # Envoys are diplomatic units shown separately from the Leaders screen, so
        # the roster count excludes them (matches the in-game count).
        roster, envoys = _partition_envoys(leaders_found)
        result["leaders"] = roster
        result["envoys"] = envoys
        result["count"] = len(roster)
        result["envoy_count"] = len(envoys)
        result["by_class"] = class_counts

        return result

    @staticmethod
    def _clean_leader_name_part(value: object) -> str | None:
        """Extract a readable name token from a leader variable value."""
        if not isinstance(value, dict):
            return None
        val_key = value.get("key", "")
        if not isinstance(val_key, str) or not val_key.strip():
            return None
        val_key = val_key.strip()
        if value.get("literal") == "yes":
            return val_key
        if "_CHR_" in val_key:
            return val_key.split("_CHR_")[-1].replace("_", " ").strip() or None
        if val_key.startswith("NAME_"):
            return val_key[5:].replace("_", " ").strip() or None
        if not val_key.startswith("%"):
            return val_key.replace("_", " ").strip() or None
        return None

    def _extract_leader_name_rust(self, leader_data: dict) -> str | None:
        """Extract leader name from Rust-parsed leader data.

        Handles various name formats:
        - name={ full_names={ key="XXX_CHR_Name" } }
        - name={ full_names={ key="%LEADER_2%" variables=[...] } }
        - NAME_* format for special characters
        """
        name_block = leader_data.get("name")
        if not isinstance(name_block, dict):
            return None

        # Names are under full_names
        full_names = name_block.get("full_names")
        if not isinstance(full_names, dict):
            return None

        # The name as the installed game shows it; below are guesses from the key.
        shown = stored_name(full_names)
        if shown:
            return shown

        key = full_names.get("key", "")
        if not isinstance(key, str):
            key = ""

        if full_names.get("literal") == "yes" and key.strip():
            return key.strip()

        # Check for direct _CHR_ pattern (e.g., "HUMAN1_CHR_Miriam")
        if "_CHR_" in key:
            return key.split("_CHR_")[-1].replace("_", " ").strip() or None

        # Check for NAME_ pattern (special characters like NAME_Skrand_Sharpbeak)
        if key.startswith("NAME_"):
            return key[5:].replace("_", " ").strip() or None

        # Check variables for first name (key="1") and surname (key="2")
        variables = full_names.get("variables", [])
        if isinstance(variables, list):
            parts_by_key: dict[str, str] = {}
            for var in variables:
                if not isinstance(var, dict):
                    continue
                var_key = str(var.get("key", ""))
                if var_key in ("1", "2"):
                    cleaned = self._clean_leader_name_part(var.get("value"))
                    if cleaned:
                        parts_by_key[var_key] = cleaned
            ordered = [parts_by_key[k] for k in ("1", "2") if k in parts_by_key]
            if ordered:
                return " ".join(ordered)

        return None
