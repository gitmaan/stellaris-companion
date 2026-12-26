from __future__ import annotations

import contextlib
import logging
import re
import zipfile
from pathlib import Path

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import (
    ParserError,
    _get_active_session,
    _session_matches_save,
    extract_sections,
    iter_section_entries,
)
from stellaris_companion.save_loader import open_save

from .colony_resolver import (
    ColonyResolution,
    candidate_carrier_ids,
    resolve_player_colonies,
)
from .fleet_classification import classify_owned_fleet
from .name_resolution import ResolvedName
from .name_resolution import resolve_name as _resolve_name
from .save_values import block, ethics_of, has_truce, is_yes, one, repeated, text

logger = logging.getLogger(__name__)

_UNSET = object()
_MAX_META_BYTES = 4 * 1024 * 1024  # 4 MiB guard against spoofed/zip-bomb meta entries
_MAX_GAMESTATE_BYTES = 512 * 1024 * 1024  # 512 MiB guard for raw text fallback

# Ties that only exist between empires that have met. Closed borders are left
# out: an empire can close them to everyone.
_DIPLOMATIC_TIE_KEYS = (
    "alliance",
    "defensive_pact",
    "non_aggression_pledge",
    "commercial_pact",
    "migration_access",
    "research_agreement",
    "embassy",
    "is_rival",
)


def _has_diplomatic_tie(relation: dict) -> bool:
    """Whether a relation entry records a treaty, embassy, rivalry or truce."""
    return any(is_yes(relation.get(key)) for key in _DIPLOMATIC_TIE_KEYS) or has_truce(relation)


# The fields kept in the cached copies of sections that hold an entry for every
# country, system or pop group in the galaxy. The rest of an entry is many times
# larger and nothing reads it from these caches; the player's own country is read
# whole with ``_get_player_country_entry``. Add a field here before reading it.
_COUNTRY_FIELDS = [
    "capital",
    "controlled_colonies",
    "country_type",
    "ethos",
    "federation",
    "fleets_manager",
    "founder_species_ref",
    "government",
    "military_power",
    "name",
    "relations_manager",
    "starting_system",
    "type",
    "used_naval_capacity",
]
_GALACTIC_OBJECT_FIELDS = [
    "claims",
    "coordinate",
    "discovered_by",
    "hyperlane",
    "name",
    "starbases",
    "surveyed_by",
    "visited_by",
]
_POP_GROUP_FIELDS = ["happiness", "key", "planet", "size"]
_LEGACY_POP_FIELDS = ["category", "happiness", "job", "planet", "species"]


class SaveExtractorBase:
    """Base implementation: file I/O, caches, and shared parsing helpers."""

    _MAX_CACHED_SECTION_CHARS = 2_000_000

    def __init__(self, save_path: str):
        """Load and parse a Stellaris save file.

        Args:
            save_path: Path to the .sav file
        """
        self.save_path = Path(save_path)
        self._meta: str | None = None
        self._gamestate: str | None = None
        self._load_meta()

        # Cache for parsed sections
        self._section_cache: dict[str, str | None] = {}
        self._section_bounds_cache: dict[str, tuple[int, int] | None] = {}
        self._building_types = None  # Lazy-loaded building ID→type map
        self._district_levels = None  # Lazy-loaded district ID→level map
        self._country_names = None  # Lazy-loaded country ID→name map
        self._country_authorities = None  # Lazy-loaded country ID→authority map
        self._country_ethics = None  # Lazy-loaded country ID→ethics list map
        self._countries_cache = None  # Lazy-loaded full country section cache
        self._global_flags = None  # Lazy-loaded top-level flags block
        self._galactic_objects_cache = None  # Lazy-loaded galactic_object section cache
        self._system_names_cache: dict[int, str] = {}  # Resolved system ID→name
        self._fleets_cache = None  # Lazy-loaded fleet section cache
        self._player_fleets_cache: dict[str, dict] = {}  # Lazy-loaded targeted player fleets
        self._pop_groups_cache = None  # Lazy-loaded pop_groups section cache
        self._planet_names = None  # Lazy-loaded planet ID→name map
        self._planets_section_cache = None  # Lazy-loaded raw planets.planet section cache
        self._planets_cache = None  # Lazy-loaded get_planets() result
        self._starbase_mgr_cache = None  # Lazy-loaded starbase_mgr.starbases section cache
        self._galaxy_section_cache = None  # Lazy-loaded top-level galaxy section cache
        self._species_names_cache = None  # Lazy-loaded species_db ID→name cache
        self._starbases_result_cache = None  # Lazy-loaded get_starbases() result
        self._megastructures_result_cache = None  # Lazy-loaded get_megastructures() result
        self._leaders_result_cache = None  # Lazy-loaded get_leaders() result
        self._contacted_country_ids_cache = _UNSET  # Lazy-loaded contacted country IDs
        self._player_visited_systems_cache = _UNSET  # Lazy-loaded visited system IDs
        self._system_owner_map_cache = None  # Lazy-loaded system_id->owner country_id map
        self._player_status_cache = None  # Cached player status (expensive to compute)
        self._player_country_entry_cache: dict[int, dict] = {}  # Cached by player_id
        self._player_country_content_cache: dict[int, str] = {}  # Cached by player_id
        self._player_entries_cache = None  # Cached normalized `player` block entries
        self._player_empire_id_cache = None  # Cached selected player country ID
        self._player_colony_resolution_cache = None  # Cached legacy/4.4 colony mapping

    def close(self) -> None:
        """Release large in-memory state (best-effort)."""
        self.release_gamestate()

    def release_gamestate(self) -> None:
        """Free the extracted gamestate and any dependent caches."""
        self._gamestate = None
        self._section_cache.clear()
        self._section_bounds_cache.clear()
        self._building_types = None
        self._district_levels = None
        self._country_names = None
        self._country_authorities = None
        self._country_ethics = None
        self._countries_cache = None
        self._global_flags = None
        self._galactic_objects_cache = None
        self._system_names_cache = {}
        self._fleets_cache = None
        self._player_fleets_cache = {}
        self._pop_groups_cache = None
        self._planet_names = None
        self._planets_section_cache = None
        self._planets_cache = None
        self._starbase_mgr_cache = None
        self._galaxy_section_cache = None
        self._species_names_cache = None
        self._starbases_result_cache = None
        self._megastructures_result_cache = None
        self._leaders_result_cache = None
        self._contacted_country_ids_cache = _UNSET
        self._player_visited_systems_cache = _UNSET
        self._system_owner_map_cache = None
        self._player_status_cache = None
        self._player_country_entry_cache = {}
        self._player_country_content_cache = {}
        self._player_entries_cache = None
        self._player_empire_id_cache = None
        self._player_colony_resolution_cache = None

    def __enter__(self) -> SaveExtractorBase:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def meta(self) -> str:
        if self._meta is None:
            self._load_meta()
        return self._meta or ""

    @meta.setter
    def meta(self, value: str | None) -> None:
        self._meta = value

    @property
    def gamestate(self) -> str:
        if self._gamestate is None:
            self._load_gamestate()
        return self._gamestate or ""

    @gamestate.setter
    def gamestate(self, value: str | None) -> None:
        self._gamestate = value

    @property
    def gamestate_path(self) -> Path:
        """Path to the save file for Rust bridge integration.

        The Rust parser expects .sav file paths to extract sections directly.
        This is an alias for save_path for compatibility with the rust_bridge module API.
        """
        return self.save_path

    def _get_building_types(self) -> dict:
        """Parse the global buildings section to get ID→type mapping.

        Read through the Rust parser.

        Returns:
            Dict mapping building IDs (as strings) to building type names
        """
        if self._building_types is not None:
            return self._building_types

        self._building_types = {}

        # Use Rust bridge for parsing (session mode required)
        self._building_types = {
            bid: data.get("type")
            for bid, data in self._iter_section_if_session("buildings", ["type"])
            if isinstance(data, dict) and "type" in data
        }
        return self._building_types

    def _get_district_levels(self) -> dict[str, int]:
        """How many of each district are built, by district ID.

        From 4.0 a colony lists one ID per kind of district it has, and the global
        districts section holds that kind's ``level``: the number built. Entries
        without a readable level are left out.
        """
        if self._district_levels is None:
            sections = extract_sections(self.gamestate_path, ["districts"])
            levels = {
                district_id: text(one(data).get("level"))
                for district_id, data in block(sections.get("districts")).items()
                if isinstance(one(data), dict)
            }
            self._district_levels = {
                district_id: int(level)
                for district_id, level in levels.items()
                if level.isascii() and level.isdigit()
            }
        return self._district_levels

    def _load_meta(self) -> None:
        """Extract meta from the save file (cheap, used for Tier 0 status)."""
        with open_save(self.save_path) as save_file, zipfile.ZipFile(save_file) as z:
            info = z.getinfo("meta")
            if info.file_size > _MAX_META_BYTES:
                raise ValueError(
                    f"Save metadata exceeds maximum allowed size ({_MAX_META_BYTES} bytes)"
                )
            with z.open(info) as raw:
                raw_bytes = raw.read(_MAX_META_BYTES + 1)
                if len(raw_bytes) > _MAX_META_BYTES:
                    raise ValueError(
                        f"Save metadata exceeds maximum allowed size ({_MAX_META_BYTES} bytes)"
                    )
                self._meta = raw_bytes.decode("utf-8-sig", errors="replace")

    def _load_gamestate(self) -> None:
        """Extract the full gamestate from the save file (expensive)."""
        with open_save(self.save_path) as save_file, zipfile.ZipFile(save_file) as z:
            info = z.getinfo("gamestate")
            if info.file_size > _MAX_GAMESTATE_BYTES:
                raise ValueError(
                    f"Save gamestate exceeds maximum allowed size ({_MAX_GAMESTATE_BYTES} bytes)"
                )
            with z.open(info) as raw:
                raw_bytes = raw.read(_MAX_GAMESTATE_BYTES + 1)
                if len(raw_bytes) > _MAX_GAMESTATE_BYTES:
                    raise ValueError(
                        f"Save gamestate exceeds maximum allowed size ({_MAX_GAMESTATE_BYTES} bytes)"
                    )
                self._gamestate = raw_bytes.decode("utf-8", errors="replace")

    def _get_section_bounds(self, section_name: str) -> tuple[int, int] | None:
        """Get cached (start, end) bounds for a top-level section."""
        if section_name in self._section_bounds_cache:
            return self._section_bounds_cache[section_name]
        bounds = self._find_section_bounds(section_name)
        self._section_bounds_cache[section_name] = bounds
        return bounds

    def _find_section_bounds(self, section_name: str) -> tuple[int, int] | None:
        """Find the start and end positions of a top-level section.

        Args:
            section_name: Name of section (e.g., 'country', 'wars', 'fleets')

        Returns:
            Tuple of (start, end) positions, or None if not found
        """
        # Look for "section_name={" or "section_name ={" at start of line
        pattern = rf"^{re.escape(section_name)}\s*=\s*\{{"
        match = re.search(pattern, self.gamestate, re.MULTILINE)

        if not match:
            return None

        start = match.start()

        # Find matching closing brace
        brace_count = 0
        in_section = False

        for i, char in enumerate(self.gamestate[start:], start):
            if char == "{":
                brace_count += 1
                in_section = True
            elif char == "}":
                brace_count -= 1
                if in_section and brace_count == 0:
                    return (start, i + 1)

        return None

    def _extract_section(self, section_name: str) -> str | None:
        """Extract a complete top-level section.

        Args:
            section_name: Name of section to extract

        Returns:
            Section content as string, or None if not found
        """
        if section_name in self._section_cache:
            return self._section_cache[section_name]

        bounds = self._get_section_bounds(section_name)
        if bounds:
            content = self.gamestate[bounds[0] : bounds[1]]
            if len(content) <= self._MAX_CACHED_SECTION_CHARS:
                self._section_cache[section_name] = content
            return content
        return None

    def _find_player_country_content(self, player_id: int = 0) -> str | None:
        """Get the content of the player's country block.

        Results are cached by ``player_id`` since this is an expensive operation
        and country content doesn't change within a single analysis.

        Args:
            player_id: The player's country ID (usually 0)

        Returns:
            String content of the country block, or None if not found
        """
        cache = getattr(self, "_player_country_content_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._player_country_content_cache = cache
        if player_id in cache:
            return cache[player_id]

        bounds = self._get_section_bounds("country")
        if not bounds:
            return None

        country_start, country_end = bounds

        # Search near the start of the country section (player entries are early).
        search_end = min(country_end, country_start + 10_000_000)
        entry_re = re.compile(rf"(?m)^\t{player_id}\s*=\s*\{{")
        match = entry_re.search(self.gamestate, country_start, search_end)
        if not match:
            return None

        start = match.start()
        brace_count = 0
        started = False

        for i, ch in enumerate(self.gamestate[start:country_end], start):
            if ch == "{":
                brace_count += 1
                started = True
            elif ch == "}":
                brace_count -= 1
                if started and brace_count == 0:
                    result = self.gamestate[start : i + 1]
                    cache[player_id] = result
                    return result

        return None

    def _get_player_country_entry(self, player_id: int = 0) -> dict | None:
        """Get the player's country entry as a parsed dict using Rust get_entry.

        This is much faster than _find_player_country_content (0.004s vs 0.45s)
        when a Rust session is active. Results are cached by ``player_id``.

        Args:
            player_id: The player's country ID (usually 0)

        Returns:
            Parsed country dict if found, None otherwise.
            Note: Returns None if no active session (use _find_player_country_content instead).
        """
        cache = getattr(self, "_player_country_entry_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._player_country_entry_cache = cache
        if player_id in cache:
            return cache[player_id]

        session = _get_active_session()
        if not session:
            return None

        entry = session.get_entry("country", str(player_id))
        if entry and isinstance(entry, dict):
            cache[player_id] = entry
            return entry

        return None

    def _get_player_owned_leader_ids(self) -> set[str] | None:
        """Authoritative set of the player's *hired* leader IDs.

        Stellaris 4.x tags recruitment-pool candidates with the player's country,
        so scanning the ``leaders`` section by country over-counts. The country's
        ``owned_leaders`` list is the real hired-leader roster (matches the in-game
        Leaders screen). Returns ``None`` when the field is absent (older saves), so
        callers can fall back to the legacy country scan.
        """
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if isinstance(country, dict):
            owned = country.get("owned_leaders")
            if isinstance(owned, list):
                return {str(x) for x in owned}
        return None

    def _get_owned_fleet_ids_from_entry(self, country_entry: dict) -> list[str]:
        """Extract owned fleet IDs from a parsed country dict.

        This is the fast path (works with Rust get_entry output).
        Use this instead of _get_owned_fleet_ids() when you have the parsed dict.

        Args:
            country_entry: Parsed country dict from session.get_entry()

        Returns:
            List of fleet ID strings that the country owns
        """
        if not isinstance(country_entry, dict):
            return []

        fleets_mgr = country_entry.get("fleets_manager", {})
        if not isinstance(fleets_mgr, dict):
            return []

        owned_fleets_data = fleets_mgr.get("owned_fleets", [])
        if not isinstance(owned_fleets_data, list):
            return []

        fleet_ids = []
        for entry in owned_fleets_data:
            if isinstance(entry, dict):
                fleet_id = entry.get("fleet")
                if fleet_id is not None:
                    fleet_ids.append(str(fleet_id))

        return fleet_ids

    def _get_owned_fleet_ids(self, country_content: str) -> list[str]:
        """Extract fleet IDs from owned_fleets section.

        The country block has:
        - fleets={...} - fleets the player can SEE (has intel on)
        - owned_fleets={...} - fleets the player actually OWNS

        Args:
            country_content: Content of the player's country block

        Returns:
            List of fleet ID strings that the player owns
        """
        # Find owned_fleets section
        owned_match = re.search(r"owned_fleets=\s*\{", country_content)
        if not owned_match:
            return []

        # Get content after owned_fleets={
        content = country_content[owned_match.end() :]

        # Extract all fleet=N values until we hit a section at lower indent
        # The structure is: owned_fleets=\n\t\t\t{\n\t\t\t\t{\n\t\t\t\t\tfleet=0\n\t\t\t\t}\n...
        # Use 100KB window - late-game empires can have 200+ fleets, each entry ~50 bytes
        fleet_ids = []
        for match in re.finditer(r"fleet=(\d+)", content[:100000]):
            fleet_ids.append(match.group(1))

        return fleet_ids

    def _get_ship_to_fleet_mapping(self) -> dict[str, str]:
        """Build a mapping of ship IDs to their fleet IDs.

        Uses Rust iter_section_entries for parsing (session mode required).

        Returns:
            Dict mapping ship_id (str) -> fleet_id (str)
        """
        ship_to_fleet = {}

        for ship_id, ship_data in iter_section_entries(self.save_path, "ships"):
            if isinstance(ship_data, dict):
                fleet_id = ship_data.get("fleet")
                if fleet_id:
                    ship_to_fleet[ship_id] = str(fleet_id)

        return ship_to_fleet

    def _count_player_starbases(self, owned_fleet_ids: set[str]) -> dict:
        """Count player's starbases by level.

        Optimized approach: batch-fetch player's fleets via get_entries, extract
        their ship IDs, then check which starbases have stations matching those ships.
        This avoids iterating the entire ships section (10K+ entries).

        Args:
            owned_fleet_ids: The set of fleet IDs the player owns

        Returns:
            Dict with starbase counts by level and totals
        """
        result = {
            "citadels": 0,
            "star_fortresses": 0,
            "starholds": 0,
            "starports": 0,
            "outposts": 0,
            "orbital_rings": 0,
            "total_upgraded": 0,  # Non-outpost, non-orbital starbases (count against capacity)
            "total_systems": 0,  # Systems owned (starbases excluding orbital rings)
            "total": 0,  # All starbases including orbital rings
        }

        if not owned_fleet_ids:
            return result

        # Batch-fetch only player's fleets (cached) and extract their ship IDs.
        # This is 17x faster than iterating all 10K+ ships.
        session = _get_active_session()
        if not session:
            return result

        player_fleets = self._get_player_fleets_cached(owned_fleet_ids)

        player_ship_ids = set()
        for fleet_data in player_fleets.values():
            if not isinstance(fleet_data, dict):
                continue
            ships = fleet_data.get("ships", [])
            if isinstance(ships, dict):
                # ships might be dict like {"0": ship_id, "1": ship_id, ...}
                for ship_id in ships.values():
                    player_ship_ids.add(str(ship_id))
            elif isinstance(ships, list):
                for ship_id in ships:
                    player_ship_ids.add(str(ship_id))

        if not player_ship_ids:
            return result

        # Get starbases from cached starbase_mgr and check if station is a player ship
        starbases = self._get_starbase_mgr_cached()

        for sb_id, sb_data in starbases.items():
            if not isinstance(sb_data, dict):
                continue

            station = sb_data.get("station")
            level = sb_data.get("level", "unknown")

            if station is None:
                continue

            # Check if station ship belongs to player
            if str(station) not in player_ship_ids:
                continue

            # This starbase belongs to the player
            result["total"] += 1

            if "deep_space_citadel" in level:
                # Built next to a system's own starbase, like an orbital ring.
                result["deep_space_citadels"] = result.get("deep_space_citadels", 0) + 1
            elif "waystation" in level:
                result["waystations"] = result.get("waystations", 0) + 1
                result["total_systems"] += 1
            elif "citadel" in level:
                result["citadels"] += 1
                result["total_upgraded"] += 1
                result["total_systems"] += 1
            elif "starfortress" in level:
                result["star_fortresses"] += 1
                result["total_upgraded"] += 1
                result["total_systems"] += 1
            elif "starhold" in level:
                result["starholds"] += 1
                result["total_upgraded"] += 1
                result["total_systems"] += 1
            elif "starport" in level:
                result["starports"] += 1
                result["total_upgraded"] += 1
                result["total_systems"] += 1
            elif "orbital_ring" in level:
                result["orbital_rings"] += 1
                # Orbital rings don't count against starbase capacity or as systems
            elif "outpost" in level:
                result["outposts"] += 1
                result["total_systems"] += 1

        return result

    def _get_matching_session(self):
        """Return the active Rust session only if it is bound to ``self.save_path``."""
        session = _get_active_session()
        if session is not None and _session_matches_save(session, self.save_path):
            return session
        return None

    def _extract_sections_for_save(self, sections: list[str]) -> dict:
        """Extract sections via the active matching session or path-checked bridge."""
        session = self._get_matching_session()
        if session is not None:
            return session.extract_sections(list(sections))
        return extract_sections(self.save_path, list(sections))

    def _extract_sections_if_session(self, sections: list[str]) -> dict:
        """Extract sections when a session is active, avoiding cross-save contamination."""
        session = _get_active_session()
        if not session:
            return {}
        if _session_matches_save(session, self.save_path):
            return session.extract_sections(list(sections))
        return extract_sections(self.save_path, list(sections))

    def _iter_section_if_session(self, section: str, fields: list[str] | None = None):
        """Iterate a section when a session is active, avoiding cross-save contamination.

        ``fields`` leaves out the rest of each entry. A session for another save
        ignores it and returns whole entries.
        """
        session = _get_active_session()
        if not session:
            return iter(())
        if _session_matches_save(session, self.save_path):
            return session.iter_section(section, fields=fields)
        return iter_section_entries(self.save_path, section)

    def _get_starbase_mgr_cached(self) -> dict[str, dict]:
        """Extract and cache ``starbase_mgr.starbases`` once per extraction."""
        cached = getattr(self, "_starbase_mgr_cache", None)
        if cached is not None:
            return cached

        data = self._extract_sections_for_save(["starbase_mgr"])
        starbases = block(block(data.get("starbase_mgr")).get("starbases"))
        self._starbase_mgr_cache = starbases
        return starbases

    def _get_planets_section_cached(self) -> dict[str, dict]:
        """Extract and cache ``planets.planet`` once per extraction."""
        cached = getattr(self, "_planets_section_cache", None)
        if cached is not None:
            return cached

        data = self._extract_sections_for_save(["planets"])
        planets_root = block(data.get("planets"))
        planets = block(planets_root.get("planet")) if "planet" in planets_root else planets_root
        self._planets_section_cache = planets
        return planets

    def _get_galaxy_section_cached(self) -> dict:
        """Extract and cache the top-level ``galaxy`` section once per extraction."""
        cached = getattr(self, "_galaxy_section_cache", None)
        if cached is not None:
            return cached

        if not _get_active_session():
            return {}

        galaxy = block(self._extract_sections_if_session(["galaxy"]).get("galaxy"))
        self._galaxy_section_cache = galaxy
        return galaxy

    def _get_player_fleets_cached(self, fleet_ids: list[str] | set[str]) -> dict[str, dict]:
        """Batch-fetch and cache only the requested player fleets via ``get_entries``."""
        cache = getattr(self, "_player_fleets_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._player_fleets_cache = cache

        requested = [str(fid) for fid in fleet_ids]
        missing = [fid for fid in dict.fromkeys(requested) if fid not in cache]
        if missing:
            session = self._get_matching_session()
            if session is not None:
                for entry in session.get_entries("fleet", missing):
                    fid = entry.get("_key")
                    fleet = entry.get("_value")
                    if fid is not None and isinstance(fleet, dict):
                        cache[str(fid)] = fleet
        return {fid: cache[fid] for fid in requested if fid in cache}

    def _get_contacted_country_ids(self) -> set[int] | None:
        """Return country IDs the player has met, or None if untracked.

        Real Stellaris saves record ``communications=yes`` on contacted entries
        and include visibility fields (``intel_manager``, ``surveyed``,
        ``visited_objects``, ``first_contact``). Minimal synthetic saves that omit
        all contact-tracking fields return ``None`` so legacy fixtures keep working
        without false negatives.

        A treaty, rivalry or truce with the player, or a war against them, also
        counts as contact, whether or not the entry records communications.
        """
        cached = getattr(self, "_contacted_country_ids_cache", _UNSET)
        if cached is not _UNSET:
            return cached

        player_id = self.get_player_empire_id()
        player_country = self._get_player_country_entry(player_id)
        if not isinstance(player_country, dict):
            self._contacted_country_ids_cache = None
            return None

        has_tracking = any(
            key in player_country
            for key in ("intel_manager", "surveyed", "visited_objects", "first_contact")
        )
        contacted: set[int] = set()

        rm = player_country.get("relations_manager")
        if isinstance(rm, dict):
            for rel in repeated(rm.get("relation")):
                if not isinstance(rel, dict):
                    continue
                if "communications" in rel:
                    has_tracking = True
                if is_yes(rel.get("communications")) or _has_diplomatic_tie(rel):
                    with contextlib.suppress(KeyError, TypeError, ValueError):
                        contacted.add(int(rel["country"]))

        # Also check foreign countries' relation blocks pointing back at the player.
        player_id_str = str(player_id)
        for cid, country in self._get_countries_cached().items():
            if str(cid) == player_id_str or not isinstance(country, dict):
                continue
            other_rm = country.get("relations_manager")
            if not isinstance(other_rm, dict):
                continue
            for rel in repeated(other_rm.get("relation")):
                if not isinstance(rel, dict) or str(rel.get("country")) != player_id_str:
                    continue
                if "communications" in rel:
                    has_tracking = True
                if is_yes(rel.get("communications")) or _has_diplomatic_tie(rel):
                    with contextlib.suppress(TypeError, ValueError):
                        contacted.add(int(cid))
                break

        if has_tracking:
            contacted |= self._get_war_opponent_ids(player_id_str)
        result = contacted if has_tracking else None
        self._contacted_country_ids_cache = result
        return result

    def _get_war_opponent_ids(self, player_id: str) -> set[int]:
        """Return the countries on the other side of the player's active wars."""
        opponents: set[int] = set()
        for _, war in self._iter_section_if_session("war", ["attackers", "defenders"]):
            if not isinstance(war, dict):
                continue
            sides = [
                {
                    str(one(member.get("country")))
                    for member in repeated(war.get(side))
                    if isinstance(member, dict)
                }
                for side in ("attackers", "defenders")
            ]
            for ours, theirs in (sides, reversed(sides)):
                if player_id in ours:
                    opponents.update(int(cid) for cid in theirs if cid.isdigit())
        return opponents

    def _get_player_surveyed_planets(self) -> set[str]:
        """Return planet IDs surveyed by the player empire."""
        player_id = self.get_player_empire_id()
        player_country = self._get_player_country_entry(player_id)
        if not isinstance(player_country, dict):
            return set()
        return {
            str(pid)
            for pid in repeated(player_country.get("surveyed"))
            if pid is not None and str(pid) != "4294967295"
        }

    def _get_player_visited_systems(self) -> set[str] | None:
        """Return system IDs visited/surveyed/owned by the player, or None if untracked."""
        cached = getattr(self, "_player_visited_systems_cache", _UNSET)
        if cached is not _UNSET:
            return cached

        player_id = self.get_player_empire_id()
        player_country = self._get_player_country_entry(player_id)
        if not isinstance(player_country, dict):
            self._player_visited_systems_cache = None
            return None

        has_visibility = any(
            key in player_country
            for key in ("visited_objects", "surveyed", "intel_manager", "first_contact")
        )

        visited: set[str] = {
            str(sid)
            for sid in repeated(player_country.get("visited_objects"))
            if sid is not None and str(sid) != "4294967295"
        }

        # Include player-owned systems from ownership map.
        owner_map = self._get_system_owner_map()
        for sid, owner in owner_map.items():
            if owner == player_id:
                visited.add(str(sid))

        # Include systems containing surveyed planets.
        surveyed_planets = self._get_player_surveyed_planets()
        if surveyed_planets:
            planets = self._get_planets_section_cached()
            for pid in surveyed_planets:
                pdata = planets.get(pid)
                if isinstance(pdata, dict):
                    coord = pdata.get("coordinate")
                    if isinstance(coord, dict) and coord.get("origin") is not None:
                        visited.add(str(coord["origin"]))

        # Check system-level surveyed_by / visited_by / discovered_by markers even when
        # the country entry omits visibility/communications fields.
        has_system_visibility = False
        player_id_str = str(player_id)
        for sid, sdata in self._get_galactic_objects_cached().items():
            if not isinstance(sdata, dict):
                continue
            for field in ("surveyed_by", "visited_by", "discovered_by"):
                if field in sdata:
                    has_system_visibility = True
                    vals = repeated(sdata.get(field))
                    if any(str(v) == player_id_str for v in vals):
                        visited.add(str(sid))

        if (
            not has_visibility
            and not has_system_visibility
            and self._get_contacted_country_ids() is None
        ):
            self._player_visited_systems_cache = None
            return None

        self._player_visited_systems_cache = visited
        return visited

    def _get_global_flags(self) -> dict:
        """The save's global flags (`set_global_flag` in game scripts), by name.

        Events record galaxy-wide facts here under fixed names, for example
        ``ai_invasion_defeated`` or ``great_khan_dead``, so a flag's presence is an
        exact answer where searching the save for a word is a guess.
        """
        if self._global_flags is None:
            flags = self._extract_sections_if_session(["flags"]).get("flags")
            self._global_flags = flags if isinstance(flags, dict) else {}
        return self._global_flags

    def _get_countries_cached(self) -> dict[str, dict]:
        """Iterate countries section once and cache for reuse across extractors.

        Many extractors need to iterate the country section (diplomacy, fallen
        empires, crisis detection, khan detection, leviathans). This method
        ensures we only do the expensive Rust IPC iteration once per extraction.

        Returns:
            Dict mapping country ID (string) to its ``_COUNTRY_FIELDS``
        """
        if self._countries_cache is not None:
            return self._countries_cache

        if not _get_active_session():
            return {}

        self._countries_cache = {}
        for country_id, country_data in self._iter_section_if_session("country", _COUNTRY_FIELDS):
            if isinstance(country_data, dict):
                self._countries_cache[country_id] = country_data

        return self._countries_cache

    def _get_galactic_objects_cached(self) -> dict[str, dict]:
        """Iterate galactic_object section once and cache for reuse.

        Used by diplomacy (claims/systems) and military (starbases).

        Returns:
            Dict mapping system ID (string) to its ``_GALACTIC_OBJECT_FIELDS``
        """
        if self._galactic_objects_cache is not None:
            return self._galactic_objects_cache

        if not _get_active_session():
            return {}

        self._galactic_objects_cache = {}
        for system_id, system_data in self._iter_section_if_session(
            "galactic_object", _GALACTIC_OBJECT_FIELDS
        ):
            if isinstance(system_data, dict):
                self._galactic_objects_cache[system_id] = system_data

        return self._galactic_objects_cache

    def _get_fleets_cached(self) -> dict[str, dict]:
        """Iterate fleet section once and cache for reuse.

        Used by military (get_fleets, get_starbases).

        Returns:
            Dict mapping fleet ID (string) to fleet data dict
        """
        if self._fleets_cache is not None:
            return self._fleets_cache

        if not _get_active_session():
            return {}

        self._fleets_cache = {}
        for fleet_id, fleet_data in self._iter_section_if_session("fleet"):
            if isinstance(fleet_data, dict):
                self._fleets_cache[fleet_id] = fleet_data

        return self._fleets_cache

    def _get_pop_groups_cached(self) -> dict[str, dict]:
        """Iterate pop_groups section once and cache for reuse.

        Used by economy (pop statistics) and planets (species distribution).
        Before 4.0 every pop is an entry of its own in ``pop``; each is returned as
        a group of one.

        Returns:
            Dict mapping pop_group ID (string) to its ``_POP_GROUP_FIELDS``
        """
        if self._pop_groups_cache is not None:
            return self._pop_groups_cache

        if not _get_active_session():
            return {}

        self._pop_groups_cache = {}
        for group_id, group_data in self._iter_section_if_session("pop_groups", _POP_GROUP_FIELDS):
            if isinstance(group_data, dict):
                self._pop_groups_cache[group_id] = group_data

        if not self._pop_groups_cache:
            for pop_id, pop in self._iter_section_if_session("pop", _LEGACY_POP_FIELDS):
                if not isinstance(pop, dict):
                    continue
                category = pop.get("category")
                if category and "job" not in pop:
                    # 4.x gives the unemployed of each stratum a category of their own.
                    category = f"{category}_unemployment"
                self._pop_groups_cache[pop_id] = {
                    "happiness": pop.get("happiness"),
                    "key": {"species": pop.get("species"), "category": category},
                    "planet": pop.get("planet"),
                    "size": "1",
                }

        return self._pop_groups_cache

    def _get_country_names_map(self) -> dict:
        """Build a mapping of country ID -> country name for all empires.

        This method is cached - the expensive parsing is only done once per
        extraction session. Late-game saves can have 300+ countries including
        primitives, pirates, marauders, caravaneers, fallen/awakened empires, etc.

        Uses cached country section data for efficiency.

        Returns:
            Dict mapping integer country IDs to their empire names
        """
        # Return cached result if available
        if self._country_names is not None:
            return self._country_names

        country_names = {}

        for country_id_str, country_data in self._get_countries_cached().items():
            country_id = int(country_id_str)
            name_block = country_data.get("name")

            if name_block is None:
                continue

            country_names[country_id] = self.resolve_name(
                name_block, default="Unknown Empire", context="country"
            ).display

        self._country_names = country_names
        return self._country_names

    def _get_country_authorities_map(self) -> dict:
        """Build a mapping of country ID -> government authority for all empires.

        This method is cached - the expensive parsing is only done once per
        extraction session. Authority values indicate government type:
        - "auth_corporate" = Megacorp
        - "auth_machine_intelligence" = Machine Intelligence
        - "auth_hive_mind" = Hive Mind
        - "auth_democratic", "auth_oligarchic", "auth_dictatorial", "auth_imperial" = Standard empires

        Uses cached country section data for efficiency.

        Returns:
            Dict mapping integer country IDs to their government authority string
        """
        # Return cached result if available
        if self._country_authorities is not None:
            return self._country_authorities

        country_authorities = {}

        for country_id_str, country_data in self._get_countries_cached().items():
            country_id = int(country_id_str)

            # Authority is nested under government.authority
            government = country_data.get("government")
            if not isinstance(government, dict):
                continue

            authority = government.get("authority")
            if authority and isinstance(authority, str):
                country_authorities[country_id] = authority

        self._country_authorities = country_authorities
        return self._country_authorities

    def _get_country_ethics_map(self) -> dict:
        """Build a mapping of country ID -> ethics list for all empires.

        This method is cached - the expensive parsing is only done once per
        extraction session. Ethics values are cleaned (``ethic_`` prefix stripped)
        to match the format used by the player identity extractor.

        Uses cached country section data for efficiency.

        Returns:
            Dict mapping integer country IDs to a list of ethic strings,
            e.g. ``{0: ["fanatic_xenophile", "militarist"]}``
        """
        if self._country_ethics is not None:
            return self._country_ethics

        country_ethics: dict[int, list[str]] = {}

        for country_id_str, country_data in self._get_countries_cached().items():
            country_id = int(country_id_str)

            cleaned = [e.replace("ethic_", "") for e in ethics_of(country_data)]
            if cleaned:
                country_ethics[country_id] = cleaned

        self._country_ethics = country_ethics
        return self._country_ethics

    def _clean_localization_key(self, key: str) -> str:
        """Clean up a localization key to a readable name.

        Handles common prefixes like NAME_, SPEC_, PRESCRIPTED_, etc.

        Args:
            key: Raw localization key (e.g., "NAME_Sol", "SPEC_Human")

        Returns:
            Cleaned up readable name (e.g., "Sol", "Human")
        """
        return self.resolve_name(key, default=key, context="generic").display

    def resolve_name(
        self,
        value: object,
        *,
        default: str = "Unknown",
        context: str = "generic",
    ) -> ResolvedName:
        """Resolve a display name from a raw key / name block / literal.

        This is the single entrypoint for name resolution across extractors.
        """
        # Narrow context to supported literals at runtime (avoid importing typing in hot paths)
        ctx = (
            context
            if context in {"generic", "planet", "country", "species", "fleet"}
            else "generic"
        )
        return _resolve_name(value, default=default, context=ctx)  # type: ignore[arg-type]

    def _get_planet_names_map(self) -> dict:
        """Build a mapping of planet ID -> planet name for all planets.

        This method is cached - the expensive parsing is only done once per
        extraction session.

        Uses Rust extract_sections for parsing (session mode required).

        Returns:
            Dict mapping planet ID (as string) to planet name
        """
        # Return cached result if available
        if self._planet_names is not None:
            return self._planet_names

        planet_names = {}
        planets = self._get_planets_section_cached()

        for planet_id, planet_data in planets.items():
            if not isinstance(planet_data, dict):
                continue

            name_block = planet_data.get("name")
            if name_block is None:
                continue

            # Handle different name formats
            if isinstance(name_block, (str, dict)):
                planet_names[planet_id] = self.resolve_name(
                    name_block, default="Unknown Planet", context="planet"
                ).display

        self._planet_names = planet_names
        return self._planet_names

    def _resolve_template_name_from_rust(self, name_block: dict) -> str:
        """Resolve a template name from Rust-parsed name block.

        Args:
            name_block: Dict with 'key' and 'variables' fields

        Returns:
            Resolved human-readable name
        """
        return self.resolve_name(name_block, default="Unknown Empire", context="country").display

    def _analyze_player_fleets(self, fleet_ids: list[str], max_to_analyze: int = 1500) -> dict:
        """Analyze player's fleet IDs using Rust session get_entries.

        This distinguishes between:
        - Starbases (station=yes)
        - Military fleets (non-station, military_power > 0)
        - Civilian fleets (science ships, construction ships, transports)

        Uses direct batch lookup instead of iterating all fleets. Benefits:
        - Fetches only owned fleets (200 IDs) instead of iterating 10K+ fleets
        - No 100KB block size limits (complete fleet data)
        - No regex parsing errors on nested structures
        - Much faster via direct Rust session get_entries call

        Args:
            fleet_ids: List of fleet ID strings from player's country block
            max_to_analyze: Max fleets to analyze in detail (for performance)

        Returns:
            Dict with categorized fleet counts and details

        Raises:
            ParserError: If no active Rust session
        """
        session = _get_active_session()
        if not session:
            raise ParserError("No active Rust session - session mode required")

        result = {
            "total_fleet_ids": len(fleet_ids),
            "starbase_count": 0,
            "military_fleet_count": 0,
            "civilian_fleet_count": 0,
            "military_ships": 0,
            "total_military_power": 0.0,
            "military_fleets": [],
        }

        # Use cached targeted fetch to read only owned fleets directly (not all 10K+ fleets)
        # Limit to max_to_analyze for performance in huge saves
        ids_to_fetch = [str(fid) for fid in fleet_ids[:max_to_analyze]]
        fleets_by_id = self._get_player_fleets_cached(ids_to_fetch)

        for fid in ids_to_fetch:
            fleet = fleets_by_id.get(fid)

            # P010: entry might be string "none" for deleted entries
            if not isinstance(fleet, dict):
                continue

            # Classify by ship_class (4.x) with a legacy fallback. In 4.x saves
            # starbases have ship_class=shipclass_starbase and no station flag.
            fleet_kind = classify_owned_fleet(fleet)

            # Get ship count from ships list/dict
            ships = fleet.get("ships", [])
            if isinstance(ships, (list, dict)):
                ship_count = len(ships)
            else:
                ship_count = 0

            # Get military power
            mp_raw = fleet.get("military_power")
            try:
                mp = float(mp_raw) if mp_raw is not None else 0.0
            except (ValueError, TypeError):
                mp = 0.0

            if fleet_kind == "starbase":
                result["starbase_count"] += 1
            elif fleet_kind == "military":
                result["military_fleet_count"] += 1
                result["military_ships"] += ship_count
                result["total_military_power"] += mp

                # Extract fleet name
                fleet_name = self._extract_fleet_name_from_data(fleet, fid)

                result["military_fleets"].append(
                    {
                        "id": fid,
                        "name": fleet_name,
                        "ships": ship_count,
                        "military_power": round(mp, 0),
                    }
                )
            else:
                result["civilian_fleet_count"] += 1

        # Add estimation note if we limited the analysis
        if len(fleet_ids) > max_to_analyze:
            ratio = len(fleet_ids) / max_to_analyze
            result["starbase_count"] = int(result["starbase_count"] * ratio)
            result["military_fleet_count"] = int(result["military_fleet_count"] * ratio)
            result["civilian_fleet_count"] = int(result["civilian_fleet_count"] * ratio)
            result["_note"] = f"Estimated from {max_to_analyze} of {len(fleet_ids)} fleet IDs"

        return result

    def _extract_fleet_name_from_data(self, fleet: dict, fid: str) -> str:
        """Extract fleet name from parsed fleet data structure."""
        name_data = fleet.get("name")

        if not name_data:
            return f"Fleet {fid}"

        return self.resolve_name(name_data, default=f"Fleet {fid}", context="fleet").display

    def _get_species_names(self) -> dict:
        """Build a mapping of species IDs to their display names (cached).

        Uses Rust extract_sections for parsing (session mode required).

        Returns:
            Dict mapping species ID (as string) to species name
        """
        cached = getattr(self, "_species_names_cache", None)
        if cached is not None:
            return cached

        sections = extract_sections(self.gamestate_path, ["species_db"])
        species_db = sections.get("species_db", {})
        species_names = {}
        if isinstance(species_db, dict):
            for species_id, data in species_db.items():
                if not isinstance(data, dict):
                    continue
                # Pass full name block (including template variables) to resolve_name.
                name = data.get("name")
                if name is not None and name != "":
                    resolved = self.resolve_name(
                        name, default="", context="species"
                    ).display.strip()
                    if resolved:
                        species_names[species_id] = resolved
                        continue
                if data.get("class"):
                    # Fallback to class name
                    species_names[species_id] = self.resolve_name(
                        data["class"], default=f"Species {species_id}", context="species"
                    ).display
        self._species_names_cache = species_names
        return species_names

    def _get_player_colony_resolution(self) -> ColonyResolution:
        """Resolve player colonies and their planet/ship carriers once per save."""
        cached = getattr(self, "_player_colony_resolution_cache", None)
        if cached is not None:
            return cached

        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for colony resolution")

        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id) or {}
        data = session.extract_sections(["colony", "colonies", "ship_colonies", "planets"])
        # Pegasus serializes the top-level collection as singular ``colony``.
        # Keep the plural fallback for synthetic/transitional parser shapes.
        colonies_section = data.get("colony") or data.get("colonies", {})
        ship_colonies = data.get("ship_colonies", {})
        if not ship_colonies and isinstance(country, dict):
            ship_colonies = country.get("ship_colonies", {})
        planets_section = data.get("planets", {})
        if getattr(self, "_planets_section_cache", None) is None and isinstance(
            planets_section, dict
        ):
            planets_inner = (
                block(planets_section.get("planet"))
                if "planet" in planets_section
                else planets_section
            )
            self._planets_section_cache = planets_inner

        # A late-game save can contain thousands of ships. Colony records carry
        # their carrier IDs, so fetch only candidate ship records for player colonies.
        ship_ids = candidate_carrier_ids(
            colonies_section,
            ship_colonies,
            country=country if isinstance(country, dict) else None,
            player_id=player_id,
        )
        ships: dict[str, dict] = {}
        if ship_ids:
            for entry in session.get_entries("ships", ship_ids):
                ship_id = entry.get("_key")
                ship = entry.get("_value")
                if ship_id is not None and isinstance(ship, dict):
                    ships[str(ship_id)] = ship

        resolution = resolve_player_colonies(
            country=country if isinstance(country, dict) else {},
            player_id=player_id,
            colonies_section=colonies_section,
            planets_section=planets_section,
            ships_section=ships,
            ship_colonies=ship_colonies,
        )
        for warning in resolution.warnings:
            logger.warning("Colony compatibility: %s", warning)

        self._player_colony_resolution_cache = resolution
        return resolution

    def _get_player_planet_ids(self) -> list[str]:
        """Return physical planet carrier IDs for the player's colonies."""
        return [
            ref.carrier_id
            for ref in self._get_player_colony_resolution().refs
            if ref.carrier_type == "planet" and ref.carrier_id is not None
        ]

    def _get_player_colony_ids(self) -> list[str]:
        """Return the player's colony IDs in the pop_group id space.

        In 4.4+ this is the ID of a separate Colony record; before 4.4 it is
        identical to the planet ID. Pop groups continue to store this value in
        their legacy-named ``planet`` field.
        """
        if _get_active_session():
            return [ref.colony_id for ref in self._get_player_colony_resolution().refs]

        # Preserve the lightweight helper contract used by unit doubles and the
        # legacy regex path. Full 4.4 carrier resolution requires session mode.
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id)
        if isinstance(country, dict):
            for field in ("owned_planets", "controlled_colonies"):
                ids = country.get(field)
                if isinstance(ids, list) and ids:
                    return [str(value) for value in ids]
        return [str(value) for value in self._get_player_planet_ids()]

    def _get_pop_ids_for_planets(self, planet_ids: list[str]) -> list[str]:
        """Get all pop IDs from the specified planets.

        Uses Rust extract_sections for parsing (session mode required).

        Args:
            planet_ids: List of planet ID strings to get pops from

        Returns:
            List of pop ID strings
        """
        pop_ids = []
        requested_ids = {str(planet_id) for planet_id in planet_ids}
        for ref in self._get_player_colony_resolution().refs:
            if ref.colony_id not in requested_ids and ref.carrier_id not in requested_ids:
                continue
            pop_jobs = ref.colony.get("pop_jobs", ref.carrier.get("pop_jobs", []))
            if isinstance(pop_jobs, list):
                pop_ids.extend(pop_jobs)

        return pop_ids

    def _strip_previews(self, data: dict) -> dict:
        """Remove raw_data_preview fields to reduce context size.

        Args:
            data: Dictionary that may contain preview fields

        Returns:
            Dictionary with preview fields removed
        """
        if not isinstance(data, dict):
            return data
        return {k: v for k, v in data.items() if "preview" not in k.lower()}
