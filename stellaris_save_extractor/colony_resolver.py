"""Resolve Stellaris colonies independently from their physical carriers.

Stellaris 4.4 introduced Colony and Carrier as separate engine scopes. Colony
records hold population and economic state, while a carrier can be either a
planet or a ship (for example, an Arkship). Older saves store both concepts in
``planets.planet``. This module feature-detects the new section and presents one
stable representation to the extractor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CarrierType = Literal["planet", "ship", "unknown"]


@dataclass(frozen=True)
class ColonyRef:
    """A colony plus the planet or ship that carries it."""

    colony_id: str
    colony: dict
    carrier_type: CarrierType
    carrier_id: str | None
    carrier: dict
    schema: Literal["legacy_planet", "colony_carrier"]
    # The player owns it, but another empire holds it in a war.
    occupied: bool = False


@dataclass(frozen=True)
class ColonyResolution:
    """Resolved player colonies and any non-fatal compatibility warnings."""

    refs: tuple[ColonyRef, ...]
    schema: Literal["legacy_planet", "colony_carrier"]
    warnings: tuple[str, ...] = ()


def _as_id(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (str, int)):
        text = str(value).strip()
        return text or None
    return None


def _entity_map(section: object, *wrapper_keys: str) -> dict[str, dict]:
    """Normalize a direct entity map or a map nested under a wrapper key."""
    if not isinstance(section, dict):
        return {}

    candidate = section
    for key in wrapper_keys:
        nested = section.get(key)
        if isinstance(nested, dict):
            candidate = nested
            break

    return {
        str(entity_id): value for entity_id, value in candidate.items() if isinstance(value, dict)
    }


def _id_from_item(item: object, *, keys: tuple[str, ...]) -> str | None:
    direct = _as_id(item)
    if direct is not None:
        return direct
    if not isinstance(item, dict):
        return None
    for key in keys:
        value = _as_id(item.get(key))
        if value is not None:
            return value
    return None


def _ids_from_collection(value: object, *, keys: tuple[str, ...]) -> list[str]:
    """Normalize Clausewitz list/dict variants into an ordered ID list."""
    if isinstance(value, list):
        items = value
    elif isinstance(value, dict):
        nested = value.get("items")
        if isinstance(nested, list):
            items = nested
        else:
            items = []
            for key, item in value.items():
                parsed = _id_from_item(item, keys=keys)
                items.append(parsed if parsed is not None else key)
    else:
        direct = _as_id(value)
        items = [direct] if direct is not None else []

    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        parsed = _id_from_item(item, keys=keys)
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            result.append(parsed)
    return result


def _carrier_hint(
    value: object, default_type: CarrierType = "unknown"
) -> tuple[CarrierType, str | None]:
    """Read the common serialized forms of a carrier reference."""
    direct = _as_id(value)
    if direct is not None:
        return default_type, direct
    if not isinstance(value, dict):
        return default_type, None

    for key, carrier_type in (("planet", "planet"), ("ship", "ship")):
        carrier_id = _as_id(value.get(key))
        if carrier_id is not None:
            return carrier_type, carrier_id

    raw_type = value.get("type") or value.get("kind") or value.get("scope")
    carrier_type: CarrierType = default_type
    if isinstance(raw_type, str):
        lowered = raw_type.lower()
        if "planet" in lowered:
            carrier_type = "planet"
        elif "ship" in lowered or "arkship" in lowered:
            carrier_type = "ship"

    for key in ("reference", "id", "carrier_id", "key", "value"):
        carrier_id = _as_id(value.get(key))
        if carrier_id is not None:
            return carrier_type, carrier_id
    return carrier_type, None


def _ship_colony_hint(ship_colonies: object, colony_id: str) -> tuple[CarrierType, str | None]:
    """Resolve either colony->ship or ship->colony map layouts."""
    if not isinstance(ship_colonies, dict):
        return "unknown", None

    direct = ship_colonies.get(colony_id)
    carrier_type, carrier_id = _carrier_hint(direct, "ship")
    if carrier_id is not None:
        return carrier_type, carrier_id

    for ship_id, value in ship_colonies.items():
        linked_colony = _id_from_item(value, keys=("colony", "colony_id", "id"))
        if linked_colony == colony_id:
            return "ship", str(ship_id)
    return "unknown", None


def _linked_colony_id(carrier: dict) -> str | None:
    for key in ("colony", "colony_id", "controlled_colony"):
        linked = _as_id(carrier.get(key))
        if linked is not None:
            return linked
    return None


def _build_linked_colony_index(entities: dict[str, dict]) -> dict[str, list[str]]:
    """Pre-index reverse carrier->colony links in O(N) once instead of O(N*M)."""
    index: dict[str, list[str]] = {}
    for entity_id, entity in entities.items():
        linked = _linked_colony_id(entity)
        if linked is not None:
            index.setdefault(linked, []).append(entity_id)
    return index


def _resolve_carrier(
    colony_id: str,
    colony: dict,
    *,
    planets: dict[str, dict],
    ships: dict[str, dict],
    ship_colonies: object,
    planet_links: dict[str, list[str]] | None = None,
    ship_links: dict[str, list[str]] | None = None,
) -> tuple[CarrierType, str | None, dict]:
    carrier_type: CarrierType = "unknown"
    carrier_id: str | None = None

    for key, default_type in (
        ("carrier", "unknown"),
        ("carrier_planet", "planet"),
        ("planet", "planet"),
        ("planet_id", "planet"),
        ("carrier_ship", "ship"),
        ("ship", "ship"),
        ("ship_id", "ship"),
    ):
        if key not in colony:
            continue
        carrier_type, carrier_id = _carrier_hint(colony.get(key), default_type)
        if carrier_id is not None:
            break

    if carrier_id is None:
        carrier_type, carrier_id = _ship_colony_hint(ship_colonies, colony_id)

    if carrier_id is None:
        planet_matches = (
            planet_links.get(colony_id, [])
            if planet_links is not None
            else [key for key, value in planets.items() if _linked_colony_id(value) == colony_id]
        )
        ship_matches = (
            ship_links.get(colony_id, [])
            if ship_links is not None
            else [key for key, value in ships.items() if _linked_colony_id(value) == colony_id]
        )
        if len(planet_matches) == 1 and not ship_matches:
            carrier_type, carrier_id = "planet", planet_matches[0]
        elif len(ship_matches) == 1 and not planet_matches:
            carrier_type, carrier_id = "ship", ship_matches[0]

    # Some transitional shapes retain identical colony/carrier IDs.
    if carrier_id is None:
        in_planets = colony_id in planets
        in_ships = colony_id in ships
        if in_planets != in_ships:
            carrier_type = "planet" if in_planets else "ship"
            carrier_id = colony_id

    if carrier_id is None:
        return "unknown", None, {}

    in_planets = carrier_id in planets
    in_ships = carrier_id in ships
    if carrier_type == "unknown" and in_planets != in_ships:
        carrier_type = "planet" if in_planets else "ship"

    if carrier_type == "planet":
        return carrier_type, carrier_id, planets.get(carrier_id, {})
    if carrier_type == "ship":
        return carrier_type, carrier_id, ships.get(carrier_id, {})
    return carrier_type, carrier_id, {}


def _select_candidate_colony_ids(
    country: dict,
    player_id_str: str | None,
    colonies: dict[str, dict],
) -> tuple[list[str], list[str], bool]:
    """Select candidate player colony IDs before resolving carriers.

    Returns ``(selected_ids, warnings, needs_owned_planet_reverse_lookup)``.
    """
    warnings: list[str] = []
    # From 4.4 the game lists owned colonies in ``owned_planets`` by colony ID.
    # ``controlled_colonies`` also holds enemy colonies the empire occupies in a war
    # and lacks its own that an enemy occupies.
    owned_planets = _ids_from_collection(
        country.get("owned_planets", []), keys=("planet", "planet_id", "id")
    )
    if owned_planets and all(colony_id in colonies for colony_id in owned_planets):
        return owned_planets, warnings, False

    candidate_groups = (
        _ids_from_collection(
            country.get("controlled_colonies", []), keys=("colony", "colony_id", "id")
        ),
        _ids_from_collection(country.get("colonies", []), keys=("colony", "colony_id", "id")),
        _ids_from_collection(country.get("ship_colonies", []), keys=("colony", "colony_id", "id")),
    )
    selected_ids: list[str] = []
    for candidate_ids in candidate_groups:
        if not candidate_ids:
            continue
        present = [colony_id for colony_id in candidate_ids if colony_id in colonies]
        for colony_id in candidate_ids:
            if colony_id not in colonies:
                warnings.append(f"Player colony {colony_id} is absent from the colonies section")
        if present:
            return present, warnings, False

    if owned_planets:
        direct = [entity_id for entity_id in owned_planets if entity_id in colonies]
        if direct:
            return direct, warnings, False
        return owned_planets, warnings, True

    if player_id_str is not None:
        selected_ids = [
            colony_id
            for colony_id, colony in colonies.items()
            if str(colony.get("owner")) == player_id_str
        ]
    return selected_ids, warnings, False


def candidate_carrier_ids(
    colonies_section: object,
    ship_colonies: object = None,
    *,
    country: dict | None = None,
    player_id: int | str | None = None,
) -> list[str]:
    """Return carrier IDs worth fetching from the large ``ships`` section.

    When ``country`` is supplied, narrows extraction to the player's candidate
    colonies first instead of pulling carrier IDs for every empire in the galaxy.
    """
    colonies = _entity_map(colonies_section, "colony", "colonies")
    target_colonies: dict[str, dict] = colonies
    if isinstance(country, dict) and colonies:
        player_id_str = str(player_id) if player_id is not None else None
        selected, _warnings, needs_reverse = _select_candidate_colony_ids(
            country, player_id_str, colonies
        )
        if not needs_reverse and selected:
            target_colonies = {cid: colonies[cid] for cid in selected if cid in colonies}
        elif not needs_reverse and not selected:
            target_colonies = {}

    candidates: list[str] = []
    for colony_id, colony in target_colonies.items():
        _carrier_type, carrier_id, _carrier = _resolve_carrier(
            colony_id,
            colony,
            planets={},
            ships={},
            ship_colonies=ship_colonies,
        )
        if carrier_id is not None:
            candidates.append(carrier_id)

    if isinstance(ship_colonies, dict):
        if isinstance(country, dict) and target_colonies is not colonies:
            allowed = set(target_colonies)
            for key, value in ship_colonies.items():
                linked = _id_from_item(value, keys=("colony", "colony_id", "id"))
                if str(key) in allowed or (linked is not None and linked in allowed):
                    candidates.append(str(key))
                    _carrier_type, carrier_id = _carrier_hint(value, "ship")
                    if carrier_id is not None:
                        candidates.append(carrier_id)
        else:
            for key, value in ship_colonies.items():
                candidates.append(str(key))
                _carrier_type, carrier_id = _carrier_hint(value, "ship")
                if carrier_id is not None:
                    candidates.append(carrier_id)

    return list(dict.fromkeys(candidates))


def resolve_player_colonies(
    *,
    country: dict,
    player_id: int | str,
    colonies_section: object,
    planets_section: object,
    ships_section: object = None,
    ship_colonies: object = None,
) -> ColonyResolution:
    """Resolve the selected country's colonies for legacy and 4.4+ saves."""
    player_id_str = str(player_id)
    planets = _entity_map(planets_section, "planet", "planets")
    ships = _entity_map(ships_section, "ship", "ships")
    colonies = _entity_map(colonies_section, "colony", "colonies")

    if not colonies:
        owned_ids = _ids_from_collection(
            country.get("owned_planets", []), keys=("planet", "planet_id", "id")
        )
        if not owned_ids:
            owned_ids = [
                planet_id
                for planet_id, planet in planets.items()
                if str(planet.get("owner")) == player_id_str
            ]

        refs = tuple(
            ColonyRef(
                colony_id=planet_id,
                colony=planets[planet_id],
                carrier_type="planet",
                carrier_id=planet_id,
                carrier=planets[planet_id],
                schema="legacy_planet",
                occupied=_as_id(planets[planet_id].get("controller")) not in (None, player_id_str),
            )
            for planet_id in owned_ids
            if planet_id in planets
        )
        return ColonyResolution(refs=refs, schema="legacy_planet")

    selected_or_planets, warnings, needs_reverse = _select_candidate_colony_ids(
        country, player_id_str, colonies
    )
    # An empty list means the enemy holds every colony; only a missing one says nothing.
    controlled = country.get("controlled_colonies")
    controlled_ids = (
        None
        if controlled is None
        else set(_ids_from_collection(controlled, keys=("colony", "colony_id", "id")))
    )
    planet_links: dict[str, list[str]] | None = None
    ship_links: dict[str, list[str]] | None = None

    def build_ref(colony_id: str) -> ColonyRef:
        nonlocal planet_links, ship_links
        if planet_links is None:
            planet_links = _build_linked_colony_index(planets)
            ship_links = _build_linked_colony_index(ships)
        colony = colonies[colony_id]
        carrier_type, carrier_id, carrier = _resolve_carrier(
            colony_id,
            colony,
            planets=planets,
            ships=ships,
            ship_colonies=ship_colonies,
            planet_links=planet_links,
            ship_links=ship_links,
        )
        if controlled_ids is not None:
            occupied = colony_id not in controlled_ids
        else:
            controller = _as_id(carrier.get("controller")) if carrier_type == "planet" else None
            occupied = controller not in (None, player_id_str)
        return ColonyRef(
            colony_id=colony_id,
            colony=colony,
            carrier_type=carrier_type,
            carrier_id=carrier_id,
            carrier=carrier,
            schema="colony_carrier",
            occupied=occupied,
        )

    resolved_refs: list[ColonyRef] = []
    if needs_reverse:
        owned_planet_set = set(selected_or_planets)
        for colony_id in colonies:
            ref = build_ref(colony_id)
            if ref.carrier_type == "planet" and ref.carrier_id in owned_planet_set:
                resolved_refs.append(ref)
        if not resolved_refs:
            owner_matches = [
                colony_id
                for colony_id, colony in colonies.items()
                if str(colony.get("owner")) == player_id_str
            ]
            resolved_refs = [build_ref(cid) for cid in owner_matches]
    else:
        resolved_refs = [build_ref(cid) for cid in selected_or_planets if cid in colonies]

    refs: list[ColonyRef] = []
    for ref in resolved_refs:
        if ref.carrier_id is None:
            warnings.append(f"Player colony {ref.colony_id} has no resolvable carrier")
        elif not ref.carrier:
            warnings.append(
                f"Player colony {ref.colony_id} references missing {ref.carrier_type} carrier {ref.carrier_id}"
            )
        refs.append(ref)

    return ColonyResolution(
        refs=tuple(refs),
        schema="colony_carrier",
        warnings=tuple(warnings),
    )
