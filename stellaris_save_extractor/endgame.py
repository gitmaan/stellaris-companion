from __future__ import annotations

import contextlib
import logging
import re

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session

from .game_vocabulary import (
    CRISES_WITH_WARNING,
    CRISIS_COUNTRY_TYPES,
    CRISIS_FLAGS,
    KHAN_COUNTRY_TYPE,
    KHAN_DEAD_FLAG,
    KHAN_RISEN_FLAG,
    LGATE_OPENED_FLAG,
    MARAUDER_COUNTRY_TYPES,
    MID_GAME_CRISES,
)
from .save_values import block, is_yes, one, repeated, text

logger = logging.getLogger(__name__)

_PLAYER_CRISIS_PERKS = {
    "ap_become_the_crisis": "galactic_nemesis",
    "ap_cosmogenesis": "cosmogenesis",
    "ap_behemoths": "behemoth_fury",
    "ap_galactic_hyperthermia": "galactic_hyperthermia",
}

# What each path collects to unlock its levels (`crisis_currency` in common/crisis_paths).
_CRISIS_CURRENCIES = {
    "galactic_nemesis": "menace",
    "cosmogenesis": "advanced_logic",
    "behemoth_fury": "feral_insight",
    "galactic_hyperthermia": "entropy_crystals",
}
_CRISIS_LEVEL = re.compile(r"_level_(\d+)$")


class EndgameMixin:
    """Extractors for endgame content: Crisis, L-Gates, Become the Crisis."""

    def get_crisis_status(self) -> dict:
        """Get the mid-game or end-game crisis in progress, and the crises already beaten.

        Returns:
            Dict with:
              - crisis_active: Whether a crisis is in progress
              - crisis_type: The crisis (prethoryn, contingency, gray_tempest, ...)
              - crisis_types_detected: Every crisis in progress
              - crisis_countries: Crisis faction country IDs
              - crises_defeated: Crises the galaxy has already beaten
              - player_crisis_kills: Crisis ships and armies the player has killed
        """
        return self._get_crisis_status_rust()

    def _get_crisis_status_rust(self) -> dict:
        """Read the crisis from crisis country types and the game's crisis flags."""
        if not _get_active_session():
            raise ParserError("Rust session required for get_crisis_status")

        flags = self._get_global_flags()
        crisis_countries = []
        active = set()
        with_fleets = set()
        for country_id, country_data in self._get_countries_cached().items():
            crisis_name = CRISIS_COUNTRY_TYPES.get(
                text(country_data.get("country_type")) or text(country_data.get("type"))
            )
            if crisis_name:
                crisis_countries.append({"country_id": int(country_id), "type": crisis_name})
                active.add(crisis_name)
                fleets = block(country_data.get("fleets_manager")).get("owned_fleets")
                if repeated(fleets):
                    with_fleets.add(crisis_name)

        defeated = []
        for crisis_name, (arrived, running, beaten) in CRISIS_FLAGS.items():
            if beaten is None:
                # Nothing records the end: it runs while its flag is set and it has fleets.
                if not (running in flags and crisis_name in with_fleets):
                    active.discard(crisis_name)
            elif beaten in flags:
                defeated.append(crisis_name)
                # Leftover fleets of a beaten crisis are not a crisis in progress.
                active.discard(crisis_name)
                if crisis_name == "unbidden":
                    # The game sets this flag once all three Extradimensional factions are gone.
                    active -= {"aberrant", "vehement"}
            elif running and running in flags:
                active.add(crisis_name)
            elif arrived and arrived in flags:
                if crisis_name in CRISES_WITH_WARNING:
                    # Only the first signs so far; the invasion itself comes later.
                    active.discard(crisis_name)
                else:
                    active.add(crisis_name)
        crisis_countries = [c for c in crisis_countries if c["type"] in active]

        result = {
            "crisis_active": bool(active),
            "crisis_type": next(
                (name for name in ("prethoryn", "contingency", "unbidden") if name in active),
                min(active, key=lambda name: (name in MID_GAME_CRISES, name), default=None),
            ),
            "crisis_types_detected": sorted(active),
            "crisis_countries": crisis_countries,
            "crises_defeated": defeated,
            "player_crisis_kills": 0,
        }

        player_data = self._get_player_country_entry(self.get_player_empire_id())
        if isinstance(player_data, dict) and player_data.get("crisis_kills") is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["player_crisis_kills"] = int(float(one(player_data["crisis_kills"])))

        return result

    def get_lgate_status(self) -> dict:
        """Get L-Gate and L-Cluster status.

        Tracks L-Gate insights collected and whether the L-Cluster has been opened.

        Requires Rust session mode for extraction.

        Returns:
            Dict with:
              - lgate_enabled: Whether L-Gates exist in this galaxy
              - insights_collected: Number of L-Gate insights (from tech_repeatable_lcluster_clue)
              - insights_required: Usually 7 to open
              - lgate_opened: Whether L-Cluster has been accessed
              - activation_researched: Whether the L-Gate activation technology is researched
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_lgate_status")

        result = {
            "lgate_enabled": False,
            "insights_collected": 0,
            "insights_required": 7,  # Standard requirement
            "lgate_opened": False,
            "activation_researched": False,
        }

        # Read lgate_enabled directly from cached galaxy section instead of walking the full DOM.
        galaxy = self._get_galaxy_section_cached()
        lgate_raw = galaxy.get("lgate_enabled") if isinstance(galaxy, dict) else None
        if is_yes(lgate_raw):
            result["lgate_enabled"] = True
        elif text(lgate_raw).lower() == "no":
            result["lgate_enabled"] = False
            return result  # No point checking further

        # Get player's L-Gate insights from the researched technologies
        player_id = self.get_player_empire_id()

        # Insights are levels of a repeatable technology, stored with the other
        # researched technologies as technology/level pairs.
        researched = self._get_researched_technology_levels(player_id)
        result["insights_collected"] = researched.get("tech_repeatable_lcluster_clue", 0)
        result["activation_researched"] = "tech_lgate_activation" in researched

        result["lgate_opened"] = LGATE_OPENED_FLAG in self._get_global_flags()

        return result

    def get_menace(self) -> dict:
        """Get player Crisis path status (Galactic Nemesis, Cosmogenesis, etc.).

        Requires Rust session mode for extraction.

        Returns:
            Dict with:
              - has_crisis_perk: Whether player has a player crisis ascension perk
              - crisis_path: Identified crisis path name (if any)
              - crisis_currency: What the path collects (menace, advanced_logic, ...)
              - menace_level: Amount of it collected (None when not recorded)
              - crisis_level: Crisis ascension tier (0-5, None when not recorded)
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_menace")

        result: dict = {
            "has_crisis_perk": False,
            "crisis_path": None,
            "menace_level": 0,
            "crisis_level": 0,
        }

        player_id = self.get_player_empire_id()
        country_data = self._get_player_country_entry(player_id)

        if not isinstance(country_data, dict):
            return result

        # Check for any player crisis ascension perk
        ascension_perks = [
            p for p in repeated(country_data.get("ascension_perks")) if isinstance(p, str)
        ]
        for perk, path_name in _PLAYER_CRISIS_PERKS.items():
            if perk in ascension_perks:
                result["has_crisis_perk"] = True
                result["crisis_path"] = path_name
                break

        # If they have a crisis perk, look for menace / crisis level tracking
        if result["has_crisis_perk"]:
            # A value the save does not record is unknown, not zero.
            result["menace_level"] = result["crisis_level"] = None
            currency = _CRISIS_CURRENCIES[result["crisis_path"]]
            result["crisis_currency"] = currency
            menace = country_data.get("menace")
            if menace is None:
                economy = block(block(country_data.get("modules")).get("standard_economy_module"))
                menace = block(economy.get("resources")).get(currency)
            if menace is not None:
                with contextlib.suppress(ValueError, TypeError):
                    result["menace_level"] = int(float(one(menace)))

            crisis_level = country_data.get("crisis_level")
            if crisis_level is None:
                # Every unlocked level is listed, such as crisis_cosmogenesis_level_2.
                unlocked = repeated(block(country_data.get("crisis_progression")).get("level"))
                levels = [_CRISIS_LEVEL.search(text(name)) for name in unlocked]
                crisis_level = max((int(level[1]) for level in levels if level), default=None)
            if crisis_level is not None:
                with contextlib.suppress(ValueError, TypeError):
                    result["crisis_level"] = int(float(one(crisis_level)))

        return result

    def get_great_khan(self, *, include_uncontacted: bool = False) -> dict:
        """Get Great Khan / Marauder status.

        The Great Khan is a mid-game crisis where marauder clans unify under
        a single leader and begin conquering the galaxy.

        Requires Rust session mode for extraction.

        Args:
            include_uncontacted: If False (default), gate dormant marauder counts
                on contact when contact tracking is present in the save.

        Returns:
            Dict with:
              - marauders_present: Whether visible marauder empires exist
              - marauder_count: Number of visible marauder factions
              - khan_risen: Whether the Great Khan has spawned
              - khan_status: Current state (active, defeated, etc.)
              - khan_country_id: Country ID of the Khan's empire if active
        """
        return self._get_great_khan_rust(include_uncontacted=include_uncontacted)

    def _get_great_khan_rust(self, *, include_uncontacted: bool = False) -> dict:
        """Read the Great Khan's state from marauder country types and the Khan's flags."""
        if not _get_active_session():
            raise ParserError("Rust session required for get_great_khan")

        flags = self._get_global_flags()
        contacted_ids = None if include_uncontacted else self._get_contacted_country_ids()
        marauder_count = 0
        horde_id = None
        for country_id, country_data in self._get_countries_cached().items():
            ctype = text(country_data.get("country_type")) or text(country_data.get("type"))
            if ctype in MARAUDER_COUNTRY_TYPES:
                if contacted_ids is not None:
                    try:
                        if int(country_id) not in contacted_ids:
                            continue
                    except (ValueError, TypeError):
                        continue
                marauder_count += 1
            elif ctype == KHAN_COUNTRY_TYPE:
                with contextlib.suppress(ValueError, TypeError):
                    horde_id = int(country_id)

        dead = KHAN_DEAD_FLAG in flags
        risen = dead or KHAN_RISEN_FLAG in flags
        result = {
            "marauders_present": marauder_count > 0 or (risen and horde_id is not None),
            "marauder_count": marauder_count,
            "khan_risen": risen,
            "khan_status": "defeated" if dead else ("active" if risen else None),
            "khan_country_id": None,
            "khan_empire_name": None,
        }
        if risen and not dead and horde_id is not None:
            result["khan_country_id"] = horde_id
            result["khan_empire_name"] = self._get_country_names_map().get(
                horde_id, f"Khan Empire {horde_id}"
            )
        return result
