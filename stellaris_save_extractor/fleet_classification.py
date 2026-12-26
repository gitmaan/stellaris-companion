"""Classify a player's owned fleets as military, starbase, or civilian.

Stellaris 4.x ("Pegasus") tags every fleet with a ``ship_class`` (e.g.
``shipclass_military``, ``shipclass_starbase``, ``shipclass_science_ship``) and
no longer marks starbases with ``station=yes``. The old heuristic
(``station``/``civilian`` flags plus a military-power threshold) therefore
counted every starbase as a military fleet. Prefer the explicit ``ship_class``
when present; fall back to the legacy heuristic for older saves that lack it.
"""

from __future__ import annotations

from .save_values import is_yes, one, text

# A Colossus or Star Eater is "military_special"; its power can be 0.
MILITARY_SHIP_CLASSES = frozenset({"shipclass_military", "shipclass_military_special"})
# Defense platforms are "military_station": they cannot leave their starbase.
STARBASE_SHIP_CLASSES = frozenset({"shipclass_starbase", "shipclass_military_station"})

# Non-combat owned fleets in 4.x saves (science/construction/orbital stations).
CIVILIAN_SHIP_CLASSES = frozenset(
    {
        "shipclass_science_ship",
        "shipclass_constructor",
        "shipclass_colonizer",
        "shipclass_transport",
        "shipclass_mining_station",
        "shipclass_research_station",
        "shipclass_observation_station",
        "shipclass_cultural_envoy",
    }
)


def classify_owned_fleet(fleet_data: dict, *, military_power_threshold: float = 100.0) -> str:
    """Return ``"military"``, ``"starbase"``, or ``"civilian"`` for one fleet.

    Args:
        fleet_data: A parsed fleet entry from the gamestate ``fleet`` section.
        military_power_threshold: Legacy-only cutoff used when a fleet has no
            ``ship_class`` and no ``station``/``civilian`` markers (filters out
            tiny space-fauna fleets).
    """
    ship_class = text(fleet_data.get("ship_class"))
    if ship_class in STARBASE_SHIP_CLASSES:
        return "starbase"
    if ship_class in MILITARY_SHIP_CLASSES:
        return "military"
    if ship_class in CIVILIAN_SHIP_CLASSES:
        return "civilian"

    # Legacy saves (or unrecognized ship_class): fall back to the old heuristic.
    if is_yes(fleet_data.get("station")):
        return "starbase"
    if is_yes(fleet_data.get("civilian")):
        return "civilian"

    try:
        military_power = float(one(fleet_data.get("military_power")) or 0)
    except (ValueError, TypeError):
        military_power = 0.0
    return "military" if military_power > military_power_threshold else "civilian"
