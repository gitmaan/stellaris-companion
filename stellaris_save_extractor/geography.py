from __future__ import annotations

import contextlib
import logging
import math
from typing import Any

from .save_values import is_yes, repeated

logger = logging.getLogger(__name__)

# Shown for a bordering empire the player has not contacted when the save holds
# no pre-contact placeholder name for it.
UNKNOWN_EMPIRE_NAME = "Unknown Empire"


class GeographyMixin:
    """Strategic geography: border neighbors, chokepoints, empire centroid."""

    SENTINEL = 4294967295

    def _get_system_owner_map(self) -> dict[str, int]:
        """Return cached system_id -> owner country_id mapping.

        Builds the map on first call via the starbase ownership chain,
        then caches for reuse by geography, starbase defenses, etc.
        """
        if self._system_owner_map_cache is not None:
            return self._system_owner_map_cache
        self._system_owner_map_cache = self._build_system_owner_map(
            self._get_galactic_objects_cached()
        )
        return self._system_owner_map_cache

    def _build_system_owner_map(self, galactic_objects: dict[str, dict]) -> dict[str, int]:
        """Build system_id -> owner country_id mapping via starbase ownership chain.

        Ownership chain: system -> starbase (via galactic_object.starbases) ->
        station ship_id (via starbase_mgr) -> fleet_id (via ships) -> country_id
        (via country.fleets_manager.owned_fleets).
        """
        from stellaris_companion.rust_bridge import _get_active_session

        owner_map: dict[str, int] = {}

        session = _get_active_session()
        if not session:
            return owner_map

        # Step 1: fleet_id -> country_id from cached countries
        fleet_to_country: dict[str, int] = {}
        for cid, cdata in self._get_countries_cached().items():
            fm = cdata.get("fleets_manager", {})
            if not isinstance(fm, dict):
                continue
            owned_fleets = fm.get("owned_fleets", [])
            if not isinstance(owned_fleets, list):
                continue
            for entry in owned_fleets:
                if isinstance(entry, dict):
                    fid = entry.get("fleet")
                    if fid is not None:
                        fleet_to_country[str(fid)] = int(cid)

        # Step 2: starbase -> station ship_id from cached starbase_mgr
        starbases = self._get_starbase_mgr_cached()
        starbase_stations: dict[str, str] = {}  # sb_id -> station ship_id
        for sb_id, sb_data in starbases.items():
            if isinstance(sb_data, dict):
                station = sb_data.get("station")
                if station is not None:
                    starbase_stations[sb_id] = str(station)

        # Step 3: batch lookup station ships -> fleet_id
        all_ship_ids = list(set(starbase_stations.values()))
        ship_to_fleet: dict[str, str] = {}
        if all_ship_ids:
            ship_entries = session.get_entries("ships", all_ship_ids)
            for entry in ship_entries:
                ship_id = entry.get("_key", "")
                ship_data = entry.get("_value")
                if isinstance(ship_data, dict):
                    fleet_id = ship_data.get("fleet")
                    if fleet_id is not None:
                        ship_to_fleet[str(ship_id)] = str(fleet_id)

        # Step 4: system -> starbase -> station -> fleet -> country
        for sys_id, sys_data in galactic_objects.items():
            sbs = sys_data.get("starbases", [])
            if isinstance(sbs, list):
                sb_ids = [str(sb) for sb in sbs]
            elif sbs and str(sbs) != str(self.SENTINEL):
                sb_ids = [str(sbs)]
            else:
                continue

            for sb_id in sb_ids:
                ship_id = starbase_stations.get(sb_id)
                if ship_id:
                    fleet_id = ship_to_fleet.get(ship_id)
                    if fleet_id:
                        country_id = fleet_to_country.get(fleet_id)
                        if country_id is not None:
                            owner_map[sys_id] = country_id
                            break

        return owner_map

    def get_strategic_geography(self) -> dict[str, Any]:
        """Compute spatial intelligence from galactic_object data.

        Returns:
            Dict with:
            - border_neighbors: list of {empire_name, empire_id, direction,
              shared_border_systems, is_friendly, has_contact, relationship}
              where ``relationship`` is one of ``"friendly"``, ``"neutral"``,
              ``"hostile"``, or ``"uncontacted"``
            - chokepoints: list of {system_name, system_id, friendly_connections,
              neighbor_empires, enemy_neighbors?, hostile_neighbors?,
              neutral_neighbors?, allied_neighbors?} where ``enemy_neighbors``
              contains hostile and uncontacted borders, ``hostile_neighbors``
              contains confirmed hostile borders only, ``neutral_neighbors``
              contains contacted non-hostile/non-friendly borders, and
              ``allied_neighbors`` contains friendly borders
            - empire_centroid: {x, y} or None
            - total_player_systems: int

        An empire the player borders but has not established communications with
        is still listed (its border is on the player's map), but under the
        placeholder name the game shows before contact (e.g. "Upsilon Aliens"),
        or "Unknown Empire", with ``has_contact: False``.
        """
        result: dict[str, Any] = {
            "border_neighbors": [],
            "chokepoints": [],
            "empire_centroid": None,
            "total_player_systems": 0,
        }

        try:
            player_id = self.get_player_empire_id()
        except Exception:
            return result

        country_names = self._get_country_names_map()
        galactic_objects = self._get_galactic_objects_cached()

        if not galactic_objects:
            return result

        # Build ownership via starbase chain (system -> starbase -> ship -> fleet -> country)
        owner_map = self._get_system_owner_map()

        # Build coords, adjacency, and identify player systems
        coords: dict[str, tuple[float, float]] = {}
        adjacency: dict[str, list[str]] = {}  # system_id -> list of neighbor system_ids
        player_systems: list[str] = []

        for sys_id, sys_data in galactic_objects.items():
            # Coordinates
            coordinate = sys_data.get("coordinate")
            if isinstance(coordinate, dict):
                x = coordinate.get("x")
                y = coordinate.get("y")
                if x is not None and y is not None:
                    try:
                        coords[sys_id] = (float(x), float(y))
                    except (ValueError, TypeError):
                        pass

            if owner_map.get(sys_id) == player_id:
                player_systems.append(sys_id)

            # Hyperlane adjacency
            hyperlane = sys_data.get("hyperlane", [])
            if isinstance(hyperlane, dict):
                hyperlane = list(hyperlane.values())
            if not isinstance(hyperlane, list):
                hyperlane = []

            neighbors: list[str] = []
            for lane in hyperlane:
                if isinstance(lane, dict):
                    target = lane.get("to")
                    if target is not None and str(target) != str(self.SENTINEL):
                        neighbors.append(str(target))
            adjacency[sys_id] = neighbors

        result["total_player_systems"] = len(player_systems)

        if not player_systems:
            return result

        # Compute centroid
        centroid_x, centroid_y = self._compute_centroid(player_systems, coords)
        if centroid_x is not None:
            result["empire_centroid"] = {"x": round(centroid_x, 1), "y": round(centroid_y, 1)}

        # Determine contacted empires (spoiler gate), allied/subject empires,
        # and actively hostile empires (wars, mutual/incoming rivalries, hostile stance).
        contacted_ids = self._get_contacted_country_ids()
        friendly_ids = self._get_friendly_empire_ids(player_id)
        war_opponent_ids, rival_hostile_ids = self._get_hostile_empire_ids(player_id)
        hostile_ids = war_opponent_ids | rival_hostile_ids
        precontact_names: dict[int, str] | None = None

        def is_contacted(empire_id: int) -> bool:
            return contacted_ids is None or empire_id in contacted_ids

        def classify_relationship(empire_id: int) -> str:
            # Active war overrides prior agreements (e.g. a rebellious subject).
            if empire_id in war_opponent_ids:
                return "hostile" if is_contacted(empire_id) else "uncontacted"
            if empire_id in friendly_ids:
                return "friendly"
            if not is_contacted(empire_id):
                return "uncontacted"
            if empire_id in hostile_ids:
                return "hostile"
            return "neutral"

        def display_name(empire_id: int) -> str:
            # Uncontacted empires keep the game's pre-contact placeholder name so
            # their real name and identity are not spoiled.
            nonlocal precontact_names
            if is_contacted(empire_id):
                return country_names.get(empire_id, f"Empire #{empire_id}")
            if precontact_names is None:
                precontact_names = self._get_precontact_names(player_id)
            return precontact_names.get(empire_id, UNKNOWN_EMPIRE_NAME)

        # Border neighbors: non-player empires sharing a hyperlane border
        border_counts: dict[int, int] = {}  # empire_id -> shared border systems

        for sys_id in player_systems:
            for neighbor_id in adjacency.get(sys_id, []):
                neighbor_owner = owner_map.get(neighbor_id)
                if neighbor_owner is None or neighbor_owner == player_id:
                    continue
                border_counts[neighbor_owner] = border_counts.get(neighbor_owner, 0) + 1

        border_neighbors: list[dict[str, Any]] = []
        for empire_id, shared_count in sorted(border_counts.items(), key=lambda x: -x[1]):
            empire_name = display_name(empire_id)
            direction = ""
            if centroid_x is not None:
                direction = self._compute_empire_direction(
                    empire_id, owner_map, coords, centroid_x, centroid_y
                )
            relationship = classify_relationship(empire_id)
            border_neighbors.append(
                {
                    "empire_name": empire_name,
                    "empire_id": empire_id,
                    "direction": direction,
                    "shared_border_systems": shared_count,
                    "is_friendly": relationship == "friendly",
                    "has_contact": is_contacted(empire_id),
                    "relationship": relationship,
                }
            )

        result["border_neighbors"] = border_neighbors[:15]

        # Chokepoints: border entry point analysis.
        # Classify neighboring empires by diplomatic relationship so contacted
        # neutral neighbors are never labeled as enemies, while hostile and
        # uncontacted borders remain surfaced in `enemy_neighbors`.
        player_set = set(player_systems)

        # empire_id -> set of player system IDs bordering that empire
        border_entry_points: dict[int, set[str]] = {}
        for sys_id in player_systems:
            for neighbor_id in adjacency.get(sys_id, []):
                neighbor_owner = owner_map.get(neighbor_id)
                if neighbor_owner is None or neighbor_owner == player_id:
                    continue
                border_entry_points.setdefault(neighbor_owner, set()).add(sys_id)

        chokepoint_enemies: dict[str, list[str]] = {}
        chokepoint_hostiles: dict[str, list[str]] = {}
        chokepoint_neutrals: dict[str, list[str]] = {}
        chokepoint_allies: dict[str, list[str]] = {}
        for empire_id, entry_systems in border_entry_points.items():
            if len(entry_systems) > 2:
                continue
            empire_name = display_name(empire_id)
            relationship = classify_relationship(empire_id)
            for sys_id in entry_systems:
                if relationship == "friendly":
                    chokepoint_allies.setdefault(sys_id, []).append(empire_name)
                elif relationship == "neutral":
                    chokepoint_neutrals.setdefault(sys_id, []).append(empire_name)
                elif relationship == "hostile":
                    chokepoint_enemies.setdefault(sys_id, []).append(empire_name)
                    chokepoint_hostiles.setdefault(sys_id, []).append(empire_name)
                else:
                    # Uncontacted border: unknown threat until communications are established.
                    chokepoint_enemies.setdefault(sys_id, []).append(empire_name)

        chokepoint_sys_ids = (
            set(chokepoint_enemies) | set(chokepoint_neutrals) | set(chokepoint_allies)
        )
        chokepoints: list[dict[str, Any]] = []
        for sys_id in chokepoint_sys_ids:
            enemy_names = chokepoint_enemies.get(sys_id, [])
            hostile_names = chokepoint_hostiles.get(sys_id, [])
            neutral_names = chokepoint_neutrals.get(sys_id, [])
            ally_names = chokepoint_allies.get(sys_id, [])
            name = self._resolve_system_name(int(sys_id))
            friendly_connections = sum(1 for n in adjacency.get(sys_id, []) if n in player_set)
            entry: dict[str, Any] = {
                "system_name": name or f"System #{sys_id}",
                "system_id": int(sys_id),
                "friendly_connections": friendly_connections,
                "neighbor_empires": [*enemy_names, *neutral_names, *ally_names],
            }
            if enemy_names:
                entry["enemy_neighbors"] = enemy_names
            if hostile_names:
                entry["hostile_neighbors"] = hostile_names
            if neutral_names:
                entry["neutral_neighbors"] = neutral_names
            if ally_names:
                entry["allied_neighbors"] = ally_names
            chokepoints.append(entry)

        # Prioritize chokepoints facing hostile/uncontacted neighbors, then neutral,
        # then fewest friendly connections.
        chokepoints.sort(
            key=lambda c: (
                not c.get("enemy_neighbors"),
                not c.get("neutral_neighbors"),
                c["friendly_connections"],
                c["system_id"],
            )
        )
        result["chokepoints"] = chokepoints[:10]

        return result

    def _get_precontact_names(self, player_id: int) -> dict[int, str]:
        """Map uncontacted country IDs to the placeholder name the game shows.

        Before communications are established the player's relation entry for an
        empire carries ``pre_communications_name`` (e.g. "Upsilon Aliens").
        """
        names: dict[int, str] = {}
        player_country = self._get_player_country_entry(player_id)
        rm = player_country.get("relations_manager") if isinstance(player_country, dict) else None
        if not isinstance(rm, dict):
            return names
        for rel in repeated(rm.get("relation")):
            if not isinstance(rel, dict) or str(rel.get("owner")) != str(player_id):
                continue
            block = rel.get("pre_communications_name")
            if block is None:
                continue
            try:
                cid = int(rel["country"])
            except (KeyError, ValueError, TypeError):
                continue
            name = self.resolve_name(block, default="", context="country").display
            if name:
                names[cid] = name
        return names

    def _get_friendly_empire_ids(self, player_id: int) -> set[int]:
        """Return country IDs of allies, federation members, defensive pact partners,
        and subjects/overlords so they are not mislabeled as enemy neighbors."""
        friendly: set[int] = set()
        player_country = self._get_player_country_entry(player_id)
        if not isinstance(player_country, dict):
            return friendly

        # Allies and defensive pact partners from relations_manager
        rm = player_country.get("relations_manager")
        if isinstance(rm, dict):
            for rel in repeated(rm.get("relation")):
                if not isinstance(rel, dict) or str(rel.get("owner")) != str(player_id):
                    continue
                if is_yes(rel.get("alliance")) or is_yes(rel.get("defensive_pact")):
                    with contextlib.suppress(KeyError, ValueError, TypeError):
                        friendly.add(int(rel["country"]))

        # Same federation members
        fed_val = player_country.get("federation")
        if fed_val not in (None, "4294967295", 4294967295):
            for cid, cdata in self._get_countries_cached().items():
                if isinstance(cdata, dict) and str(cdata.get("federation")) == str(fed_val):
                    with contextlib.suppress(ValueError, TypeError):
                        cid_int = int(cid)
                        if cid_int != player_id:
                            friendly.add(cid_int)

        # Subjects and overlords from agreements section
        agreements_data = self._extract_sections_if_session(["agreements"])
        if agreements_data:
            with contextlib.suppress(Exception):
                agreements_root = agreements_data.get("agreements")
                inner = (
                    agreements_root.get("agreements") if isinstance(agreements_root, dict) else None
                )
                if isinstance(inner, dict):
                    for adata in inner.values():
                        if not isinstance(adata, dict):
                            continue
                        try:
                            owner_id = int(adata["owner"])
                            target_id = int(adata["target"])
                        except (KeyError, ValueError, TypeError):
                            continue
                        if owner_id == player_id and target_id != 4294967295:
                            friendly.add(target_id)
                        elif target_id == player_id and owner_id != 4294967295:
                            friendly.add(owner_id)

        return friendly

    def _get_hostile_empire_ids(self, player_id: int) -> tuple[set[int], set[int]]:
        """Return ``(war_opponents, rivals_or_hostile)`` country ID sets.

        Checks active wars (war opponents always override prior subject/treaty links),
        player-declared rivalries/hostile flags, and incoming rivalries declared by
        other countries against the player.
        """
        war_opponents: set[int] = set()
        rivals_or_hostile: set[int] = set()
        player_str = str(player_id)

        player_country = self._get_player_country_entry(player_id)
        if isinstance(player_country, dict):
            rm = player_country.get("relations_manager")
            if isinstance(rm, dict):
                for rel in repeated(rm.get("relation")):
                    if not isinstance(rel, dict) or str(rel.get("owner")) != player_str:
                        continue
                    if is_yes(rel.get("is_rival")) or is_yes(rel.get("hostile")):
                        with contextlib.suppress(KeyError, ValueError, TypeError):
                            rivals_or_hostile.add(int(rel["country"]))

        # Incoming rivalries: another empire rivaling the player is also hostile.
        for cid_raw, cdata in self._get_countries_cached().items():
            if not isinstance(cdata, dict) or str(cid_raw) == player_str:
                continue
            rm = cdata.get("relations_manager")
            if not isinstance(rm, dict):
                continue
            for rel in repeated(rm.get("relation")):
                if not isinstance(rel, dict) or str(rel.get("country")) != player_str:
                    continue
                if is_yes(rel.get("is_rival")) or is_yes(rel.get("hostile")):
                    with contextlib.suppress(ValueError, TypeError):
                        rivals_or_hostile.add(int(cid_raw))
                    break

        # Active war opponents from the war section when a Rust session is active.
        iter_fn = getattr(self, "_iter_section_if_session", None)
        if callable(iter_fn):
            try:
                for _, war in iter_fn("war"):
                    if not isinstance(war, dict):
                        continue
                    attackers: set[str] = set()
                    defenders: set[str] = set()
                    for side_key, bucket in (("attackers", attackers), ("defenders", defenders)):
                        raw_side = war.get(side_key, [])
                        if not isinstance(raw_side, list):
                            raw_side = [raw_side] if raw_side else []
                        for participant in raw_side:
                            if (
                                isinstance(participant, dict)
                                and participant.get("country") is not None
                            ):
                                bucket.add(str(participant["country"]))
                    if player_str in attackers:
                        for cid in defenders:
                            with contextlib.suppress(ValueError, TypeError):
                                war_opponents.add(int(cid))
                    elif player_str in defenders:
                        for cid in attackers:
                            with contextlib.suppress(ValueError, TypeError):
                                war_opponents.add(int(cid))
            except Exception as exc:
                logger.warning("Failed to scan active wars for hostile borders: %s", exc)

        war_opponents.discard(player_id)
        rivals_or_hostile.discard(player_id)
        return war_opponents, rivals_or_hostile

    def _resolve_system_name(self, system_id: int) -> str | None:
        """Resolve galactic_object ID to a display name."""
        galactic_objects = self._get_galactic_objects_cached()
        sys_data = galactic_objects.get(str(system_id))
        if not isinstance(sys_data, dict):
            return None

        name_block = sys_data.get("name")
        if name_block is None:
            return None

        return self.resolve_name(
            name_block, default=f"System #{system_id}", context="generic"
        ).display

    def _angle_to_compass(self, dx: float, dy: float) -> str:
        """Convert delta-x, delta-y to 8-point compass direction.

        Stellaris galaxy map: positive-x = west, negative-x = east,
        positive-y = south, negative-y = north.  Negate both axes to
        convert to standard compass orientation.
        """
        angle = math.atan2(-dy, -dx)  # negate both: +x=west, +y=south in Stellaris
        degrees = math.degrees(angle) % 360

        # 8-point compass: each sector is 45 degrees, offset by 22.5
        directions = [
            "east",
            "northeast",
            "north",
            "northwest",
            "west",
            "southwest",
            "south",
            "southeast",
        ]
        index = int((degrees + 22.5) / 45) % 8
        return directions[index]

    def _compute_centroid(
        self, system_ids: list[str], coords: dict[str, tuple[float, float]]
    ) -> tuple[float | None, float | None]:
        """Compute average position of given systems."""
        xs, ys = [], []
        for sid in system_ids:
            if sid in coords:
                xs.append(coords[sid][0])
                ys.append(coords[sid][1])
        if not xs:
            return None, None
        return sum(xs) / len(xs), sum(ys) / len(ys)

    def _compute_empire_direction(
        self,
        empire_id: int,
        owner_map: dict[str, int],
        coords: dict[str, tuple[float, float]],
        centroid_x: float,
        centroid_y: float,
    ) -> str:
        """Compute compass direction from player centroid to another empire's centroid."""
        empire_systems = [sid for sid, owner in owner_map.items() if owner == empire_id]
        ex, ey = self._compute_centroid(empire_systems, coords)
        if ex is None:
            return ""
        return self._angle_to_compass(ex - centroid_x, ey - centroid_y)
