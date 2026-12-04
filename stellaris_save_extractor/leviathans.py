from __future__ import annotations

import contextlib
import logging

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session

from .game_vocabulary import LEVIATHAN_COUNTRY_TYPES
from .save_values import text

logger = logging.getLogger(__name__)


class LeviathansMixin:
    """Extractors for Leviathans, Guardians, and space creatures."""

    # Known leviathan/guardian display names (spoiler reward strings intentionally omitted)
    LEVIATHAN_INFO = {
        "tiyanki": {
            "name": "Tiyanki (Space Whales)",
            "threat": "Low (passive unless attacked)",
        },
        "crystal": {
            "name": "Crystalline Entities",
            "threat": "Medium (territorial)",
        },
        "amoeba": {
            "name": "Space Amoeba",
            "threat": "Low-Medium",
        },
        "cloud": {
            "name": "Void Cloud",
            "threat": "Medium",
        },
        "drone": {
            "name": "Mining Drones",
            "threat": "Low-Medium",
        },
        "ether_drake": {
            "name": "Ether Drake",
            "threat": "Very High",
        },
        "dimensional_horror": {
            "name": "Dimensional Horror",
            "threat": "Very High",
        },
        "automated_dreadnought": {
            "name": "Automated Dreadnought",
            "threat": "Very High",
        },
        "stellarite": {
            "name": "Stellarite Devourer",
            "threat": "Very High",
        },
        "enigmatic_fortress": {
            "name": "Enigmatic Fortress",
            "threat": "High",
        },
        "voidspawn": {
            "name": "Voidspawn",
            "threat": "Very High",
        },
        "wraith": {
            "name": "Spectral Wraith",
            "threat": "High",
        },
        "asteroid_hive": {"name": "Asteroid Hive"},
        "infinity_machine": {"name": "Infinity Machine"},
        "scavenger_bot": {"name": "Scavenger Bot"},
        "tiyanki_matriarch": {"name": "Tiyanki Matriarch"},
        "toxic_god": {"name": "Toxic God"},
        "voidworms": {"name": "Voidworms"},
        "cutholoids": {"name": "Cutholoids"},
    }

    def get_leviathans(self, *, include_unvisited: bool = False) -> dict:
        """Get the guardians and space fauna visible to the player.

        Each kind has its own country type in the game. One that still has fleets
        is alive; one whose country remains with no fleets has been wiped out.
        When visibility/contact data is available in the save, living creatures
        the player has neither contacted nor seen in a visited system are hidden
        to avoid spoiling undiscovered systems. A wiped-out kind leaves no
        contact or fleet location behind, so it is reported unless its recorded
        home system is one the player has never visited.

        Returns:
            Dict with:
              - leviathans: One entry per kind, with status and fleet count
              - total_count: Number of kinds present
              - defeated_count: Kinds with no fleets left
              - alive_count: Kinds that still have fleets
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_leviathans")

        visited_systems = None if include_unvisited else self._get_player_visited_systems()
        contacted_ids = None if include_unvisited else self._get_contacted_country_ids()
        gate_visibility = not include_unvisited and (
            visited_systems is not None or contacted_ids is not None
        )

        # Gather candidate guardian countries and their owned fleet IDs.
        candidates: list[tuple[str, str, dict, list[str]]] = []
        fleet_ids_to_check: list[str] = []
        for cid, country in self._get_countries_cached().items():
            if not isinstance(country, dict):
                continue
            kind = LEVIATHAN_COUNTRY_TYPES.get(
                text(country.get("country_type")) or text(country.get("type"))
            )
            if not kind:
                continue
            owned_fids = self._get_owned_fleet_ids_from_entry(country)
            candidates.append((str(cid), kind, country, owned_fids))
            if gate_visibility and visited_systems is not None:
                fleet_ids_to_check.extend(owned_fids)

        fleet_systems: dict[str, str] = {}
        if gate_visibility and visited_systems is not None and fleet_ids_to_check:
            unique_fids = list(dict.fromkeys(fleet_ids_to_check))
            for row in session.get_entries(
                "fleet", unique_fids, fields=["movement_manager", "combat"]
            ):
                fid = row.get("_key")
                fdata = row.get("_value") if "_value" in row else row
                if fid is not None and isinstance(fdata, dict):
                    sys_id = self._fleet_system_id(fdata)
                    if sys_id is not None:
                        fleet_systems[str(fid)] = sys_id

        fleets: dict[str, int] = {}
        for cid, kind, country, owned_fids in candidates:
            if gate_visibility:
                is_contacted = False
                if contacted_ids is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        is_contacted = int(cid) in contacted_ids
                is_visited = False
                start_sys = country.get("starting_system")
                if str(start_sys) == "4294967295":
                    start_sys = None
                if visited_systems is not None:
                    if any(fleet_systems.get(fid) in visited_systems for fid in owned_fids):
                        is_visited = True
                    elif start_sys is not None and str(start_sys) in visited_systems:
                        # Country capital/starting system, if recorded
                        is_visited = True
                if not is_contacted and not is_visited:
                    if owned_fids:
                        # A living creature the player has not met or seen.
                        continue
                    # A wiped-out kind has no fleets left to locate and its
                    # relations with the player are gone, so the save keeps no
                    # trace of the encounter. Report it unless the save records a
                    # home system the player has never been to.
                    if visited_systems is not None and start_sys is not None:
                        continue

            fleets[kind] = fleets.get(kind, 0) + len(owned_fids)

        detected = []
        for kind in sorted(fleets):
            info = self.LEVIATHAN_INFO.get(kind, {})
            entry = {
                "type": kind,
                "name": info.get("name", kind.replace("_", " ").title()),
                "status": "alive" if fleets[kind] else "defeated",
                "fleets": fleets[kind],
            }
            if "threat" in info:
                entry["threat"] = info["threat"]
            detected.append(entry)

        return {
            "leviathans": detected,
            "total_count": len(detected),
            "defeated_count": sum(1 for item in detected if item["status"] == "defeated"),
            "alive_count": sum(1 for item in detected if item["status"] == "alive"),
        }
