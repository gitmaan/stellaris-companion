"""Willpower state: Ideologies, Fanatic Factions, Cultural Envoys and Force of Will.

The Willpower expansion (4.6+) keeps the galaxy's Ideologies in one section and
each empire's own standing in its country entry. A save without the expansion has
neither, and nothing here is reported for it.

Layouts confirmed in real 4.6.2 saves:

- ``ideologies.ideologies.<id>``: ``type`` (the ethic), ``name``, ``custodian``
  (the Ideological Authority), ``adopting_countries``, ``tenet_info[].tenet``
- ``tenets.<id>``: ``type``, ``tier``
- ``country.<id>.modules.standard_ideology_module``: ``adopted_ideology``,
  ``active_tenets``, ``value`` (Ideological Strength),
  ``past_monthly_strength_momenta``, ``intel.<ideology id>.intel``
- ``country.<id>.crisis_progression``: ``path``, ``level``, ``objective``
- ``pop_factions.<id>``: ``is_faction_fanatic``, ``ideology``
- ``fleet.<id>``: ``ship_class``, ``current_order.cultural_envoy_convert_order``
- ``ships.<id>.leader``: the Official aboard, absent when there is none
- ``megastructures.<id>``: ``type`` (``galactic_halls_*``), ``modules``

Scales and thresholds come from the game's own definitions
(``common/defines/00_defines.txt``, ``11_scripted_variables_forceofwill.txt``).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from stellaris_companion.rust_bridge import ParserError, _get_active_session

from .save_values import block, is_yes, one, repeated, text

logger = logging.getLogger(__name__)

STRENGTH_MAX = 1000  # @ideological_strength_max_value
# The game's Momentum covers this many months (IDEOLOGICAL_MOMENTUM_MONTHS_COUNT).
MOMENTUM_MONTHS = 120
# Below full intel the game shows some of a foreign Ideology and hides the rest. Which
# facts each lower level shows is not in the game's data files, so its Tenets and its
# Authority's Strength are only reported at full intel (IDEOLOGY_INTEL_FULL).
FULL_INTEL = 100
LOW_INTEL = 10  # IDEOLOGY_INTEL_LOW: below this the game shows nothing

CULTURAL_ENVOY_CLASS = "shipclass_cultural_envoy"
CONVERT_ORDER = "cultural_envoy_convert_order"
GALACTIC_HALL_PREFIX = "galactic_halls"
FORCE_OF_WILL_PATH = "force_of_will_path"
FORCE_OF_WILL_LEVELS = 5
_FORCE_OF_WILL_LEVEL = re.compile(r"^crisis_force_of_will_level_(\d+)$")

_NULL_ID = "4294967295"
_ETHICS = frozenset(
    {
        "authoritarian",
        "egalitarian",
        "materialist",
        "militarist",
        "pacifist",
        "spiritualist",
        "xenophile",
        "xenophobe",
    }
)


def _id(value: Any) -> str | None:
    """A reference to another entry; None when absent, ``none`` or the null ID."""
    value = one(value)
    if value is None or isinstance(value, (dict, list)):
        return None
    reference = str(value)
    return reference if reference.isdigit() and reference != _NULL_ID else None


def _number(value: Any, digits: int = 2) -> float | None:
    try:
        return round(float(one(value)), digits)
    except (TypeError, ValueError):
        return None


class IdeologyMixin:
    """Extract Willpower state from the player's point of view."""

    def get_ideology_state(self) -> dict[str, Any]:
        """Return the player's Willpower state, or ``{}`` when the save has none.

        ``followed`` is None while the player follows no Ideology. Empires the player
        has not met are never named, here or in the counts.
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_ideology_state")

        sections = session.extract_sections(["ideologies", "tenets"])
        ideologies = {
            str(key): value
            for key, value in block(block(sections.get("ideologies")).get("ideologies")).items()
            if isinstance(value, dict)
        }
        player_id = self.get_player_empire_id()
        country = self._get_player_country_entry(player_id) or {}
        module = self._ideology_module(country)
        force_of_will = self._force_of_will(country)
        if not ideologies and not force_of_will:
            # The player founds the first Ideology through one of these.
            factions = (
                self._fanatic_factions(session, {}, player_id)
                if "Willpower" in self.get_metadata().get("required_dlcs", [])
                else []
            )
            return {"followed": None, "fanatic_factions": factions} if factions else {}

        followed_id = _id(module.get("adopted_ideology"))
        tenets = block(sections.get("tenets"))
        followed = ideologies.get(followed_id) if followed_id else None
        result: dict[str, Any] = {
            "followed": self._followed_ideology(followed, tenets, module, player_id)
            if followed
            else None,
            "other_ideologies": self._other_ideologies(
                session,
                {key: value for key, value in ideologies.items() if key != followed_id},
                tenets,
                module,
                player_id,
            ),
        }
        if force_of_will:
            result["force_of_will"] = force_of_will
        for key, read in (
            ("fanatic_factions", lambda: self._fanatic_factions(session, ideologies, player_id)),
            ("cultural_envoys", lambda: self._cultural_envoys(session, country)),
            ("galactic_halls", lambda: self._galactic_halls(session, player_id)),
        ):
            try:
                result[key] = read()
            except Exception as exc:  # one unreadable part must not hide the others
                logger.warning("Willpower extraction of %s failed: %s", key, exc)
                result.setdefault("unavailable", []).append(key)
        return result

    @staticmethod
    def _ideology_module(country: Any) -> dict[str, Any]:
        modules = block(country.get("modules")) if isinstance(country, dict) else {}
        return block(modules.get("standard_ideology_module"))

    @staticmethod
    def _ideology_ethics(ideology: dict[str, Any]) -> dict[str, str | None]:
        """An Ideology's ethic. Xenophobe ones also have a second: ``xenophobe_militarist``."""
        kind = text(ideology.get("type"))
        ethic, _, secondary = kind.partition("_")
        if ethic not in _ETHICS or secondary not in _ETHICS:
            ethic, secondary = kind, ""  # a name of several words, not two ethics
        return {"ethic": ethic or None, **({"secondary_ethic": secondary} if secondary else {})}

    def _ideology_name(self, ideology: dict[str, Any]) -> str:
        ethic = text(ideology.get("type")).replace("_", " ").title()
        default = f"{ethic} Ideology".strip()
        return self.resolve_name(one(ideology.get("name")), default=default).display

    def _empire_label(self, country_id: str | None, player_id: int) -> str | None:
        """An empire's name when it is the player or an empire they have met."""
        if country_id is None:
            return None
        contacted = self._get_contacted_country_ids()
        number = int(country_id)
        if number != player_id and contacted is not None and number not in contacted:
            return None
        return self._get_country_names_map().get(number)

    def _followers(self, ideology: dict[str, Any], player_id: int) -> list[str]:
        """The other empires known to follow an Ideology."""
        names = []
        for value in repeated(ideology.get("adopting_countries")):
            country_id = _id(value)
            if country_id is not None and int(country_id) != player_id:
                name = self._empire_label(country_id, player_id)
                if name:
                    names.append(name)
        return names

    @staticmethod
    def _tenets(references: Any, tenets: dict[str, Any]) -> list[dict[str, Any]]:
        found = []
        for reference in references:
            tenet = block(tenets.get(reference or ""))
            kind = text(tenet.get("type"))
            if kind:
                tier = _number(tenet.get("tier"), 0)
                found.append(
                    {"id": reference, "type": kind, "tier": int(tier) if tier is not None else None}
                )
        return found

    def _ideology_tenets(
        self, ideology: dict[str, Any], tenets: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return self._tenets(
            [
                _id(info.get("tenet"))
                for info in repeated(ideology.get("tenet_info"))
                if isinstance(info, dict)
            ],
            tenets,
        )

    @staticmethod
    def _momentum(module: dict[str, Any]) -> float | None:
        """The game's Momentum: the monthly gains and losses of the last 10 years.

        This is not the difference between two Strength values. An empire at full
        Strength can spend 250 of it through the Ideological Leverage policy, and the
        game leaves that out of Momentum.
        """
        months = [
            _number(value, 5) for value in repeated(module.get("past_monthly_strength_momenta"))
        ]
        known = [value for value in months if value is not None][-MOMENTUM_MONTHS:]
        return round(sum(known), 1) if known else None

    def _followed_ideology(
        self,
        ideology: dict[str, Any],
        tenets: dict[str, Any],
        module: dict[str, Any],
        player_id: int,
    ) -> dict[str, Any]:
        authority = _id(ideology.get("custodian"))
        active = {_id(value) for value in repeated(module.get("active_tenets"))}
        monthly = [
            value
            for value in (
                _number(item) for item in repeated(module.get("past_monthly_strength_momenta"))
            )
            if value is not None
        ]
        return {
            "name": self._ideology_name(ideology),
            **self._ideology_ethics(ideology),
            "player_is_authority": authority is not None and int(authority) == player_id,
            "authority": self._empire_label(authority, player_id),
            "other_followers": self._followers(ideology, player_id),
            "strength": {
                "current": _number(module.get("value")),
                "maximum": STRENGTH_MAX,
                "last_month_change": monthly[-1] if monthly else None,
            },
            "momentum": self._momentum(module),
            "tenets": [
                {"type": tenet["type"], "tier": tenet["tier"], "active": tenet["id"] in active}
                for tenet in self._ideology_tenets(ideology, tenets)
            ],
        }

    def _other_ideologies(
        self,
        session: Any,
        ideologies: dict[str, dict[str, Any]],
        tenets: dict[str, Any],
        module: dict[str, Any],
        player_id: int,
    ) -> list[dict[str, Any]]:
        """Foreign Ideologies the player has intel on, with what that intel shows."""
        intel_by_id = block(module.get("intel"))
        found = []
        for key, ideology in ideologies.items():
            # Not rounded up: 99.6 does not show yet what full intel shows.
            intel = _number(block(intel_by_id.get(key)).get("intel"), 4)
            if not intel or intel < LOW_INTEL:
                continue
            authority = _id(ideology.get("custodian"))
            entry: dict[str, Any] = {
                "name": self._ideology_name(ideology),
                **self._ideology_ethics(ideology),
                "intel": int(intel),
                "authority": self._empire_label(authority, player_id),
                "known_followers": self._followers(ideology, player_id),
            }
            if intel >= FULL_INTEL:
                entry["tenets"] = [
                    {"type": tenet["type"], "tier": tenet["tier"]}
                    for tenet in self._ideology_tenets(ideology, tenets)
                ]
                if entry["authority"]:
                    holders = session.get_entries("country", [str(authority)], ["modules"])
                    holder = holders[0] if holders else {}
                    strength = _number(self._ideology_module(holder).get("value"))
                    if strength is not None:
                        entry["authority_strength"] = strength
            found.append(entry)
        return found

    def _fanatic_factions(
        self, session: Any, ideologies: dict[str, dict[str, Any]], player_id: int
    ) -> list[dict[str, Any]]:
        """Fanatic Factions inside the player's empire and the Ideology each supports."""
        own_id = _id(
            self._ideology_module(self._get_player_country_entry(player_id)).get("adopted_ideology")
        )
        found = []
        for _, faction in session.iter_section(
            "pop_factions",
            fields=[
                "country",
                "ideology",
                "is_faction_fanatic",
                "name",
                "type",
                "support_percent",
                "faction_approval",
            ],
        ):
            if not isinstance(faction, dict) or not is_yes(faction.get("is_faction_fanatic")):
                continue
            if _id(faction.get("country")) != str(player_id):
                continue
            ideology_id = _id(faction.get("ideology"))
            ideology = ideologies.get(ideology_id or "")
            support = _number(faction.get("support_percent"), 5)
            # The save leaves out an approval of 0.
            approval = _number(faction.get("faction_approval"), 5) or 0.0
            found.append(
                {
                    "name": self.resolve_name(
                        one(faction.get("name")), default="Fanatic Faction"
                    ).display,
                    "type": text(faction.get("type")) or None,
                    "ideology": self._ideology_name(ideology) if ideology else None,
                    "supports_our_ideology": ideology_id is not None and ideology_id == own_id,
                    "support_percent": round(support * 100, 1) if support is not None else None,
                    "approval_percent": round(approval * 100, 1),
                }
            )
        found.sort(key=lambda faction: -(faction["support_percent"] or 0))
        return found

    def _cultural_envoys(self, session: Any, country: dict[str, Any]) -> dict[str, Any]:
        """The player's Cultural Envoy ships: who has an Official and who is converting."""
        fleets = self._get_player_fleets_cached(self._get_owned_fleet_ids_from_entry(country))
        envoys = {
            fleet_id: fleet
            for fleet_id, fleet in fleets.items()
            if text(fleet.get("ship_class")) == CULTURAL_ENVOY_CLASS
        }
        ship_ids = [
            ship_id
            for fleet in envoys.values()
            for value in repeated(fleet.get("ships"))
            if (ship_id := _id(value)) is not None
        ]
        ships = {
            str(entry["_key"]): entry["_value"]
            for entry in (session.get_entries("ships", ship_ids) if ship_ids else [])
            if isinstance(entry.get("_value"), dict)
        }
        listed = []
        for fleet in envoys.values():
            order = block(block(fleet.get("current_order")).get(CONVERT_ORDER))
            target = self._envoy_target(session, _id(order.get("colony"))) if order else None
            for value in repeated(fleet.get("ships")):
                ship = ships.get(_id(value) or "")
                if ship is None:
                    continue
                listed.append(
                    {
                        "name": self.resolve_name(
                            one(ship.get("name")), default="Cultural Envoy", context="fleet"
                        ).display,
                        "system": self._ship_system_name(ship),
                        "has_official": _id(ship.get("leader")) is not None,
                        "converting": bool(order),
                        **({"target": target} if target else {}),
                    }
                )
        return {
            "count": len(listed),
            "without_official": sum(not envoy["has_official"] for envoy in listed),
            "converting": sum(envoy["converting"] for envoy in listed),
            "ships": listed,
        }

    def _envoy_target(self, session: Any, colony_id: str | None) -> dict[str, Any] | None:
        """The colony an Envoy was sent to. The player chose it, so it is not a spoiler."""
        colony = session.get_entry("colony", colony_id) if colony_id else None
        carrier = block(colony.get("carrier")) if isinstance(colony, dict) else {}
        carrier_id = _id(carrier.get("reference"))
        if carrier_id is None or text(carrier.get("type")) != "planet":
            return None  # a Nomad colony rides on a ship, which does not record its owner
        planet = block(self._get_planets_section_cached().get(carrier_id))
        if not planet:
            return None
        target = {
            "colony": self.resolve_name(
                one(planet.get("name")), default="", context="planet"
            ).display,
            "empire": self._empire_label(_id(planet.get("owner")), self.get_player_empire_id()),
        }
        return {key: value for key, value in target.items() if value} or None

    def _galactic_halls(self, session: Any, player_id: int) -> list[dict[str, Any]]:
        halls = []
        for _, entry in session.iter_section(
            "megastructures", fields=["type", "owner", "modules", "coordinate"]
        ):
            if not isinstance(entry, dict) or _id(entry.get("owner")) != str(player_id):
                continue
            if text(entry.get("type")).startswith(GALACTIC_HALL_PREFIX):
                halls.append(entry)
        # Names are looked up after the stream ends: requests cannot be nested in it.
        return [
            {
                "type": text(hall.get("type")),
                "system": self._ship_system_name(hall),
                "modules": [
                    text(module.get("type"))
                    for module in repeated(hall.get("modules"))
                    if isinstance(module, dict) and text(module.get("type"))
                ],
            }
            for hall in halls
        ]

    @staticmethod
    def _force_of_will(country: dict[str, Any]) -> dict[str, Any] | None:
        """The Force of Will Ambition's level. Other Ambitions share the same block."""
        progression = block(country.get("crisis_progression"))
        if text(progression.get("path")) != FORCE_OF_WILL_PATH:
            return None
        # The save lists every level reached so far.
        reached = [
            int(match.group(1))
            for level in repeated(progression.get("level"))
            if isinstance(level, str) and (match := _FORCE_OF_WILL_LEVEL.match(level))
        ]
        economy = block(block(country.get("modules")).get("standard_economy_module"))
        return {
            "level": max(reached, default=0),
            "maximum_level": FORCE_OF_WILL_LEVELS,
            "willpower": _number(block(economy.get("resources")).get("willpower")),
            "willpower_sources": {
                kind.removeprefix("crisobj_"): amount
                for objective in repeated(progression.get("objective"))
                if isinstance(objective, dict)
                and (kind := text(objective.get("objective")))
                and (amount := _number(objective.get("progress"))) is not None
            },
        }
