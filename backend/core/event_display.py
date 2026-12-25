"""What a stored event says, in pieces the app can put into the player's language.

The English ``summary`` stored with an event stays its identity: prompts, duplicate
checks and "Ask about this event" all use it. For display, ``event_display`` names a
message in the app's catalogs (``events.*``) and the values it needs. These come from
the event's stored data, so campaigns recorded by older versions are covered too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from backend.core.events import (
    _format_edict_name,
    _format_megastructure_name,
    _format_perk_name,
    _format_policy_name,
    _format_policy_option,
    _format_subject_type,
    _format_tradition_tree_name,
    _get_leader_name,
)
from stellaris_companion.technology_names import technology_label

_CHANGES = {
    "military_power_change",
    "military_fleet_change",
    "colony_count_change",
    "tech_completed",
    "energy_net_change",
    "alloys_net_change",
    "consumer_goods_net_change",
    "food_net_change",
    "minerals_net_change",
}
_WITH_EMPIRE = {
    "alliance_formed",
    "alliance_ended",
    "rivalry_declared",
    "rivalry_ended",
    "first_contact",
    "freed_from_subject",
}
_WITHOUT_VALUES = {
    "lgate_opened",
    "war_in_heaven_started",
    "great_khan_spawned",
    "great_khan_died",
    "galactic_community_joined",
    "galactic_community_left",
    "galactic_community_council_joined",
    "galactic_community_council_left",
}
_MEGASTRUCTURE_SUFFIX = re.compile(r"_(?:ruined|restored|site|\d+)$")
_RULER_CAUSES = {
    "succession_after_death": "ruler_changed_after_death",
    "previous_ruler_died_or_left": "ruler_changed_died_or_left",
    "election_or_change": "ruler_changed",
}


def _term(kind: str, identifier: str, name: str) -> dict[str, str]:
    """A word the catalogs may translate (``events.terms.<kind>.<id>``), else ``name``."""
    return {"term": kind, "id": identifier, "name": name}


def _words(identifier: str) -> str:
    return identifier.replace("_", " ")


def _message(event_type: str, data: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """The message key and its values. A missing value raises ``KeyError``."""
    if event_type in _WITHOUT_VALUES:
        return event_type, {}
    if event_type in _CHANGES:
        values = {key: data[key] for key in ("before", "after", "delta")}
        if event_type != "military_power_change":
            return event_type, values
        if data.get("pct") is None:
            return "military_power_change_from_zero", values
        return event_type, {**values, "pct": data["pct"]}
    if event_type in _WITH_EMPIRE:
        return event_type, {"empire": data["empire_name"]}

    match event_type:
        case "operational_reserves_stage_change":
            return event_type, {
                key: _term("reserveStage", data[key], data[key]) for key in ("before", "after")
            }
        case "federation_joined":
            name = data.get("after")
            return (event_type, {"name": name}) if name else ("federation_joined_unnamed", {})
        case "federation_left":
            name = data.get("before")
            return (event_type, {"name": name}) if name else ("federation_left_unnamed", {})
        case "federation_changed":
            before, after = data.get("before"), data.get("after")
            if before and after:
                return event_type, {"before": before, "after": after}
            return "federation_changed_unnamed", {}
        case "war_started":
            return event_type, {"war": data["war_name"]}
        case "war_ended":
            places = data.get("battle_locations")
            if places:
                return "war_ended_fought_at", {"war": data["war_name"], "places": ", ".join(places)}
            return event_type, {"war": data["war_name"]}
        case "new_border_contact":
            direction = data.get("direction")
            if direction:
                return "new_border_contact_direction", {
                    "empire": data["empire_name"],
                    "direction": _term("direction", direction, direction),
                }
            return event_type, {"empire": data["empire_name"]}
        case "leader_hired" | "leader_removed" | "leader_died":
            leader = {**data, "id": data["leader_id"]}
            values = {
                "leaderClass": _term("leaderClass", data["class"], _words(data["class"])),
                "name": _get_leader_name(leader),
            }
            if event_type == "leader_died":
                return event_type, {**values, "date": data["death_date"]}
            if event_type == "leader_hired" and isinstance(data.get("level"), int):
                return "leader_hired_level", {**values, "level": str(data["level"])}
            return event_type, values
        case "ruler_changed":
            cause = data.get("cause")
            key = _RULER_CAUSES[cause] if cause else "ruler_changed"
            return key, {"after": data["new_ruler_name"], "before": data["prev_ruler_name"]}
        case "treaty_signed" | "treaty_ended":
            treaty = data["treaty"]
            return event_type, {
                "treaty": _term("treaty", treaty, _words(treaty)),
                "empire": data["empire_name"],
            }
        case "subject_gained" | "subject_lost" | "became_subject":
            preset = data["preset"]
            # Older versions stored "overlord" here when the agreement had no name.
            if preset == "overlord":
                preset = "subject"
            return event_type, {
                "subjectType": _term(
                    "subjectType", preset.removeprefix("preset_"), _format_subject_type(preset)
                ),
                "empire": data["empire_name"],
            }
        case "milestone_midgame" | "milestone_endgame":
            return event_type, {"year": str(data["milestone_year"])}
        case "technology_researched":
            return event_type, {"name": technology_label(data["tech"])}
        case "systems_gained" | "systems_lost":
            # Plural forms add a suffix after "_", so these keys have none of their own.
            key = "systemsGained" if event_type == "systems_gained" else "systemsLost"
            return key, {
                "count": abs(data["delta"]),
                "before": data["before"],
                "after": data["after"],
            }
        case "policy_changed":
            return event_type, {
                "policy": _format_policy_name(data["policy"]),
                "before": _format_policy_option(data["before"]),
                "after": _format_policy_option(data["after"]),
            }
        case "edict_activated" | "edict_expired":
            return event_type, {"name": _format_edict_name(data["edict"])}
        case "ascension_perk_selected":
            return event_type, {"name": _format_perk_name(data["perk"])}
        case "megastructure_gained" | "routine_structure_gained":
            values = {"name": data["display_type"]}
            if data["count"] > 1:
                return "megastructure_gained_several", {**values, "number": str(data["count"])}
            return "megastructure_gained", values
        case "megastructure_upgraded":
            return event_type, {
                "name": _stored_megastructure_name(data),
                "before": str(data["prev_stage"]),
                "after": str(data["stage"]),
            }
        case (
            "megastructure_started"
            | "megastructure_ruined"
            | "megastructure_restored"
            | "megastructure_construction_completed"
        ):
            return event_type, {"name": _stored_megastructure_name(data)}
        case "crisis_started" | "crisis_defeated":
            return event_type, {"name": _words(data["crisis_type"]).title()}
        case "crisis_level_increased":
            if data["new_level"] != 5:
                return event_type, {"level": str(data["new_level"])}
            path = data.get("crisis_path")
            if path == "cosmogenesis":
                return "became_crisis_cosmogenesis", {}
            if path and path != "galactic_nemesis":
                return "became_crisis_path", {"path": _words(path).title()}
            return "became_crisis", {}
        case "fallen_empire_awakened":
            values = {"name": data["name"], "archetype": data["archetype"]}
            if data.get("military_power"):
                return "fallen_empire_awakened_power", {
                    **values,
                    "power": round(data["military_power"]),
                }
            return event_type, values
        case "tradition_tree_completed":
            return event_type, {"name": _format_tradition_tree_name(data["tree"])}
        case "precursor_homeworld_discovered":
            return event_type, {"name": data["precursor_name"]}
    return None


def _stored_megastructure_name(data: Mapping[str, Any]) -> str:
    # Events recorded before ``display_type`` was stored have the save's own type,
    # which can end in a stage or status the message already gives.
    if data.get("display_type"):
        return data["display_type"]
    return _format_megastructure_name({"type": _MEGASTRUCTURE_SUFFIX.sub("", data["type"])})


def event_display(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """``{"key", "params"}`` for a stored event row.

    None when its data does not hold every value; the stored summary is shown then.
    """
    try:
        data = json.loads(event.get("data_json") or "{}")
        message = _message(str(event.get("event_type") or ""), data)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if message is None or any(value is None for value in message[1].values()):
        return None
    return {"key": message[0], "params": message[1]}
