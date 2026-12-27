from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections import defaultdict

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session
from stellaris_save_extractor.save_values import (
    agreement_in_force,
    ethics_of,
    one,
    repeated,
    text,
)

logger = logging.getLogger(__name__)

_player_override_tls = threading.local()


@contextlib.contextmanager
def player_override(*, country_id: int | str | None = None, player_name: str | None = None):
    """Thread-local override for player selection without mutating ``os.environ``."""
    prev = getattr(_player_override_tls, "override", None)
    parsed_id: int | None = None
    if country_id is not None and str(country_id).strip():
        try:
            parsed_id = int(str(country_id).strip())
        except ValueError:
            logger.warning("Ignoring invalid player_override country_id=%r", country_id)
    cleaned_name = (
        player_name.strip() if isinstance(player_name, str) and player_name.strip() else None
    )
    _player_override_tls.override = (parsed_id, cleaned_name)
    try:
        yield
    finally:
        if prev is None:
            with contextlib.suppress(AttributeError):
                delattr(_player_override_tls, "override")
        else:
            _player_override_tls.override = prev


def _normalize_player_entries(player_list) -> list[dict]:
    """Normalize a save's ``player`` block into ``[{"country": int, "name": str}]``.

    Stellaris stores one entry per human player. Multiplayer saves have several;
    single-player saves have exactly one. Country IDs come through as strings and
    the block may occasionally be surfaced as an index-keyed dict, so both shapes
    are handled. Malformed entries (missing/non-numeric country) are skipped.
    """
    if isinstance(player_list, dict):
        player_list = list(player_list.values())
    if not isinstance(player_list, list):
        return []

    entries: list[dict] = []
    for item in player_list:
        if not isinstance(item, dict):
            continue
        raw_country = item.get("country")
        if raw_country is None:
            continue
        try:
            country_id = int(raw_country)
        except (ValueError, TypeError):
            continue
        name = item.get("name")
        entries.append({"country": country_id, "name": name if isinstance(name, str) else ""})
    return entries


def _select_player_country_id(
    entries: list[dict],
    *,
    override_country_id: int | None = None,
    override_name: str | None = None,
) -> tuple[int, dict]:
    """Choose the player's country ID from the normalized ``player`` entries.

    Priority (per the multiplayer selection fix):
      1. A single entry (single-player) -> that entry, no warning.
      2. Explicit ``override_country_id`` (from backend config).
      3. Explicit ``override_name`` matched against the players' names
         (case/whitespace-insensitive).
      4. Fallback to the first entry (legacy behavior) -- the caller logs a
         warning listing every candidate so users can set an override.

    Returns ``(country_id, info)`` where ``info["method"]`` is one of
    ``country_id_override``, ``name_override``, ``single``, ``first_fallback``,
    or ``empty``, and ``info["candidates"]`` holds the normalized entries.
    """
    info: dict = {"method": "empty", "candidates": entries}

    if not entries:
        return 0, info

    # An override picks between the players of a multiplayer save. With one player it would
    # show another empire, so it only applies when it names that player.
    if len(entries) == 1:
        info["method"] = "single"
        return entries[0]["country"], info

    if override_country_id is not None:
        info["method"] = "country_id_override"
        info["matched"] = any(e["country"] == override_country_id for e in entries)
        return override_country_id, info

    if override_name:
        target = override_name.strip().casefold()
        for entry in entries:
            if entry["name"].strip().casefold() == target:
                info["method"] = "name_override"
                return entry["country"], info
        # No match -> record it so the caller can warn, then fall through.
        info["override_name_unmatched"] = override_name

    info["method"] = "first_fallback"
    return entries[0]["country"], info


def _get_player_override() -> tuple[int | None, str | None]:
    """Read the player-empire override from thread-local scope or environment vars.

    ``STELLARIS_PLAYER_COUNTRY_ID`` selects by country ID; ``STELLARIS_PLAYER_NAME``
    selects by the local player's name. Both are optional and only matter for
    multiplayer saves.
    """
    tls_override = getattr(_player_override_tls, "override", None)
    if tls_override is not None:
        tls_id, tls_name = tls_override
        if tls_id is not None or tls_name is not None:
            return tls_id, tls_name

    country_id: int | None = None
    raw_id = os.environ.get("STELLARIS_PLAYER_COUNTRY_ID")
    if raw_id and raw_id.strip():
        try:
            country_id = int(raw_id.strip())
        except ValueError:
            logger.warning(
                "Ignoring invalid STELLARIS_PLAYER_COUNTRY_ID=%r (expected an integer)",
                raw_id,
            )

    name = os.environ.get("STELLARIS_PLAYER_NAME")
    if name is not None:
        name = name.strip() or None
    return country_id, name


_BASE_NAVAL_CAP = 50.0

# What the player gets. The bonuses from Captain upwards go to AI empires only.
_NAVAL_CAP_DIFFICULTY_MULTS = {
    "civilian": 1.0,
    "cadet": 0.5,
}

_NAVAL_CAP_TECH_ADDS = {
    "tech_doctrine_navy_size_1": 25.0,
    "tech_doctrine_navy_size_2": 50.0,
    "tech_doctrine_navy_size_3": 75.0,
    "tech_doctrine_navy_size_4": 100.0,
}
_NAVAL_CAP_REPEATABLE_ADD = 20.0

_NAVAL_CAP_TRADITION_ADDS = {
    "tr_supremacy_adopt": 20.0,
}
_NAVAL_CAP_TRADITION_MULTS = {
    "tr_supremacy_fleet_logistical_corps": 0.20,
    "tr_supremacy_fleet_logistical_corps_machine": 0.20,
}

_NAVAL_CAP_ASCENSION_PERK_ADDS = {
    "ap_galactic_force_projection": 150.0,
}

_NAVAL_CAP_POLICY_MULTS = {
    "diplo_stance_belligerent": 0.10,
    "diplo_stance_supremacist": 0.20,
}

_NAVAL_CAP_EDICT_MULTS = {
    "masters_writings_war": 0.10,
    "grand_fleet": 0.20,
    "cybernetic_creed_war_edict": 0.10,
    "nanotech_naval_augmentation": 0.25,
}

_NAVAL_CAP_CIVIC_MULTS = {
    "citizen_service": 0.15,
    "naval_contractors": 0.15,
    "fanatic_purifiers": 0.33,
    "hive_subspace_ephapse": 0.15,
    "hive_devouring_swarm": 0.33,
    "machine_terminator": 0.33,
    "scorched_earth": 0.50,
    "hive_scorched_earth": 0.50,
    "diadochi": 0.15,
}

_NAVAL_CAP_ETHIC_MULTS = {
    "ethic_absolute_militarist": 0.10,
}

# Their effect depends on the tier or on how many jobs are worked, so the limit is only
# an estimate while one of these is active.
_NAVAL_CAP_VARIABLE_EDICTS = {"peaceful_prosperity"}
_NAVAL_CAP_VARIABLE_TENETS = {
    "tenet_chain_of_command",
    "tenet_life_reverence",
    "tenet_readiness",
}

_NAVAL_CAP_MEGASTRUCTURE_ADDS = {
    "strategic_coordination_center_1": 200.0,
    "strategic_coordination_center_2": 200.0,
    "strategic_coordination_center_3": 300.0,
    "strategic_coordination_center_restored": 300.0,
    "galactic_crucible_1": 150.0,
    "galactic_crucible_2": 225.0,
    "galactic_crucible_3": 300.0,
    "galactic_crucible_4": 375.0,
    "crisis_sphere_0": 200.0,
    "crisis_sphere_1": 300.0,
    "crisis_sphere_2": 400.0,
    "crisis_sphere_3": 500.0,
    "shroud_seal": 10.0,
}

_NAVAL_CAP_FEDERATION_PERK_ADDS = {
    "neutral": 20.0,
}

_NAVAL_CAP_SUBJECT_TERM_MULTS = {
    "naval_cap_satrapy": -0.30,
}

# Per 100 workforce, as the game's job files count it. The Knight Commander is one pop.
_NAVAL_CAP_JOB_BASE_ADDS = {
    "soldier": 4.0,
    "battle_thrall": 4.0,
    "warrior_drone": 4.0,
    "duelist": 2.0,
    "knight": 4.0,
    "knight_commander": 600.0,
}
# Ground Defense Planning adds one more for these.
_NAVAL_CAP_SOLDIER_JOBS = {"soldier", "battle_thrall", "warrior_drone", "knight"}

_NAVAL_CAP_LEADER_TRAIT_HINTS = {
    "leader_trait_armada_logistician",
    "leader_trait_armada_logistician_2",
    "leader_trait_fleet_organizer",
    "leader_trait_fleet_organizer_2",
    "leader_trait_crew_trainer",
    "leader_trait_crew_trainer_2",
    "leader_trait_shroudshaper",
    "leader_trait_has_backup_clone",
    "leader_trait_legendary_military_knowledge",
    "leader_trait_legendary_military_knowledge_2",
    "leader_trait_legendary_military_knowledge_3",
    "leader_trait_legendary_hoplofobia",
    "leader_trait_bellicose",
    "leader_trait_academia_recruiter",
}

_NAVAL_CAP_TIMED_MODIFIER_HINTS = {
    "resolution_sanctions_military",
    "resolution_mutualdefense",
    "resolution_defenseprivatization",
    "resolution_commerce_leveraged_privateering",
    "resolution_commerce_holistic_asset_coordination",
    "resolution_rulesofwar_demobilization_initiative",
    "resolution_custodian_galactic_mobilization",
    "resolution_custodian_gdf_3",
    "agenda_we_come_in_peace",
    "agenda_military_buildup_nomads",
    "covenant_end_of_the_cycle",
    "community_champion",
    "cybernetic_creed_war_robot_points_modifier",
    "cybercreed_tithe_navy",
    "synth_queen_war_preparations",
    "synth_queen_advanced_war_preparations",
    "galatron_naval_cap",
    "primal_calling_assimilate_modifier",
    "sweet_tooth_blockade",
    "limit_of_the_cradle",
    "mercenary_enclave_logistic_help",
    "champs_of_empire_mil_effect",
    "refurbishment_fleet_capacity",
}


class PlayerMixin:
    """Domain methods extracted from the original SaveExtractor."""

    def _get_player_entries(self) -> list[dict]:
        """Return the normalized ``player`` block, cached per extraction.

        Requires Rust session mode to be active.
        """
        cached = getattr(self, "_player_entries_cache", None)
        if cached is not None:
            return cached

        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        data = session.extract_sections(["player"])
        entries = _normalize_player_entries(data.get("player", []))
        self._player_entries_cache = entries
        return entries

    def is_multiplayer_save(self) -> bool:
        """True when the save records more than one human player."""
        return len(self._get_player_entries()) > 1

    def get_player_empire_id(self) -> int:
        """Get the player's country ID.

        For multiplayer saves the ``player`` block lists every human player; the
        old logic always took the first entry (usually the host), so the wrong
        empire was analyzed. Selection now honors an explicit backend override
        (``STELLARIS_PLAYER_COUNTRY_ID`` / ``STELLARIS_PLAYER_NAME``), then falls
        back to the first entry with a warning. Single-player saves (one entry)
        are unaffected. The result is cached per extraction.

        Requires Rust session mode to be active.

        Returns:
            Player country ID (usually 0)

        Raises:
            ParserError: If no Rust session is active
        """
        cached = getattr(self, "_player_empire_id_cache", None)
        if cached is not None:
            return cached

        entries = self._get_player_entries()
        override_country_id, override_name = _get_player_override()
        country_id, info = _select_player_country_id(
            entries,
            override_country_id=override_country_id,
            override_name=override_name,
        )
        self._log_player_selection(country_id, info)
        self._player_empire_id_cache = country_id
        return country_id

    def _log_player_selection(self, country_id: int, info: dict) -> None:
        """Emit a helpful log line describing which player empire was chosen."""
        method = info.get("method")
        if method in (None, "empty", "single"):
            return

        if info.get("override_name_unmatched"):
            logger.warning(
                "STELLARIS_PLAYER_NAME=%r did not match any player in this save; "
                "falling back to country %s. Players: %s",
                info["override_name_unmatched"],
                country_id,
                self._describe_player_candidates(info.get("candidates", [])),
            )
            return

        if method == "first_fallback":
            logger.warning(
                "Multiplayer save: %d player empires found and no player override "
                "configured; defaulting to the first entry (country %s). Set "
                "STELLARIS_PLAYER_NAME or STELLARIS_PLAYER_COUNTRY_ID to pick your "
                "empire. Players: %s",
                len(info.get("candidates", [])),
                country_id,
                self._describe_player_candidates(info.get("candidates", [])),
            )
        elif method in ("name_override", "country_id_override"):
            logger.info("Selected player empire via %s -> country %s.", method, country_id)

    def _describe_player_candidates(self, candidates: list[dict]) -> str:
        """Build a readable 'player -> country (empire name)' listing for logs."""
        parts = []
        for cand in candidates:
            cid = cand.get("country")
            empire = self._resolve_country_empire_name(cid)
            label = f"player '{cand.get('name')}' -> country {cid}"
            if empire:
                label += f" ({empire})"
            parts.append(label)
        return "; ".join(parts)

    def _resolve_country_empire_name(self, country_id) -> str | None:
        """Best-effort resolved empire name for a country ID (used for logging)."""
        session = _get_active_session()
        if not session:
            return None
        with contextlib.suppress(Exception):
            entry = session.get_entry("country", str(country_id))
            if isinstance(entry, dict) and entry.get("name") is not None:
                return (
                    self.resolve_name(entry["name"], default="", context="country").display or None
                )
        return None

    def get_player_empire_name(self) -> str:
        """Resolve the selected player's empire name.

        In multiplayer the ``meta`` header name reflects whoever saved the game
        (often the host), so it can't be trusted as the local player's empire.
        For multiplayer saves the name is resolved from the *selected* country's
        block; single-player saves keep the existing meta-derived name.
        """
        meta_name = self.get_metadata().get("name", "Unknown")
        if not self.is_multiplayer_save():
            return meta_name

        resolved = self._resolve_country_empire_name(self.get_player_empire_id())
        return resolved or meta_name

    def get_player_status(self) -> dict:
        """Get the player's current empire status with clear, unambiguous metrics.

        Requires Rust session mode to be active.

        Returns:
            Dict with empire info, military, economy, and territory data.
            All field names are self-documenting to prevent LLM misinterpretation.

        Note:
            Results are cached per-instance since player status is expensive to compute
            and doesn't change within a single save file analysis.

        Raises:
            ParserError: If no Rust session is active
        """
        # Return cached result if available (expensive computation)
        if self._player_status_cache is not None:
            return self._player_status_cache

        # Rust session required
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = self._get_player_status_rust(session)

        # Cache the result for subsequent calls
        self._player_status_cache = result
        return result

    def _get_player_status_rust(self, session) -> dict:
        """Rust-optimized player status extraction using get_entry.

        Uses get_entry for fast single-entry lookup instead of scanning
        the entire country section with regex.
        """
        player_id = self.get_player_empire_id()

        result = {
            "player_id": player_id,
            "empire_name": self.get_player_empire_name(),
            "date": self.get_metadata().get("date", "Unknown"),
        }

        # Get player country using cached method (0.004s vs 0.45s with regex)
        player_country = self._get_player_country_entry(player_id)

        if player_country and isinstance(player_country, dict):
            # Extract metrics directly from parsed dict
            metrics = [
                "military_power",
                "economy_power",
                "tech_power",
                "victory_rank",
                "fleet_size",
                "empire_size",
            ]
            for key in metrics:
                value = player_country.get(key)
                if value is not None:
                    # Values come as strings from jomini, convert to appropriate type
                    with contextlib.suppress(ValueError, TypeError):
                        result[key] = float(value) if "." in str(value) else int(value)

            # Get OWNED fleets from fleets_manager
            fleets_mgr = player_country.get("fleets_manager", {})
            owned_fleets_data = (
                fleets_mgr.get("owned_fleets", []) if isinstance(fleets_mgr, dict) else []
            )
            owned_fleet_ids = []
            for entry in owned_fleets_data:
                if isinstance(entry, dict):
                    fleet_id = entry.get("fleet")
                    if fleet_id is not None:
                        owned_fleet_ids.append(str(fleet_id))

            owned_set = set(owned_fleet_ids)

            if owned_fleet_ids:
                # Analyze the owned fleets (already uses Rust get_entries)
                fleet_analysis = self._analyze_player_fleets(owned_fleet_ids)
                result["military_fleet_count"] = fleet_analysis["military_fleet_count"]
                result["military_ships"] = fleet_analysis["military_ships"]
                # Keep fleet_count for backwards compatibility
                result["fleet_count"] = fleet_analysis["military_fleet_count"]

                # Get accurate starbase count from starbase_mgr
                starbase_info = self._count_player_starbases(owned_set)
                result["starbase_count"] = starbase_info["total_upgraded"]
                result["outpost_count"] = starbase_info["outposts"]
                result["starbases"] = starbase_info

            # Get controlled planets directly from parsed dict
            controlled_planets = player_country.get("controlled_planets", [])
            if isinstance(controlled_planets, list):
                result["celestial_bodies_in_territory"] = len(controlled_planets)

        # Get colonized planets data (already uses Rust when session active)
        planets_data = self.get_planets()
        colonies = planets_data.get("planets", [])
        summed_pops = sum(p.get("population", 0) for p in colonies)

        # Prefer the empire's authoritative pop count. In 4.x saves the
        # per-colony population from get_planets can resolve against the wrong
        # planet-id space (see _get_player_colony_ids); num_sapient_pops is the
        # game's own figure and matches the in-game Species panel.
        total_pops = summed_pops
        if isinstance(player_country, dict):
            raw_pops = player_country.get("num_sapient_pops")
            if raw_pops is not None:
                with contextlib.suppress(ValueError, TypeError):
                    total_pops = int(float(one(raw_pops)))

        # Separate physical habitats/planets from 4.4 ship-carried colonies.
        ship_colonies = [c for c in colonies if c.get("carrier_type") == "ship"]
        physical_colonies = [c for c in colonies if c.get("carrier_type") != "ship"]
        habitats = [c for c in physical_colonies if c.get("type", "").startswith("habitat")]
        regular_planets = [
            c for c in physical_colonies if not c.get("type", "").startswith("habitat")
        ]

        habitat_pops = sum(p.get("population", 0) for p in habitats)
        planet_pops = sum(p.get("population", 0) for p in regular_planets)
        ship_colony_pops = sum(p.get("population", 0) for p in ship_colonies)

        colony_summary = {
            "total_count": len(colonies),
            "total_population": total_pops,
            "avg_pops_per_colony": (round(total_pops / len(colonies), 1) if colonies else 0),
            "_note": "These are colonized worlds with population, not all celestial bodies",
            # Breakdown by type for more accurate analysis
            "habitats": {
                "count": len(habitats),
                "population": habitat_pops,
                "avg_pops": round(habitat_pops / len(habitats), 1) if habitats else 0,
            },
            "planets": {
                "count": len(regular_planets),
                "population": planet_pops,
                "avg_pops": (
                    round(planet_pops / len(regular_planets), 1) if regular_planets else 0
                ),
            },
        }
        if planets_data.get("schema") == "colony_carrier":
            colony_summary["_note"] = (
                "These are colonies with population, including ship-carried Arkship colonies"
            )
            colony_summary["ship_colonies"] = {
                "count": len(ship_colonies),
                "population": ship_colony_pops,
                "avg_pops": (
                    round(ship_colony_pops / len(ship_colonies), 1) if ship_colonies else 0
                ),
            }
        result["colonies"] = colony_summary

        return result

    def get_empire_identity(self) -> dict:
        """Extract static empire identity for personality generation.

        This extracts ethics, government, civics, origin and species info from the
        player's country block. This data comes from empire creation and
        only changes via government reform or ethics shift events.

        Requires Rust session mode to be active.

        Returns:
            Dictionary with ethics, government, civics, origin, species, and gestalt flags

        Raises:
            ParserError: If no Rust session is active
        """
        result = {
            "ethics": [],
            "government": None,
            "civics": [],
            "authority": None,
            "origin": None,
            "species_class": None,
            "species_name": None,
            "is_gestalt": False,
            "is_machine": False,
            "is_hive_mind": False,
            "empire_name": self.get_player_empire_name(),
        }

        # Rust session required
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if not country or not isinstance(country, dict):
            return result

        # Extract ethics
        result["ethics"] = [e.replace("ethic_", "") for e in ethics_of(country)]

        # Extract government info
        gov = country.get("government", {})
        if isinstance(gov, dict):
            gov_type = text(gov.get("type"))
            if gov_type:
                result["government"] = gov_type.replace("gov_", "")

            authority = text(gov.get("authority"))
            if authority:
                result["authority"] = authority.replace("auth_", "")

            civics = gov.get("civics", [])
            if isinstance(civics, list):
                result["civics"] = [c.replace("civic_", "") for c in civics if isinstance(c, str)]

            origin = gov.get("origin")
            if isinstance(origin, str) and origin:
                result["origin"] = origin.removeprefix("origin_")

        # Check for gestalt
        if "gestalt_consciousness" in result["ethics"]:
            result["is_gestalt"] = True
        if result["authority"] == "machine_intelligence":
            result["is_gestalt"] = True
            result["is_machine"] = True
        elif result["authority"] == "hive_mind":
            result["is_gestalt"] = True
            result["is_hive_mind"] = True

        # Extract founder species
        founder_ref = country.get("founder_species_ref")
        if founder_ref:
            species_names = self._get_species_names()
            result["species_name"] = species_names.get(str(founder_ref))

        return result

    def get_traditions(self) -> dict:
        """Extract picked traditions and summarize progress by tree.

        Requires Rust session mode to be active.

        Returns:
            Dict with:
              - traditions: list[str]
              - by_tree: dict[str, {picked: list[str], adopted: bool, finished: bool}]
              - count: int

        Raises:
            ParserError: If no Rust session is active
        """
        result = {
            "traditions": [],
            "by_tree": {},
            "count": 0,
        }

        # Rust session required (get_player_empire_id raises if no session)
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if not country or not isinstance(country, dict):
            return result

        traditions = country.get("traditions", [])
        if isinstance(traditions, list):
            result["traditions"] = traditions
            result["count"] = len(traditions)

            # Build by_tree summary
            by_tree: dict[str, dict] = {}
            for tradition_id in traditions:
                tree = "unknown"
                if tradition_id.startswith("tr_"):
                    remainder = tradition_id[3:]
                    parts = remainder.split("_", 1)
                    if parts and parts[0]:
                        tree = parts[0]

                entry = by_tree.setdefault(
                    tree, {"picked": [], "adopted": False, "finished": False}
                )
                entry["picked"].append(tradition_id)
                if tradition_id.endswith("_adopt"):
                    entry["adopted"] = True
                if tradition_id.endswith("_finish"):
                    entry["finished"] = True

            result["by_tree"] = by_tree

        return result

    def get_ascension_perks(self) -> dict:
        """Extract picked ascension perks.

        Requires Rust session mode to be active.

        Returns:
            Dict with:
              - ascension_perks: list[str]
              - count: int

        Raises:
            ParserError: If no Rust session is active
        """
        result = {
            "ascension_perks": [],
            "count": 0,
        }

        # Rust session required (get_player_empire_id raises if no session)
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if not country or not isinstance(country, dict):
            return result

        perks = country.get("ascension_perks", [])
        if isinstance(perks, list):
            result["ascension_perks"] = perks
            result["count"] = len(perks)

        return result

    def get_naval_capacity(self) -> dict:
        """Get the player's naval capacity usage plus a conservative cap verdict.

        Stellaris stores current naval usage directly in saves, but the actual
        naval-cap ceiling is derived from many modifiers. This method computes a
        best-effort verdict and marks whether the result is safe to state as fact.

        Requires Rust session mode to be active.
        """
        result = {
            "used": 0,
            "max": None,
            "max_is_unknown": True,
            "fleet_size": 0,
            "starbase_capacity": None,
            "used_starbase_capacity": None,
            "_note": (
                "used is current naval capacity in use, not the empire's naval capacity limit. "
                "Use analysis.confidence and safe_to_claim_* flags before stating whether the empire "
                "is under or over naval cap."
            ),
            "analysis": {
                "confidence": "unknown",
                "formula": "(base + flat_additions) * (1 + multiplier_total)",
                "limit": None,
                "derived_limit": None,
                "status": "unknown",
                "derived_status": None,
                "over_by": None,
                "derived_over_by": None,
                "upkeep_penalty_applies": None,
                "safe_to_claim_limit": False,
                "safe_to_claim_over_cap": False,
                "safe_to_claim_penalty": False,
                "modeled_source_families": [],
                "unresolved_source_families": [],
                "reasons": [],
                "breakdown": {
                    "base": int(_BASE_NAVAL_CAP),
                    "flat_additions": {},
                    "multiplier_additions": {},
                    "flat_additions_total": 0.0,
                    "multiplier_total": 0.0,
                },
            },
        }

        # Rust session required (get_player_empire_id raises if no session)
        player_id = self.get_player_empire_id()
        player_country = self._get_player_country_entry(player_id)

        if not player_country or not isinstance(player_country, dict):
            return result

        # Extract metrics directly from parsed dict (float-safe for Clausewitz numbers)
        used = player_country.get("used_naval_capacity")
        if used is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["used"] = int(float(one(used)))

        fleet_size = player_country.get("fleet_size")
        if fleet_size is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["fleet_size"] = int(float(one(fleet_size)))

        starbase_cap = player_country.get("starbase_capacity")
        if starbase_cap is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["starbase_capacity"] = int(float(one(starbase_cap)))

        # Before 4.0 the game kept the same count as `num_upgraded_starbase`.
        used_starbase = player_country.get(
            "starbase_capacity_used", player_country.get("num_upgraded_starbase")
        )
        if used_starbase is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["used_starbase_capacity"] = int(float(one(used_starbase)))

        try:
            analysis = self._analyze_naval_capacity(
                player_id=player_id,
                player_country=player_country,
                used_capacity=result["used"],
            )
            result["analysis"] = analysis
            if analysis.get("limit") is not None:
                result["max"] = analysis["limit"]
                result["max_is_unknown"] = False
        except Exception as exc:
            logger.warning("Failed to analyze naval capacity limit: %s", exc)

        return result

    def _analyze_naval_capacity(
        self,
        *,
        player_id: int,
        player_country: dict,
        used_capacity: int,
    ) -> dict:
        """Compute a conservative naval-cap verdict from modeled save sources."""
        flat_additions: dict[str, float] = {}
        multiplier_additions: dict[str, float] = {}
        modeled_families: set[str] = set()
        unresolved_families: set[str] = set()

        def add_flat(label: str, amount: float, family: str) -> None:
            if not amount:
                return
            flat_additions[label] = round(flat_additions.get(label, 0.0) + amount, 3)
            modeled_families.add(family)

        def add_mult(label: str, amount: float, family: str) -> None:
            if not amount:
                return
            multiplier_additions[label] = round(multiplier_additions.get(label, 0.0) + amount, 6)
            modeled_families.add(family)

        difficulty = self._get_naval_cap_difficulty()
        if difficulty in _NAVAL_CAP_DIFFICULTY_MULTS:
            add_mult(
                f"Difficulty ({difficulty})",
                _NAVAL_CAP_DIFFICULTY_MULTS[difficulty],
                "difficulty",
            )

        civics = self._get_country_civics(player_country)
        for civic in sorted(civics):
            amount = _NAVAL_CAP_CIVIC_MULTS.get(civic)
            if amount:
                add_mult(f"Civic ({civic})", amount, "civics")
            if civic in {"distinguished_admiralty", "nationalistic_zeal"}:
                unresolved_families.add("councilor_civic_modifiers")

        for ethic in sorted(ethics_of(player_country)):
            amount = _NAVAL_CAP_ETHIC_MULTS.get(ethic)
            if amount:
                add_mult(f"Ethic ({ethic})", amount, "ethics")

        researched_techs = self._get_researched_technology_levels(player_id)
        for tech in sorted(researched_techs):
            amount = _NAVAL_CAP_TECH_ADDS.get(tech)
            if amount:
                add_flat(f"Technology ({tech})", amount, "technology")

        repeatable_levels = researched_techs.get("tech_repeatable_naval_cap", 0)
        if repeatable_levels:
            add_flat(
                "Repeatable naval-cap tech",
                repeatable_levels * _NAVAL_CAP_REPEATABLE_ADD,
                "technology",
            )

        traditions = self._get_country_traditions(player_country)
        for tradition in sorted(traditions):
            add_amount = _NAVAL_CAP_TRADITION_ADDS.get(tradition)
            if add_amount:
                add_flat(f"Tradition ({tradition})", add_amount, "traditions")
            mult_amount = _NAVAL_CAP_TRADITION_MULTS.get(tradition)
            if mult_amount:
                add_mult(f"Tradition ({tradition})", mult_amount, "traditions")

        perks = self._get_country_ascension_perks(player_country)
        for perk in sorted(perks):
            amount = _NAVAL_CAP_ASCENSION_PERK_ADDS.get(perk)
            if amount:
                add_flat(f"Ascension perk ({perk})", amount, "ascension_perks")

        stance = self._get_active_diplomatic_stance(player_country)
        if stance in _NAVAL_CAP_POLICY_MULTS:
            add_mult(f"Diplomatic stance ({stance})", _NAVAL_CAP_POLICY_MULTS[stance], "policies")

        for edict in sorted(self._get_active_edicts(player_country)):
            amount = _NAVAL_CAP_EDICT_MULTS.get(edict)
            if amount:
                add_mult(f"Edict ({edict})", amount, "edicts")
            elif edict in _NAVAL_CAP_VARIABLE_EDICTS:
                unresolved_families.add("tenets")

        if self._get_active_tenet_types() & _NAVAL_CAP_VARIABLE_TENETS:
            unresolved_families.add("tenets")

        if self._is_nomadic_empire():
            # Arkship modules and Nomad Soldiers add capacity that is not modelled.
            unresolved_families.add("nomad_modifiers")

        for starbase in self.get_starbases().get("starbases", []):
            if not isinstance(starbase, dict):
                continue
            modules = starbase.get("modules") or []
            buildings = set(starbase.get("buildings") or [])
            if not isinstance(modules, list):
                continue

            anchorage_count = modules.count("anchorage")
            if anchorage_count:
                add_flat("Anchorages", anchorage_count * 5.0, "starbases")
                if "naval_logistics_office" in buildings:
                    add_flat(
                        "Naval Logistics Office bonus",
                        anchorage_count * 3.0,
                        "starbases",
                    )

            if "mercenary_garrison" in buildings:
                add_flat("Mercenary Garrisons", 5.0, "starbases")

            orbital_count = modules.count("orbital_ring_anchorage")
            if orbital_count:
                add_flat("Orbital ring anchorages", orbital_count * 5.0, "starbases")
                if "naval_logistics_office" in buildings:
                    add_flat(
                        "Orbital naval logistics bonus",
                        orbital_count * 3.0,
                        "starbases",
                    )

        for megastructure in self.get_megastructures().get("megastructures", []):
            if not isinstance(megastructure, dict) or megastructure.get("status") != "complete":
                continue
            mega_type = megastructure.get("type")
            amount = _NAVAL_CAP_MEGASTRUCTURE_ADDS.get(str(mega_type))
            if amount:
                add_flat(f"Megastructure ({mega_type})", amount, "megastructures")

        federation_perks = self._get_naval_cap_federation_perk_types(player_country)
        for perk in federation_perks:
            amount = _NAVAL_CAP_FEDERATION_PERK_ADDS.get(perk)
            if amount:
                add_flat(f"Federation perk ({perk})", amount, "federation")

        subject_analysis = self._get_naval_cap_subject_analysis(player_id)
        for term, amount in sorted(subject_analysis["modeled_terms"].items()):
            add_mult(f"Subject term ({term})", amount, "subjects")
        unresolved_families.update(subject_analysis["unresolved_source_families"])

        country_flags = self._get_country_flags(player_country)
        job_analysis = self._get_naval_cap_job_analysis(
            player_country=player_country,
            civics=civics,
            country_flags=country_flags,
            researched_techs=set(researched_techs),
        )
        for job_label, amount in sorted(job_analysis["flat_additions"].items()):
            add_flat(job_label, amount, "jobs")
        unresolved_families.update(job_analysis["unresolved_source_families"])

        resolution_types = self._get_naval_cap_resolution_types()
        if resolution_types:
            unresolved_families.add("galactic_community_resolutions")

        relics = set(self.get_relics().get("relics", []))
        if relics & {"r_core_of_the_reckoning", "r_khans_throne"}:
            unresolved_families.add("relic_effects")

        relevant_traits = self._get_naval_cap_leader_trait_hits()
        if relevant_traits:
            unresolved_families.add("leader_trait_modifiers")

        active_timed_modifiers = self._get_relevant_timed_naval_modifiers(player_country)
        if active_timed_modifiers:
            unresolved_families.add("timed_modifiers")

        meta_fn = getattr(self, "get_metadata", None)
        if callable(meta_fn):
            with contextlib.suppress(Exception):
                meta = meta_fn()
                if isinstance(meta, dict) and meta.get("mods"):
                    unresolved_families.add("mods")

        flat_total = round(sum(flat_additions.values()), 3)
        multiplier_total = round(sum(multiplier_additions.values()), 6)
        derived_limit_float = (_BASE_NAVAL_CAP + flat_total) * (1.0 + multiplier_total)
        derived_limit = max(0, int(round(derived_limit_float)))

        if used_capacity > derived_limit:
            derived_status = "over"
        elif used_capacity < derived_limit:
            derived_status = "under"
        else:
            derived_status = "at_limit"

        derived_over_by = max(0, used_capacity - derived_limit)
        can_claim_exact = derived_limit is not None and not unresolved_families
        confidence = "high_derived" if can_claim_exact else "estimated"

        reasons = [f"Base naval cap {_BASE_NAVAL_CAP:.0f}."]
        for label, amount in sorted(flat_additions.items()):
            reasons.append(f"{label}: {self._format_signed_capacity(amount)} flat.")
        for label, amount in sorted(multiplier_additions.items()):
            reasons.append(f"{label}: {self._format_signed_percent(amount)}.")
        if unresolved_families:
            unresolved_list = ", ".join(sorted(unresolved_families))
            reasons.append(
                f"Exact cap is not safe to claim because unresolved source families are active: "
                f"{unresolved_list}."
            )
        else:
            reasons.append("No unresolved naval-cap source families were detected.")

        return {
            "confidence": confidence,
            "formula": "(base + flat_additions) * (1 + multiplier_total)",
            "limit": derived_limit if can_claim_exact else None,
            "derived_limit": derived_limit,
            "status": derived_status if can_claim_exact else "unknown",
            "derived_status": derived_status,
            "over_by": derived_over_by if can_claim_exact and derived_over_by else None,
            "derived_over_by": derived_over_by if derived_over_by else None,
            "upkeep_penalty_applies": (used_capacity > derived_limit) if can_claim_exact else None,
            "safe_to_claim_limit": can_claim_exact,
            "safe_to_claim_over_cap": can_claim_exact,
            "safe_to_claim_penalty": can_claim_exact and used_capacity > derived_limit,
            "modeled_source_families": sorted(modeled_families),
            "unresolved_source_families": sorted(unresolved_families),
            "reasons": reasons,
            "breakdown": {
                "base": int(_BASE_NAVAL_CAP),
                "flat_additions": flat_additions,
                "multiplier_additions": multiplier_additions,
                "flat_additions_total": flat_total,
                "multiplier_total": multiplier_total,
            },
        }

    def _get_naval_cap_difficulty(self) -> str | None:
        """Return the save's galaxy difficulty name when available."""
        galaxy = self._get_galaxy_section_cached()
        difficulty = galaxy.get("difficulty") if isinstance(galaxy, dict) else None
        return str(difficulty) if isinstance(difficulty, str) else None

    @staticmethod
    def _get_country_civics(player_country: dict) -> set[str]:
        """Extract cleaned civic IDs from the player country entry."""
        government = player_country.get("government", {})
        civics = government.get("civics", []) if isinstance(government, dict) else []
        if not isinstance(civics, list):
            return set()
        return {civic.replace("civic_", "") for civic in civics if isinstance(civic, str) and civic}

    def _is_nomadic_empire(self) -> bool:
        """Whether the player's empire is Nomadic."""
        read = getattr(self, "get_nomad_economy", None)
        if callable(read):
            with contextlib.suppress(Exception):
                return bool(read().get("is_nomadic"))
        return False

    def _get_active_tenet_types(self) -> set[str]:
        """Return the active Tenets of the Ideology the player follows."""
        read = getattr(self, "get_ideology_state", None)
        state: dict = {}
        if callable(read):
            with contextlib.suppress(Exception):
                state = read()
        return {
            tenet["type"]
            for tenet in (state.get("followed") or {}).get("tenets") or []
            if tenet.get("active")
        }

    @staticmethod
    def _get_country_traditions(player_country: dict) -> set[str]:
        """Extract picked traditions from the player country entry."""
        traditions = player_country.get("traditions", [])
        if not isinstance(traditions, list):
            return set()
        return {tradition for tradition in traditions if isinstance(tradition, str)}

    @staticmethod
    def _get_country_ascension_perks(player_country: dict) -> set[str]:
        """Extract picked ascension perks from the player country entry."""
        perks = player_country.get("ascension_perks", [])
        if not isinstance(perks, list):
            return set()
        return {perk for perk in perks if isinstance(perk, str)}

    @staticmethod
    def _get_country_flags(player_country: dict) -> set[str]:
        """Extract active country flag names from the player country entry."""
        flags = player_country.get("flags", {})
        if not isinstance(flags, dict):
            return set()
        return {flag for flag in flags if isinstance(flag, str)}

    def _get_researched_technology_levels(self, player_id: int) -> dict[str, int]:
        """Return ``{technology ID: level}`` for technologies the player has finished.

        Only direct children of the country's ``tech_status`` block count. Its
        research queues also hold ``technology=`` keys, for technologies that are
        still being researched. A repeatable's level is its ``level=`` value, or
        the number of times it is listed in saves that repeat the key instead.
        """
        country = self._get_player_country_entry(player_id)
        status = country.get("tech_status") if isinstance(country, dict) else None
        if not isinstance(status, dict):
            return {}
        technologies = [
            value
            for value in repeated(status.get("technology"))
            if isinstance(value, str) and value
        ]
        levels = repeated(status.get("level"))
        researched: dict[str, int] = {}
        if len(levels) == len(technologies):
            for technology, level in zip(technologies, levels, strict=True):
                try:
                    parsed = max(int(float(level)), 1)
                except (TypeError, ValueError):
                    parsed = 1
                researched[technology] = max(researched.get(technology, 0), parsed)
        else:
            for technology in technologies:
                researched[technology] = researched.get(technology, 0) + 1
        return researched

    def get_active_policies(self) -> dict[str, str]:
        """Return selected player policies, preserving unfamiliar game-version IDs."""
        country = self._get_player_country_entry(self.get_player_empire_id())
        if not isinstance(country, dict):
            return {}
        active_policies = country.get("active_policies")
        if not isinstance(active_policies, list):
            return {}

        result: dict[str, str] = {}
        for entry in active_policies:
            if not isinstance(entry, dict):
                continue
            policy = entry.get("policy")
            selected = entry.get("selected")
            if isinstance(policy, str) and policy and isinstance(selected, str) and selected:
                result[policy] = selected
        return result

    @staticmethod
    def _get_active_diplomatic_stance(player_country: dict) -> str | None:
        """Extract the currently selected diplomatic stance."""
        active_policies = player_country.get("active_policies", [])
        if not isinstance(active_policies, list):
            return None

        for policy in active_policies:
            if not isinstance(policy, dict):
                continue
            if policy.get("policy") == "diplomatic_stance":
                selected = policy.get("selected")
                if isinstance(selected, str) and selected:
                    return selected
        return None

    @staticmethod
    def _get_active_edicts(player_country: dict) -> set[str]:
        """Extract active edict IDs from the player country entry."""
        raw_edicts = player_country.get("edicts", [])
        if not isinstance(raw_edicts, list):
            return set()

        edicts: set[str] = set()
        for edict in raw_edicts:
            if not isinstance(edict, dict):
                continue
            edict_name = edict.get("edict")
            if isinstance(edict_name, str) and edict_name:
                edicts.add(edict_name)
        return edicts

    def _get_naval_cap_federation_perk_types(self, player_country: dict) -> list[str]:
        """Extract active federation perk types for the player federation."""
        session = _get_active_session()
        if not session:
            return []

        fed_id = player_country.get("federation")
        if fed_id in (None, "4294967295", 4294967295):
            return []

        with contextlib.suppress(ValueError, TypeError):
            fed_id_str = str(int(fed_id))
            federation = session.get_entry("federation", fed_id_str)
            progression = (
                federation.get("federation_progression") if isinstance(federation, dict) else None
            )
            perks = progression.get("perks") if isinstance(progression, dict) else None
            if not isinstance(perks, list):
                return []

            perk_types: list[str] = []
            for perk in perks:
                if isinstance(perk, dict):
                    perk_type = perk.get("type")
                    if isinstance(perk_type, str) and perk_type:
                        perk_types.append(perk_type)
                elif isinstance(perk, str) and perk:
                    perk_types.append(perk)
            return perk_types
        return []

    def _get_naval_cap_resolution_types(self) -> set[str]:
        """Return active/passed resolution type IDs that can affect naval cap."""
        session = _get_active_session()
        if not session:
            return set()

        gc = session.extract_sections(["galactic_community"]).get("galactic_community")
        if not isinstance(gc, dict):
            return set()

        passed_ids = gc.get("passed", [])
        if not isinstance(passed_ids, list):
            return set()

        resolution_section = session.extract_sections(["resolution"]).get("resolution", {})
        if not isinstance(resolution_section, dict):
            return set()

        relevant_types: set[str] = set()
        for resolution_id in passed_ids:
            with contextlib.suppress(ValueError, TypeError):
                entry = resolution_section.get(str(int(resolution_id)))
                if not isinstance(entry, dict):
                    continue
                type_key = entry.get("type")
                if not isinstance(type_key, str):
                    continue
                if (
                    type_key.startswith("resolution_mutualdefense_")
                    or type_key.startswith("resolution_commerce_")
                    or type_key.startswith("resolution_defenseprivatization_")
                    or type_key.startswith("resolution_sanctions_military")
                    or type_key == "resolution_rulesofwar_demobilization_initiative"
                ):
                    relevant_types.add(type_key)
        return relevant_types

    def _get_naval_cap_subject_analysis(self, player_id: int) -> dict:
        """Extract naval-cap-relevant subject terms and unresolved subject sources."""
        session = _get_active_session()
        if not session:
            return {"modeled_terms": {}, "unresolved_source_families": set()}

        modeled_terms: dict[str, float] = {}
        unresolved_families: set[str] = set()

        data = session.extract_sections(["agreements"])
        agreements_section = data.get("agreements", {})
        inner_agreements = (
            agreements_section.get("agreements", {}) if isinstance(agreements_section, dict) else {}
        )
        if not isinstance(inner_agreements, dict):
            return {
                "modeled_terms": modeled_terms,
                "unresolved_source_families": unresolved_families,
            }

        for agreement in inner_agreements.values():
            if not isinstance(agreement, dict) or not agreement_in_force(agreement):
                continue
            # Subject naval-cap terms (e.g. satrapy, scholarium) apply to the subject (`target`).
            target = agreement.get("target")
            if str(target) != str(player_id):
                continue

            term_data = agreement.get("term_data")
            if not isinstance(term_data, dict):
                continue

            preset = term_data.get("agreement_preset")
            if isinstance(preset, str) and "scholarium" in preset:
                unresolved_families.add("specialist_subject_penalties")

            discrete_terms = term_data.get("discrete_terms", [])
            if not isinstance(discrete_terms, list):
                continue
            for item in discrete_terms:
                if not isinstance(item, dict) or item.get("key") != "naval_capacity":
                    continue
                value = item.get("value")
                if not isinstance(value, str):
                    continue
                modeled = _NAVAL_CAP_SUBJECT_TERM_MULTS.get(value)
                if modeled is not None:
                    modeled_terms[value] = modeled
                elif value != "naval_cap_unmodified":
                    unresolved_families.add("subject_terms")

        return {
            "modeled_terms": modeled_terms,
            "unresolved_source_families": unresolved_families,
        }

    def _get_naval_cap_job_analysis(
        self,
        *,
        player_country: dict,
        civics: set[str],
        country_flags: set[str],
        researched_techs: set[str],
    ) -> dict:
        """Compute modeled job-based naval cap bonuses and unresolved job families."""
        session = _get_active_session()
        if not session:
            return {"flat_additions": {}, "unresolved_source_families": set()}

        colony_job_refs: list[str] = []
        for colony_ref in self._get_player_colony_resolution().refs:
            pop_job_refs = colony_ref.colony.get("pop_jobs", colony_ref.carrier.get("pop_jobs", []))
            if isinstance(pop_job_refs, dict):
                pop_job_refs = list(pop_job_refs.values())
            if not isinstance(pop_job_refs, list):
                continue
            for ref in pop_job_refs:
                if ref is not None:
                    colony_job_refs.append(str(ref))

        if not colony_job_refs:
            return {"flat_additions": {}, "unresolved_source_families": set()}

        # Targeted get_entries lookup avoids extracting the entire galaxy pop_jobs section.
        # Respect rust_bridge's flat row contract when passing fields=.
        pop_jobs_by_id: dict[str, dict] = {}
        get_entries = getattr(session, "get_entries", None)
        if callable(get_entries):
            unique_refs = list(dict.fromkeys(colony_job_refs))
            for row in get_entries("pop_jobs", unique_refs, fields=["type", "workforce"]):
                job_id = row.get("_key")
                job_data = row.get("_value") if "_value" in row else row
                if job_id is not None and isinstance(job_data, dict):
                    pop_jobs_by_id[str(job_id)] = job_data
        else:
            pop_jobs_section = session.extract_sections(["pop_jobs"]).get("pop_jobs", {})
            if isinstance(pop_jobs_section, dict):
                pop_jobs_by_id = {
                    str(k): v for k, v in pop_jobs_section.items() if isinstance(v, dict)
                }

        flat_additions: dict[str, float] = defaultdict(float)
        unresolved: set[str] = set()
        soldier_bonus = 1.0 if "tech_ground_defense_planning" in researched_techs else 0.0

        for ref in colony_job_refs:
            job = pop_jobs_by_id.get(ref)
            if not isinstance(job, dict):
                continue
            job_type = job.get("type")
            if not isinstance(job_type, str):
                continue
            with contextlib.suppress(ValueError, TypeError):
                workforce = float(job.get("workforce", 0))
                if abs(workforce) < 1e-6:
                    continue
                job_units = workforce / 100.0
                if job_type == "knight_commander":
                    flat_additions["Knight Commander jobs"] += (
                        job_units * _NAVAL_CAP_JOB_BASE_ADDS[job_type]
                    )
                    continue
                if abs(job_units) < 0.05:
                    continue

                if job_type in _NAVAL_CAP_JOB_BASE_ADDS:
                    per_unit = _NAVAL_CAP_JOB_BASE_ADDS[job_type]
                    if job_type in _NAVAL_CAP_SOLDIER_JOBS:
                        per_unit += soldier_bonus
                    label = job_type.replace("_", " ").capitalize()
                    flat_additions[f"{label} jobs"] += job_units * per_unit
                elif job_type == "telepath":
                    if "eater_covenant_rank_1" in country_flags:
                        flat_additions["Telepath jobs"] += job_units * 1.5
                    elif "eater_covenant_confirmed" in country_flags:
                        flat_additions["Telepath jobs"] += job_units * 1.0
                elif job_type == "telepath_drone":
                    if "eater_covenant_rank_1" in country_flags:
                        flat_additions["Telepath drone jobs"] += job_units * 1.5
                    elif "eater_covenant_confirmed" in country_flags:
                        flat_additions["Telepath drone jobs"] += job_units * 1.0
                elif job_type == "entertainer":
                    if "warrior_culture" in civics:
                        flat_additions["Entertainer/Duelist jobs"] += job_units * 2.0
                    else:
                        unresolved.add("specialist_entertainer_variants")
                elif job_type in {
                    "experiment_engineer",
                    "skywatcher",
                    "skywatcher_drone",
                    "squire",
                    # Both raise capacity only in a militarist empire.
                    "culture_worker",
                    "culture_worker_gestalt",
                }:
                    unresolved.add("specialist_job_variants")

        return {
            "flat_additions": {k: round(v, 3) for k, v in flat_additions.items() if v},
            "unresolved_source_families": unresolved,
        }

    def _get_naval_cap_leader_trait_hits(self) -> set[str]:
        """Return any known naval-cap leader traits visible in player leaders."""
        traits: set[str] = set()
        with contextlib.suppress(Exception):
            leaders = self.get_leaders().get("leaders", [])
            for leader in leaders:
                if not isinstance(leader, dict):
                    continue
                for trait in leader.get("traits", []):
                    if isinstance(trait, str) and trait in _NAVAL_CAP_LEADER_TRAIT_HINTS:
                        traits.add(trait)
        return traits

    @staticmethod
    def _get_relevant_timed_naval_modifiers(player_country: dict) -> set[str]:
        """Return active timed modifiers that hint at unresolved naval-cap effects."""
        timed_modifiers = player_country.get("timed_modifier", {})
        items = timed_modifiers.get("items", []) if isinstance(timed_modifiers, dict) else []
        if not isinstance(items, list):
            return set()

        relevant: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            modifier = item.get("modifier")
            if not isinstance(modifier, str):
                continue
            if any(hint in modifier for hint in _NAVAL_CAP_TIMED_MODIFIER_HINTS):
                relevant.add(modifier)
        return relevant

    @staticmethod
    def _format_signed_capacity(amount: float) -> str:
        """Format a flat naval-cap adjustment with explicit sign."""
        if amount == int(amount):
            return f"{amount:+.0f}"
        return f"{amount:+.2f}"

    @staticmethod
    def _format_signed_percent(amount: float) -> str:
        """Format a naval-cap multiplier as a human-readable percentage."""
        return f"{amount * 100:+.1f}%"

    def get_relics(self) -> dict:
        """Extract owned relics and activation cooldown (best-effort).

        Requires Rust session mode to be active.

        Returns:
            Dict with:
              - relics: list[str]
              - count: int
              - last_activated_relic: str|None
              - last_received_relic: str|None
              - activation_cooldown_days: int|None

        Raises:
            ParserError: If no Rust session is active
        """
        result = {
            "relics": [],
            "count": 0,
            "last_activated_relic": None,
            "last_received_relic": None,
            "activation_cooldown_days": None,
        }

        # Rust session required (get_player_empire_id raises if no session)
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if not country or not isinstance(country, dict):
            return result

        relics = country.get("relics", [])
        if isinstance(relics, list):
            result["relics"] = relics
            result["count"] = len(relics)

        # These fields may not be present in all saves
        result["last_activated_relic"] = country.get("last_activated_relic")
        result["last_received_relic"] = country.get("last_received_relic")

        # Relic activation cooldown (stored directly on country or via timed_modifier)
        cooldown_days: int | None = None
        for cooldown_key in ("relic_cooldown", "activation_cooldown", "relic_activation_cooldown"):
            raw_cd = country.get(cooldown_key)
            if raw_cd is not None:
                with contextlib.suppress(ValueError, TypeError):
                    cooldown_days = int(float(one(raw_cd)))
                    break
        if cooldown_days is None:
            timed_modifiers = country.get("timed_modifier")
            items = timed_modifiers.get("items", []) if isinstance(timed_modifiers, dict) else []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("modifier") == "relic_activation_cooldown":
                        days = item.get("days")
                        if days is not None:
                            with contextlib.suppress(ValueError, TypeError):
                                cooldown_days = int(float(one(days)))
                                break
        result["activation_cooldown_days"] = cooldown_days

        return result
