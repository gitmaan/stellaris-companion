"""
Event detection for Phase 3 (Milestone 3).

Derives human-readable events from two snapshots (previous vs current).

ARCHITECTURE:
- This file DETECTS changes between snapshots using snapshot_reader
- snapshot_reader.py READS data from stored snapshots (briefing.history)
- signals.py CREATES data during save ingestion
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.core.snapshot_reader import (
    get_ascension_perk_set,
    get_border_neighbors,
    get_crisis,
    get_diplomacy,
    get_diplomacy_sets,
    get_discovered_homeworlds,
    get_edicts,
    get_empire_names,
    get_fallen_empires,
    get_fallen_empires_by_id,
    get_finished_traditions,
    get_galactic_community,
    get_galaxy,
    get_great_khan,
    get_known_empire_ids,
    get_lgate,
    get_megastructures_by_id,
    get_menace,
    get_player_leaders,
    get_policies,
    get_precursors,
    get_ruler_info,
    get_signal,
    get_subject_details,
    get_subject_sets,
    get_system_count,
    get_tech_list,
    get_treaty_reading,
    get_unaccepted_subject_ids,
    get_unread_signals,
    get_war_battle_locations,
    get_war_details_by_id,
    get_wars_by_id,
)
from stellaris_companion.game_names import game_name
from stellaris_companion.technology_names import technology_label


@dataclass(frozen=True)
class DetectedEvent:
    event_type: str
    summary: str
    data: dict[str, Any]


from backend.core.utils import safe_float, safe_int

# get_strategic_geography() lists at most this many border neighbors.
_MAX_LISTED_BORDER_NEIGHBORS = 15

_MEGASTRUCTURE_UNDER_CONSTRUCTION_STATUSES = {"under_construction", "building"}

# Structures an empire builds by the dozen. The save lists them with the megastructures,
# but one more of them is not a turning point.
_ROUTINE_STRUCTURE_PREFIXES = ("hyper_relay", "gateway", "orbital_ring", "habitat")


def _pct_change(before: float | int | None, after: float | int | None) -> float | None:
    if before is None or after is None:
        return None
    before_f = float(before)
    after_f = float(after)
    if before_f == 0:
        return None
    return (after_f - before_f) / before_f


def _sign_changed(before: float | int | None, after: float | int | None) -> bool:
    if before is None or after is None:
        return False
    return (before >= 0 > after) or (before < 0 <= after)


def _is_nomadic(briefing: dict[str, Any]) -> bool:
    nomad = briefing.get("nomad")
    return isinstance(nomad, dict) and nomad.get("is_nomadic") is True


def _reserves_stage(briefing: dict[str, Any]) -> str | None:
    if not _is_nomadic(briefing):
        return None
    reserves = briefing["nomad"].get("operational_reserves")
    stage = reserves.get("stage") if isinstance(reserves, dict) else None
    return stage if isinstance(stage, str) and stage else None


def _federation(briefing: dict[str, Any]) -> tuple[int | None, str | None]:
    """The player's federation as (ID, name); (None, None) when they are in none.

    The first federation formed in a galaxy has ID 0. The name is missing from
    snapshots taken before it was recorded.
    """
    diplomacy = briefing.get("diplomacy") if isinstance(briefing, dict) else None
    raw_fed = diplomacy.get("federation") if isinstance(diplomacy, dict) else None
    details = briefing.get("federation_details") if isinstance(briefing, dict) else None
    if isinstance(raw_fed, dict):
        federation_id = safe_int(
            raw_fed.get("federation_id")
            if raw_fed.get("federation_id") is not None
            else raw_fed.get("id")
        )
        name = (
            (details.get("name") if isinstance(details, dict) else None)
            or raw_fed.get("name")
            or raw_fed.get("federation_name")
        )
        if federation_id is None and isinstance(details, dict):
            federation_id = safe_int(details.get("federation_id"))
        if federation_id is None:
            return None, None
        return federation_id, name.strip() if isinstance(name, str) and name.strip() else None

    federation_id = safe_int(raw_fed)
    if federation_id is None:
        return None, None
    name = details.get("name") if isinstance(details, dict) else None
    return federation_id, name.strip() if isinstance(name, str) and name.strip() else None


def _get_leader_name(leader: dict[str, Any]) -> str:
    """Get best available leader name with fallback chain.

    Priority: name (resolved) → name_key (with cleanup) → #{id}
    """
    name = leader.get("name")
    if name and isinstance(name, str) and name.strip():
        return name.strip()

    name_key = leader.get("name_key")
    if name_key and isinstance(name_key, str):
        key = name_key.strip()
        if "_CHR_" in key:
            return key.split("_CHR_")[-1]
        if key.startswith("NAME_"):
            return key[5:].replace("_", " ")
        if not key.startswith("%"):
            return key

    lid = leader.get("id")
    return f"#{lid}" if lid is not None else "#unknown"


def _get_empire_name(cid: int, empire_names: dict[int, str]) -> str:
    """Get empire name with fallback to ID."""
    name = empire_names.get(cid)
    if name:
        return name
    return f"empire #{cid}"


def _parse_year(date_str: Any) -> int | None:
    if not isinstance(date_str, str):
        return None
    if len(date_str) < 4:
        return None
    try:
        return int(date_str[:4])
    except Exception:
        return None


def _normalize_megastructure_status(mega: dict[str, Any] | None) -> str | None:
    """Return the best available megastructure lifecycle status."""
    if not isinstance(mega, dict):
        return None

    status = mega.get("status")
    if isinstance(status, str) and status.strip():
        normalized = status.strip().lower()
        if normalized == "building":
            return "under_construction"
        return normalized

    mega_type = mega.get("type")
    if not isinstance(mega_type, str):
        return None
    if "ruined" in mega_type:
        return "ruined"
    if "_restored" in mega_type:
        return "restored"
    if "_site" in mega_type:
        return "under_construction"
    return None


def _get_megastructure_stage(mega: dict[str, Any] | None) -> int:
    """Return the literal numeric stage suffix when present, else 0."""
    if not isinstance(mega, dict):
        return 0
    return safe_int(mega.get("raw_stage", mega.get("stage"))) or 0


def _format_megastructure_name(mega: dict[str, Any] | None) -> str:
    """Get a display-friendly megastructure name."""
    if not isinstance(mega, dict):
        return "Megastructure"
    label = mega.get("display_type") or mega.get("type") or "megastructure"
    if isinstance(label, str) and label.strip():
        return label.replace("_", " ").title()
    return "Megastructure"


def _is_placeholder_recruitment_date(value: Any) -> bool:
    """Return True when a leader has an unrecruited pool placeholder date.

    In Stellaris saves, recruitment pool candidates commonly use year 0 dates
    (e.g. ``0.01.01``). These entries churn when the pool rerolls and should
    not generate hire/removal chronicle events.
    """
    if value is None:
        return False

    text = str(value).strip()
    if not text:
        return False

    year_part = text.split(".", 1)[0]
    if not year_part.isdigit():
        return False

    return int(year_part) == 0


def _is_trackable_leader(leader: dict[str, Any]) -> bool:
    """Whether a leader should participate in roster diff events."""
    if not isinstance(leader, dict):
        return False

    # Keep rulers even if date metadata is odd/missing.
    if leader.get("is_ruler") is True:
        return True

    return not _is_placeholder_recruitment_date(leader.get("recruitment_date"))


# Notable ascension perks that should be highlighted in chronicles
_NOTABLE_ASCENSION_PERKS = {
    "ap_synthetic_evolution",
    "ap_the_flesh_is_weak",
    "ap_mind_over_matter",
    "ap_transcendence",
    "ap_become_the_crisis",
    "ap_colossus",
    "ap_galactic_force_projection",
    "ap_world_shaper",
    "ap_arcology_project",
    "ap_machine_worlds",
}


def _readable_id(identifier: str, prefix: str = "") -> str:
    """A save ID as words, for one the installed game has no name for."""
    return identifier.removeprefix(prefix).replace("_", " ").strip().title()


def _format_perk_name(perk_id: str) -> str:
    """Format ascension perk ID for display."""
    return game_name(perk_id) or _readable_id(perk_id, "ap_")


def _format_tradition_tree_name(tree_id: str) -> str:
    """Format tradition tree ID for display."""
    tree = tree_id.removeprefix("tr_")
    return game_name(f"tradition_{tree}") or _readable_id(tree)


def _format_policy_name(policy_id: str) -> str:
    return game_name(f"policy_{policy_id}") or _readable_id(policy_id)


def _format_policy_option(option_id: str) -> str:
    return game_name(option_id) or _readable_id(option_id)


def _format_edict_name(edict_id: str) -> str:
    return game_name(edict_id, f"edict_{edict_id}") or _readable_id(edict_id, "edict_")


def _format_subject_type(preset: str) -> str:
    """``preset_vassal`` as "vassal"."""
    return game_name(preset) or _readable_id(preset, "preset_").lower()


def _get_precursor_name(precursor_key: str, briefing: dict[str, Any]) -> str:
    """Get the display name for a precursor from the progress dict."""
    precursors = get_precursors(briefing)
    progress = precursors.get("precursor_progress", {})
    if isinstance(progress, dict):
        precursor_data = progress.get(precursor_key)
        if isinstance(precursor_data, dict):
            name = precursor_data.get("name")
            if name and isinstance(name, str) and name.strip():
                return name.strip()
    return _format_precursor_name(precursor_key)


def _format_precursor_name(precursor_key: str) -> str:
    """Format precursor key for display."""
    name = precursor_key
    for prefix in ("precursor_", "pre_"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name.replace("_", " ").title()


def _active_crises(crisis: dict[str, Any]) -> set[str]:
    """Every crisis in progress. ``crisis_types_detected`` is only stored for several."""
    if not crisis.get("active"):
        return set()
    several = crisis.get("crisis_types_detected")
    if isinstance(several, list) and several:
        return {str(crisis_type) for crisis_type in several}
    return {str(crisis.get("type") or "unknown")}


def carry_unread_history(
    prev: dict[str, Any], curr: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Give two snapshots the same reading of every signal one of them could not read.

    A signal a snapshot could not read is absent from its history, and an absent
    signal compares as empty: every war ended, every leader removed, and all of
    them back again at the next save. So the comparison uses the other
    snapshot's reading for both. No event is recorded for that signal now, and a
    real change is recorded when the signal is next read.

    Returns copies. The current one is what to store for the snapshot: it holds
    the previous reading of each signal it could not read itself, and still
    names as unread the signals no earlier snapshot read either.
    """

    def _diplomacy_has_error(snapshot: dict[str, Any]) -> bool:
        hist = snapshot.get("history")
        dip = hist.get("diplomacy") if isinstance(hist, dict) else None
        if isinstance(dip, dict) and dip.get("error"):
            return True
        top_dip = snapshot.get("diplomacy")
        return isinstance(top_dip, dict) and bool(top_dip.get("error"))

    prev_unread, curr_unread = get_unread_signals(prev), get_unread_signals(curr)
    if _diplomacy_has_error(prev):
        prev_unread = prev_unread | {"diplomacy"}
    if _diplomacy_has_error(curr):
        curr_unread = curr_unread | {"diplomacy"}
    if not prev_unread and not curr_unread:
        return prev, curr
    if not isinstance(prev.get("history"), dict) or not prev["history"]:
        # A snapshot stored without any history has no reading to carry.
        prev_unread = prev_unread | curr_unread

    def with_history(snapshot: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        history = snapshot.get("history")
        history = dict(history) if isinstance(history, dict) else {}
        return {**snapshot, "history": history}, history

    prev, prev_history = with_history(prev)
    curr, curr_history = with_history(curr)

    def copy_signal(key: str, source: dict[str, Any], target: dict[str, Any]) -> None:
        if key in source:
            target[key] = source[key]
        else:
            target.pop(key, None)

    for key in curr_unread - prev_unread:
        copy_signal(key, prev_history, curr_history)
    for key in prev_unread - curr_unread:
        copy_signal(key, curr_history, prev_history)

    still_unread = sorted(curr_unread & prev_unread)
    if still_unread:
        curr_history["unread"] = still_unread
    else:
        curr_history.pop("unread", None)
    return prev, curr


def carry_met_empires(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    """Return ``curr`` still knowing every empire ``prev`` knew.

    An empire can drop out of what a save shows, for example one seen only through
    a war that has ended. It was still met, so meeting it again is not a first
    contact. Returns ``curr`` itself when there is nothing to add.
    """
    prev_history, history = prev.get("history"), curr.get("history")
    if not isinstance(prev_history, dict) or not isinstance(history, dict):
        return curr
    before, now = prev_history.get("diplomacy"), history.get("diplomacy")
    if not isinstance(before, dict) or not isinstance(now, dict):
        return curr
    # After the player takes over another empire, its contacts are its own.
    if before.get("player_id") != now.get("player_id"):
        return curr

    known = get_known_empire_ids(curr)
    forgotten = get_known_empire_ids(prev) - known
    if not forgotten:
        return curr

    old_names = before.get("empire_names")
    new_names = now.get("empire_names")
    names = dict(new_names) if isinstance(new_names, dict) else {}
    if isinstance(old_names, dict):
        for cid in map(str, forgotten):
            if cid in old_names:
                names.setdefault(cid, old_names[cid])
    diplomacy = {**now, "known_empire_ids": sorted(known | forgotten), "empire_names": names}
    return {**curr, "history": {**history, "diplomacy": diplomacy}}


# Events that compare a number or crisis state whose reading an update can correct.
_READING_DEPENDENT_EVENT_TYPES = frozenset(
    {
        "military_power_change",
        "military_fleet_change",
        "colony_count_change",
        "energy_net_change",
        "alloys_net_change",
        "consumer_goods_net_change",
        "food_net_change",
        "minerals_net_change",
        "crisis_started",
        "crisis_defeated",
        "crisis_level_increased",
    }
)


def drop_reading_changes(events: list[DetectedEvent], *, same_date: bool) -> list[DetectedEvent]:
    """Remove what only changed because an app update reads saves differently.

    Used when two snapshots were read by different versions. On the same date
    nothing happened in the game. On a later date the corrected readings cannot
    be told from real changes, so only those are left out, for this one save.
    """
    if same_date:
        return []
    return [event for event in events if event.event_type not in _READING_DEPENDENT_EVENT_TYPES]


def _is_same_empire(prev: dict[str, Any], curr: dict[str, Any]) -> bool:
    before, now = (get_diplomacy(snapshot).get("player_id") for snapshot in (prev, curr))
    return before is None or now is None or before == now


def compute_events(
    *,
    prev: dict[str, Any],
    curr: dict[str, Any],
    from_snapshot_id: int,
    to_snapshot_id: int,
) -> list[DetectedEvent]:
    """Compute a list of derived events between two briefings."""
    events: list[DetectedEvent] = []
    same_empire = _is_same_empire(prev, curr)

    def comparable(signal: str) -> bool:
        """Whether the two snapshots recorded this signal for the same empire.

        A snapshot from an older app version may lack it, and then everything the
        empire already had looks new. Two different empires differ in nearly
        everything, and none of it happened.
        """
        return same_empire and bool(get_signal(prev, signal))

    def listed(items: list[Any], signal: str, unreliable_limit: int) -> list[Any]:
        """Every change to a signal, or only a few when the comparison is unreliable."""
        return items if comparable(signal) else items[:unreliable_limit]

    # Military power change
    prev_mil = safe_int(prev.get("military", {}).get("military_power"))
    curr_mil = safe_int(curr.get("military", {}).get("military_power"))
    if prev_mil is not None and curr_mil is not None and prev_mil != curr_mil:
        pct = _pct_change(prev_mil, curr_mil)
        delta = curr_mil - prev_mil
        if (pct is not None and abs(pct) >= 0.15 and abs(delta) >= 2000) or abs(delta) >= 10000:
            sign = "+" if delta > 0 else ""
            pct_text = f"{pct * 100:+.0f}%" if pct is not None else "n/a"
            events.append(
                DetectedEvent(
                    event_type="military_power_change",
                    summary=f"Military power: {prev_mil:,} → {curr_mil:,} ({sign}{delta:,}, {pct_text})",
                    data={
                        "metric": "military_power",
                        "before": prev_mil,
                        "after": curr_mil,
                        "delta": delta,
                        "pct": pct,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Military fleet count change
    prev_mil_dict = prev.get("military", {}) if isinstance(prev.get("military"), dict) else {}
    curr_mil_dict = curr.get("military", {}) if isinstance(curr.get("military"), dict) else {}
    prev_mil_fleets = safe_int(
        prev_mil_dict.get("military_fleets")
        if prev_mil_dict.get("military_fleets") is not None
        else prev_mil_dict.get("fleet_count")
    )
    curr_mil_fleets = safe_int(
        curr_mil_dict.get("military_fleets")
        if curr_mil_dict.get("military_fleets") is not None
        else curr_mil_dict.get("fleet_count")
    )
    if (
        prev_mil_fleets is not None
        and curr_mil_fleets is not None
        and prev_mil_fleets != curr_mil_fleets
    ):
        diff = curr_mil_fleets - prev_mil_fleets
        if abs(diff) >= 2:
            sign = "+" if diff > 0 else ""
            events.append(
                DetectedEvent(
                    event_type="military_fleet_change",
                    summary=f"Military fleets: {prev_mil_fleets} → {curr_mil_fleets} ({sign}{diff})",
                    data={
                        "metric": "military_fleets",
                        "before": prev_mil_fleets,
                        "after": curr_mil_fleets,
                        "delta": diff,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Colony count change
    prev_colonies = safe_int(prev.get("territory", {}).get("colonies", {}).get("total_count"))
    curr_colonies = safe_int(curr.get("territory", {}).get("colonies", {}).get("total_count"))
    if prev_colonies is not None and curr_colonies is not None and prev_colonies != curr_colonies:
        diff = curr_colonies - prev_colonies
        sign = "+" if diff > 0 else ""
        events.append(
            DetectedEvent(
                event_type="colony_count_change",
                summary=f"Colonies: {prev_colonies} → {curr_colonies} ({sign}{diff})",
                data={
                    "metric": "colony_count",
                    "before": prev_colonies,
                    "after": curr_colonies,
                    "delta": diff,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Tech count change
    prev_tech_dict = prev.get("technology", {}) if isinstance(prev.get("technology"), dict) else {}
    curr_tech_dict = curr.get("technology", {}) if isinstance(curr.get("technology"), dict) else {}
    prev_tech = safe_int(
        prev_tech_dict.get("completed_count")
        if prev_tech_dict.get("completed_count") is not None
        else prev_tech_dict.get("tech_count")
    )
    curr_tech = safe_int(
        curr_tech_dict.get("completed_count")
        if curr_tech_dict.get("completed_count") is not None
        else curr_tech_dict.get("tech_count")
    )
    if prev_tech is not None and curr_tech is not None and curr_tech > prev_tech:
        diff = curr_tech - prev_tech
        events.append(
            DetectedEvent(
                event_type="tech_completed",
                summary=f"Technology completed: +{diff} (total {prev_tech} → {curr_tech})",
                data={
                    "metric": "tech_count",
                    "before": prev_tech,
                    "after": curr_tech,
                    "delta": diff,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Nomads pool Energy and Minerals as Operational Reserves, and their monthly
    # lines swing with lump-sum harvesting and collection. Report reserve stages
    # instead of treating those swings as economic change.
    nomadic = _is_nomadic(prev) or _is_nomadic(curr)
    prev_stage, curr_stage = _reserves_stage(prev), _reserves_stage(curr)
    if prev_stage and curr_stage and prev_stage != curr_stage:
        events.append(
            DetectedEvent(
                event_type="operational_reserves_stage_change",
                summary=f"Operational Reserves: {prev_stage} → {curr_stage}",
                data={
                    "metric": "operational_reserves_stage",
                    "before": prev_stage,
                    "after": curr_stage,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Energy net change
    prev_energy = safe_float(prev.get("economy", {}).get("net_monthly", {}).get("energy"))
    curr_energy = safe_float(curr.get("economy", {}).get("net_monthly", {}).get("energy"))
    if (
        not nomadic
        and prev_energy is not None
        and curr_energy is not None
        and prev_energy != curr_energy
    ):
        delta = curr_energy - prev_energy
        pct = _pct_change(prev_energy, curr_energy)
        if _sign_changed(prev_energy, curr_energy) or abs(delta) >= max(
            20.0, abs(prev_energy) * 0.25
        ):
            events.append(
                DetectedEvent(
                    event_type="energy_net_change",
                    summary=f"Energy net: {prev_energy:+.1f} → {curr_energy:+.1f} ({delta:+.1f})",
                    data={
                        "metric": "energy_net",
                        "before": prev_energy,
                        "after": curr_energy,
                        "delta": delta,
                        "pct": pct,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Alloys net change
    prev_alloys = safe_float(prev.get("economy", {}).get("net_monthly", {}).get("alloys"))
    curr_alloys = safe_float(curr.get("economy", {}).get("net_monthly", {}).get("alloys"))
    if prev_alloys is not None and curr_alloys is not None and prev_alloys != curr_alloys:
        delta = curr_alloys - prev_alloys
        pct = _pct_change(prev_alloys, curr_alloys)
        if _sign_changed(prev_alloys, curr_alloys) or abs(delta) >= max(
            5.0, abs(prev_alloys) * 0.25
        ):
            events.append(
                DetectedEvent(
                    event_type="alloys_net_change",
                    summary=f"Alloys net: {prev_alloys:+.1f} → {curr_alloys:+.1f} ({delta:+.1f})",
                    data={
                        "metric": "alloys_net",
                        "before": prev_alloys,
                        "after": curr_alloys,
                        "delta": delta,
                        "pct": pct,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Economy bottlenecks: CG, food, minerals
    for key, label, min_abs in [
        ("consumer_goods", "Consumer Goods net", 5.0),
        ("food", "Food net", 5.0),
        ("minerals", "Minerals net", 20.0),
    ]:
        if nomadic and key == "minerals":
            continue
        prev_val = safe_float(prev.get("economy", {}).get("net_monthly", {}).get(key))
        curr_val = safe_float(curr.get("economy", {}).get("net_monthly", {}).get(key))
        if prev_val is None or curr_val is None or prev_val == curr_val:
            continue
        delta = curr_val - prev_val
        pct = _pct_change(prev_val, curr_val)
        if _sign_changed(prev_val, curr_val) or abs(delta) >= max(min_abs, abs(prev_val) * 0.25):
            events.append(
                DetectedEvent(
                    event_type=f"{key}_net_change",
                    summary=f"{label}: {prev_val:+.1f} → {curr_val:+.1f} ({delta:+.1f})",
                    data={
                        "metric": f"{key}_net",
                        "before": prev_val,
                        "after": curr_val,
                        "delta": delta,
                        "pct": pct,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Federation changes
    prev_fed_id, prev_fed = _federation(prev)
    curr_fed_id, curr_fed = _federation(curr)
    if prev_fed_id != curr_fed_id:
        if prev_fed_id is None:
            event_type = "federation_joined"
            summary = f"Joined a federation: {curr_fed}" if curr_fed else "Joined a federation"
        elif curr_fed_id is None:
            event_type = "federation_left"
            summary = f"Left federation: {prev_fed}" if prev_fed else "Left a federation"
        else:
            event_type = "federation_changed"
            summary = (
                f"Federation changed: {prev_fed} → {curr_fed}"
                if prev_fed and curr_fed
                else "Moved to another federation"
            )
        events.append(
            DetectedEvent(
                event_type=event_type,
                summary=summary,
                data={
                    "before": prev_fed,
                    "after": curr_fed,
                    "before_id": prev_fed_id,
                    "after_id": curr_fed_id,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # War events. Wars are matched by ID; a snapshot from before IDs were recorded
    # only has names, and a war named differently is not a war that ended.
    prev_wars = get_wars_by_id(prev)
    curr_wars = get_wars_by_id(curr)
    if prev_wars is None or curr_wars is None:
        prev_wars = curr_wars = {}
    started_ids = sorted(set(curr_wars) - set(prev_wars), key=lambda wid: (curr_wars[wid], wid))
    ended_ids = sorted(set(prev_wars) - set(curr_wars), key=lambda wid: (prev_wars[wid], wid))
    curr_war_details = get_war_details_by_id(curr)
    for war_id in listed(started_ids, "wars", 5):
        name = curr_wars[war_id]
        detail = curr_war_details.get(war_id, {})
        started_data: dict[str, Any] = {
            "war_id": war_id,
            "war_name": name,
            "from_snapshot_id": from_snapshot_id,
            "to_snapshot_id": to_snapshot_id,
        }
        if detail.get("war_goal"):
            started_data["war_goal"] = detail["war_goal"]
        events.append(
            DetectedEvent(
                event_type="war_started",
                summary=f"War started: {name}",
                data=started_data,
            )
        )
    prev_battle_locs = get_war_battle_locations(prev)
    prev_war_details = get_war_details_by_id(prev)
    for war_id in listed(ended_ids, "wars", 5):
        name = prev_wars[war_id]
        detail = prev_war_details.get(war_id, {})
        # Enrich with preserved war evidence from previous snapshot (where war still existed)
        raw_locs = detail.get("battle_locations")
        locs = (
            [str(loc) for loc in raw_locs[:3] if loc]
            if isinstance(raw_locs, list) and raw_locs
            else prev_battle_locs.get(name, [])[:3]
        )
        loc_text = f" (fought at {', '.join(locs[:3])})" if locs else ""
        ended_data: dict[str, Any] = {
            "war_id": war_id,
            "war_name": name,
            "battle_locations": locs[:3],
            "from_snapshot_id": from_snapshot_id,
            "to_snapshot_id": to_snapshot_id,
        }
        if detail.get("war_goal"):
            ended_data["war_goal"] = detail["war_goal"]
        if detail.get("our_side"):
            ended_data["our_side"] = detail["our_side"]
        if detail.get("start_date"):
            ended_data["start_date"] = detail["start_date"]
        if isinstance(detail.get("battle_stats"), dict) and detail["battle_stats"]:
            ended_data["battle_stats"] = detail["battle_stats"]
        if isinstance(detail.get("strategic_control"), dict) and detail["strategic_control"]:
            ended_data["strategic_control"] = detail["strategic_control"]
        events.append(
            DetectedEvent(
                event_type="war_ended",
                summary=f"War ended: {name}{loc_text}",
                data=ended_data,
            )
        )

    # Border neighbor changes - using snapshot_reader
    prev_border = get_border_neighbors(prev)
    curr_border = get_border_neighbors(curr)

    # A neighbor is the same empire while its ID is the same, whatever it is called.
    def neighbors_by_id(border: list[dict]) -> dict[str, dict]:
        return {
            str(n["empire_id"] if n.get("empire_id") is not None else n["empire_name"]): n
            for n in border
            if isinstance(n, dict) and n.get("empire_name")
        }

    prev_neighbors = neighbors_by_id(prev_border)
    curr_neighbors = neighbors_by_id(curr_border)
    new_neighbors = [curr_neighbors[key] for key in set(curr_neighbors) - set(prev_neighbors)]
    if len(prev_border) >= _MAX_LISTED_BORDER_NEIGHBORS:
        # The list was cut short, so an empire missing from it may not be new.
        new_neighbors = []
    for neighbor in listed(sorted(new_neighbors, key=lambda n: n["empire_name"]), "geography", 3):
        name = neighbor["empire_name"]
        direction = neighbor.get("direction", "")
        dir_text = f" to the {direction}" if direction else ""
        events.append(
            DetectedEvent(
                event_type="new_border_contact",
                summary=f"New border neighbor: {name}{dir_text}",
                data={
                    "empire_name": name,
                    "direction": direction,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Leader roster events - using snapshot_reader
    prev_leaders = {
        lid: leader
        for lid, leader in get_player_leaders(prev).items()
        if _is_trackable_leader(leader)
    }
    curr_leaders = {
        lid: leader
        for lid, leader in get_player_leaders(curr).items()
        if _is_trackable_leader(leader)
    }
    prev_ids = set(prev_leaders.keys())
    curr_ids = set(curr_leaders.keys())

    hired = listed(sorted(curr_ids - prev_ids), "leaders", 5)
    removed = listed(sorted(prev_ids - curr_ids), "leaders", 5)

    for lid in hired:
        l = curr_leaders.get(lid, {})
        cls = l.get("class") or "leader"
        lvl = l.get("level")
        name = _get_leader_name(l)
        lvl_text = f" (Lv{lvl})" if isinstance(lvl, int) else ""
        events.append(
            DetectedEvent(
                event_type="leader_hired",
                summary=f"Hired {cls}: {name}{lvl_text}",
                data={
                    "leader_id": lid,
                    "class": cls,
                    "level": lvl,
                    "name": l.get("name"),
                    "name_key": l.get("name_key"),
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    for lid in removed:
        l = prev_leaders.get(lid, {})
        cls = l.get("class") or "leader"
        name = _get_leader_name(l)
        events.append(
            DetectedEvent(
                event_type="leader_removed",
                summary=f"Leader removed: {cls} {name}",
                data={
                    "leader_id": lid,
                    "class": cls,
                    "name": l.get("name"),
                    "name_key": l.get("name_key"),
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    for lid in sorted(prev_ids & curr_ids):
        before = prev_leaders.get(lid, {})
        after = curr_leaders.get(lid, {})
        if (before.get("death_date") is None) and after.get("death_date"):
            cls = after.get("class") or "leader"
            name = _get_leader_name(after)
            events.append(
                DetectedEvent(
                    event_type="leader_died",
                    summary=f"Leader died: {cls} {name} (death_date {after.get('death_date')})",
                    data={
                        "leader_id": lid,
                        "class": cls,
                        "name": after.get("name"),
                        "name_key": after.get("name_key"),
                        "death_date": after.get("death_date"),
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Ruler changed detection - using snapshot_reader
    prev_ruler = get_ruler_info(prev)
    curr_ruler = get_ruler_info(curr)
    prev_ruler_id = prev_ruler.get("ruler_id")
    curr_ruler_id = curr_ruler.get("ruler_id")

    if prev_ruler_id is not None and curr_ruler_id is not None and prev_ruler_id != curr_ruler_id:
        old_ruler_data = curr_leaders.get(prev_ruler_id, {})
        old_ruler_died = bool(old_ruler_data.get("death_date"))
        # The game deletes a leader who dies, so a previous ruler missing from
        # the new roster died or otherwise left; an election leaves them in it.
        old_ruler_gone = (
            not old_ruler_died
            and bool(curr_leaders)
            and prev_ruler_id in prev_leaders
            and prev_ruler_id not in curr_leaders
        )

        prev_name = prev_ruler.get("ruler_name") or f"Ruler #{prev_ruler_id}"
        curr_name = curr_ruler.get("ruler_name") or f"Ruler #{curr_ruler_id}"
        if old_ruler_died:
            summary = f"New ruler: {curr_name} (succeeded {prev_name} after death)"
            cause = "succession_after_death"
        elif old_ruler_gone:
            summary = f"New ruler: {curr_name} (succeeded {prev_name}, who died or left office)"
            cause = "previous_ruler_died_or_left"
        else:
            summary = f"New ruler: {curr_name} (replacing {prev_name})"
            cause = "election_or_change"
        events.append(
            DetectedEvent(
                event_type="ruler_changed",
                summary=summary,
                data={
                    "prev_ruler_id": prev_ruler_id,
                    "prev_ruler_name": prev_name,
                    "new_ruler_id": curr_ruler_id,
                    "new_ruler_name": curr_name,
                    "old_ruler_died": old_ruler_died,
                    "old_ruler_left_roster": old_ruler_gone,
                    "cause": cause,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Diplomacy shifts - using snapshot_reader
    prev_allies, prev_rivals, prev_treaties = get_diplomacy_sets(prev)
    curr_allies, curr_rivals, curr_treaties = get_diplomacy_sets(curr)

    prev_known = get_known_empire_ids(prev)
    curr_known = get_known_empire_ids(curr)

    # Snapshots made by different versions of the treaty reader disagree about
    # what the save says, not about what happened in the game. An empire only
    # the newer reader sees was not met, allied or made a rival on that day.
    if get_treaty_reading(prev) != get_treaty_reading(curr):
        curr_allies &= prev_known | prev_allies
        curr_rivals &= prev_known | prev_rivals
        curr_known = prev_known
        prev_treaties = curr_treaties = {}

    # Merge empire names from both snapshots
    empire_names = get_empire_names(prev)
    empire_names.update(get_empire_names(curr))

    for cid in listed(sorted(curr_allies - prev_allies), "diplomacy", 5):
        empire_name = _get_empire_name(cid, empire_names)
        events.append(
            DetectedEvent(
                event_type="alliance_formed",
                summary=f"Alliance formed with {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(prev_allies - curr_allies), "diplomacy", 5):
        empire_name = _get_empire_name(cid, empire_names)
        events.append(
            DetectedEvent(
                event_type="alliance_ended",
                summary=f"Alliance ended with {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(curr_rivals - prev_rivals), "diplomacy", 5):
        empire_name = _get_empire_name(cid, empire_names)
        events.append(
            DetectedEvent(
                event_type="rivalry_declared",
                summary=f"Rivalry declared with {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(prev_rivals - curr_rivals), "diplomacy", 5):
        empire_name = _get_empire_name(cid, empire_names)
        events.append(
            DetectedEvent(
                event_type="rivalry_ended",
                summary=f"Rivalry ended with {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    for treaty in sorted(set(prev_treaties) | set(curr_treaties)):
        treaty_name = treaty.replace("_", " ")
        prev_set = prev_treaties.get(treaty, set())
        curr_set = curr_treaties.get(treaty, set())
        for cid in listed(sorted(curr_set - prev_set), "diplomacy", 5):
            empire_name = _get_empire_name(cid, empire_names)
            events.append(
                DetectedEvent(
                    event_type="treaty_signed",
                    summary=f"Treaty signed ({treaty_name}) with {empire_name}",
                    data={
                        "treaty": treaty,
                        "country_id": cid,
                        "empire_name": empire_name,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )
        for cid in listed(sorted(prev_set - curr_set), "diplomacy", 5):
            empire_name = _get_empire_name(cid, empire_names)
            events.append(
                DetectedEvent(
                    event_type="treaty_ended",
                    summary=f"Treaty ended ({treaty_name}) with {empire_name}",
                    data={
                        "treaty": treaty,
                        "country_id": cid,
                        "empire_name": empire_name,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # First contact detection - using snapshot_reader
    new_contacts = listed(sorted(curr_known - prev_known), "diplomacy", 5)
    for cid in new_contacts:
        empire_name = _get_empire_name(cid, empire_names)
        events.append(
            DetectedEvent(
                event_type="first_contact",
                summary=f"First contact with {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Subject/vassal changes - using snapshot_reader
    prev_our_subjects, prev_our_overlords = get_subject_sets(prev)
    curr_our_subjects, curr_our_overlords = get_subject_sets(curr)
    # An older snapshot counted a demand nobody accepted as an agreement. Nothing ended
    # when a newer one leaves it out. A snapshot that records the unaccepted list already
    # left demands out, and an agreement in force counts whatever old demand the save holds
    # beside it.
    if get_unaccepted_subject_ids(prev) is None:
        never_agreed = get_unaccepted_subject_ids(curr) or set()
        never_agreed -= curr_our_subjects | curr_our_overlords
        prev_our_subjects -= never_agreed
        prev_our_overlords -= never_agreed

    # Merge subject details from both snapshots for preset info
    subject_detail_map = get_subject_details(prev)
    subject_detail_map.update(get_subject_details(curr))

    for cid in listed(sorted(curr_our_subjects - prev_our_subjects), "subjects", 5):
        empire_name = _get_empire_name(cid, empire_names)
        detail = subject_detail_map.get(cid, {})
        preset = detail.get("preset") or "subject"
        events.append(
            DetectedEvent(
                event_type="subject_gained",
                summary=f"New {_format_subject_type(preset)}: {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "preset": preset,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(prev_our_subjects - curr_our_subjects), "subjects", 5):
        empire_name = _get_empire_name(cid, empire_names)
        detail = subject_detail_map.get(cid, {})
        preset = detail.get("preset") or "subject"
        events.append(
            DetectedEvent(
                event_type="subject_lost",
                summary=f"Lost {_format_subject_type(preset)}: {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "preset": preset,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(curr_our_overlords - prev_our_overlords), "subjects", 5):
        empire_name = _get_empire_name(cid, empire_names)
        detail = subject_detail_map.get(cid, {})
        preset = detail.get("preset") or "subject"
        events.append(
            DetectedEvent(
                event_type="became_subject",
                summary=f"Became {_format_subject_type(preset)} of {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "preset": preset,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for cid in listed(sorted(prev_our_overlords - curr_our_overlords), "subjects", 5):
        empire_name = _get_empire_name(cid, empire_names)
        detail = subject_detail_map.get(cid, {})
        preset = detail.get("preset") or "subject"
        events.append(
            DetectedEvent(
                event_type="freed_from_subject",
                summary=f"Freed from {empire_name}",
                data={
                    "country_id": cid,
                    "empire_name": empire_name,
                    "preset": preset,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Game phase milestones - using snapshot_reader
    prev_year = _parse_year(prev.get("meta", {}).get("date"))
    curr_year = _parse_year(curr.get("meta", {}).get("date"))
    galaxy = get_galaxy(curr) or get_galaxy(prev)
    if prev_year is not None and curr_year is not None and isinstance(galaxy, dict):
        mid = galaxy.get("mid_game_start")
        end = galaxy.get("end_game_start")
        try:
            mid_year = 2200 + int(mid) if mid is not None else None
        except Exception:
            mid_year = None
        try:
            end_year = 2200 + int(end) if end is not None else None
        except Exception:
            end_year = None

        if mid_year is not None and prev_year < mid_year <= curr_year:
            events.append(
                DetectedEvent(
                    event_type="milestone_midgame",
                    summary=f"Entered Midgame (year {mid_year})",
                    data={
                        "milestone_year": mid_year,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )
        if end_year is not None and prev_year < end_year <= curr_year:
            events.append(
                DetectedEvent(
                    event_type="milestone_endgame",
                    summary=f"Entered Endgame (year {end_year})",
                    data={
                        "milestone_year": end_year,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # ===== PHASE 6 EXPANDED EVENTS - using snapshot_reader =====

    # Technology researched (individual techs)
    prev_techs = get_tech_list(prev)
    curr_techs = get_tech_list(curr)
    new_techs = sorted(curr_techs - prev_techs)
    # Every empire starts with technologies, so an empty list is one that was not read.
    new_techs = listed(new_techs, "technology", 10) if prev_techs else new_techs[:10]
    for tech in new_techs:
        display_name = technology_label(tech)
        events.append(
            DetectedEvent(
                event_type="technology_researched",
                summary=f"Researched: {display_name}",
                data={
                    "tech": tech,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # System count changes
    prev_systems = get_system_count(prev)
    curr_systems = get_system_count(curr)
    if prev_systems is not None and curr_systems is not None and prev_systems != curr_systems:
        diff = curr_systems - prev_systems
        if diff > 0:
            events.append(
                DetectedEvent(
                    event_type="systems_gained",
                    summary=f"Gained {diff} system{'s' if diff != 1 else ''} ({prev_systems} → {curr_systems})",
                    data={
                        "before": prev_systems,
                        "after": curr_systems,
                        "delta": diff,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )
        else:
            events.append(
                DetectedEvent(
                    event_type="systems_lost",
                    summary=f"Lost {-diff} system{'s' if diff != -1 else ''} ({prev_systems} → {curr_systems})",
                    data={
                        "before": prev_systems,
                        "after": curr_systems,
                        "delta": diff,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Policy changes
    prev_policies = get_policies(prev)
    curr_policies = get_policies(curr)
    for policy, new_val in curr_policies.items():
        old_val = prev_policies.get(policy)
        if old_val is not None and old_val != new_val:
            events.append(
                DetectedEvent(
                    event_type="policy_changed",
                    summary=(
                        f"Policy changed: {_format_policy_name(policy)} "
                        f"({_format_policy_option(old_val)} → {_format_policy_option(new_val)})"
                    ),
                    data={
                        "policy": policy,
                        "before": old_val,
                        "after": new_val,
                        "from_snapshot_id": from_snapshot_id,
                        "to_snapshot_id": to_snapshot_id,
                    },
                )
            )

    # Edict changes
    prev_edicts = get_edicts(prev)
    curr_edicts = get_edicts(curr)
    activated = listed(sorted(curr_edicts - prev_edicts), "edicts", 5)
    expired = listed(sorted(prev_edicts - curr_edicts), "edicts", 5)
    for edict in activated:
        display_name = _format_edict_name(edict)
        events.append(
            DetectedEvent(
                event_type="edict_activated",
                summary=f"Edict activated: {display_name}",
                data={
                    "edict": edict,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    for edict in expired:
        display_name = _format_edict_name(edict)
        events.append(
            DetectedEvent(
                event_type="edict_expired",
                summary=f"Edict expired: {display_name}",
                data={
                    "edict": edict,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Ascension perk selection
    prev_perks = get_ascension_perk_set(prev)
    curr_perks = get_ascension_perk_set(curr)
    new_perks = listed(sorted(curr_perks - prev_perks), "ascension_perks", 5)
    for perk in new_perks:
        perk_name = _format_perk_name(perk)
        is_notable = perk in _NOTABLE_ASCENSION_PERKS
        events.append(
            DetectedEvent(
                event_type="ascension_perk_selected",
                summary=f"Selected ascension perk: {perk_name}",
                data={
                    "perk": perk,
                    "perk_name": perk_name,
                    "notable": is_notable,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Megastructure progress
    prev_megas = get_megastructures_by_id(prev)
    curr_megas = get_megastructures_by_id(curr)
    gained_megas: dict[str, list[int]] = {}
    for mega_id, curr_mega in curr_megas.items():
        prev_mega = prev_megas.get(mega_id)
        mega_type = curr_mega.get("type", "megastructure")
        display_type = _format_megastructure_name(curr_mega)
        curr_status = _normalize_megastructure_status(curr_mega)
        curr_stage = _get_megastructure_stage(curr_mega)

        if prev_mega is None:
            if curr_status in _MEGASTRUCTURE_UNDER_CONSTRUCTION_STATUSES:
                events.append(
                    DetectedEvent(
                        event_type="megastructure_started",
                        summary=f"Megastructure started: {display_type}",
                        data={
                            "mega_id": mega_id,
                            "type": mega_type,
                            "stage": curr_stage,
                            "status": curr_status,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )
            elif curr_status in {"complete", "restored"} and comparable("megastructures"):
                gained_megas.setdefault(display_type, []).append(mega_id)
        else:
            prev_stage = _get_megastructure_stage(prev_mega)
            prev_status = _normalize_megastructure_status(prev_mega)

            if curr_status == "ruined" and prev_status != "ruined":
                events.append(
                    DetectedEvent(
                        event_type="megastructure_ruined",
                        summary=f"Megastructure ruined: {display_type}",
                        data={
                            "mega_id": mega_id,
                            "type": mega_type,
                            "prev_status": prev_status,
                            "status": curr_status,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )
            elif curr_status == "restored" and prev_status != "restored":
                events.append(
                    DetectedEvent(
                        event_type="megastructure_restored",
                        summary=f"Megastructure restored: {display_type}",
                        data={
                            "mega_id": mega_id,
                            "type": mega_type,
                            "prev_status": prev_status,
                            "status": curr_status,
                            "stage": curr_stage,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )
            elif curr_stage > prev_stage:
                events.append(
                    DetectedEvent(
                        event_type="megastructure_upgraded",
                        summary=f"Megastructure upgraded: {display_type} (stage {prev_stage} → {curr_stage})",
                        data={
                            "mega_id": mega_id,
                            "type": mega_type,
                            "prev_stage": prev_stage,
                            "stage": curr_stage,
                            "prev_status": prev_status,
                            "status": curr_status,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )
            elif (
                prev_status in _MEGASTRUCTURE_UNDER_CONSTRUCTION_STATUSES
                and curr_status == "complete"
            ):
                events.append(
                    DetectedEvent(
                        event_type="megastructure_construction_completed",
                        summary=f"Megastructure construction completed: {display_type}",
                        data={
                            "mega_id": mega_id,
                            "type": mega_type,
                            "prev_status": prev_status,
                            "status": curr_status,
                            "stage": curr_stage,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )

    # Finished structures seen for the first time: built since the last save, or taken
    # over with their system. The save does not say which. A structure that disappears
    # is not reported, because the game also removes the site of some finished ones.
    for display_type, mega_ids in gained_megas.items():
        count = len(mega_ids)
        mega_type = str(curr_megas[mega_ids[0]].get("type") or "megastructure")
        if mega_type.startswith(_ROUTINE_STRUCTURE_PREFIXES):
            event_type = "routine_structure_gained"
        else:
            event_type = "megastructure_gained"
        events.append(
            DetectedEvent(
                event_type=event_type,
                summary=f"Megastructure gained: {display_type}{f' ×{count}' if count > 1 else ''}",
                data={
                    "mega_ids": mega_ids,
                    "type": mega_type,
                    "display_type": display_type,
                    "count": count,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Crisis events
    # With every crisis enabled, one can begin or end while another is in progress.
    prev_crisis = get_crisis(prev)
    curr_crisis = get_crisis(curr)
    prev_crises, curr_crises = _active_crises(prev_crisis), _active_crises(curr_crisis)
    for crisis_type in sorted(curr_crises - prev_crises):
        events.append(
            DetectedEvent(
                event_type="crisis_started",
                summary=f"Crisis begun: {crisis_type.replace('_', ' ').title()}",
                data={
                    "crisis_type": crisis_type,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )
    ended = prev_crises - curr_crises
    # A crisis can also begin and be beaten between two snapshots.
    prev_defeated, curr_defeated = prev_crisis.get("defeated"), curr_crisis.get("defeated")
    if isinstance(prev_defeated, list) and isinstance(curr_defeated, list):
        ended |= {str(name) for name in curr_defeated if name not in prev_defeated}
    for crisis_type in sorted(ended):
        events.append(
            DetectedEvent(
                event_type="crisis_defeated",
                summary=f"Crisis defeated: {crisis_type.replace('_', ' ').title()}",
                data={
                    "crisis_type": crisis_type,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # L-Gate opened detection
    prev_lgate = get_lgate(prev)
    curr_lgate = get_lgate(curr)
    if not prev_lgate.get("opened") and curr_lgate.get("opened"):
        events.append(
            DetectedEvent(
                event_type="lgate_opened",
                summary="The L-Gate has been opened!",
                data={
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Crisis level increased (Become the Crisis path)
    prev_menace = get_menace(prev)
    curr_menace = get_menace(curr)
    prev_crisis_level = prev_menace.get("crisis_level", 0)
    curr_crisis_level = curr_menace.get("crisis_level", 0)
    if curr_menace.get("has_crisis_perk") and curr_crisis_level > prev_crisis_level:
        crisis_path = curr_menace.get("crisis_path")
        if curr_crisis_level == 5:
            if crisis_path == "cosmogenesis":
                summary = "Became the Crisis! (level 5 - Horizon Needle / Cosmogenesis apex)"
            elif isinstance(crisis_path, str) and crisis_path and crisis_path != "galactic_nemesis":
                summary = f"Became the Crisis! (level 5 - {crisis_path.replace('_', ' ').title()})"
            else:
                summary = "Became the Crisis! (level 5 - Aetherophasic Engine unlocked)"
        else:
            summary = f"Crisis level increased to {curr_crisis_level}"
        data: dict[str, Any] = {
            "prev_level": prev_crisis_level,
            "new_level": curr_crisis_level,
            "menace_level": curr_menace.get("menace_level", 0),
            "from_snapshot_id": from_snapshot_id,
            "to_snapshot_id": to_snapshot_id,
        }
        if isinstance(crisis_path, str) and crisis_path:
            data["crisis_path"] = crisis_path
        events.append(
            DetectedEvent(
                event_type="crisis_level_increased",
                summary=summary,
                data=data,
            )
        )

    # Fallen Empire awakening detection
    prev_fe = get_fallen_empires_by_id(prev)
    curr_fe = get_fallen_empires_by_id(curr)

    for empire_key, empire in curr_fe.items():
        if empire.get("status") == "awakened":
            prev_empire = prev_fe.get(empire_key, {})
            if prev_empire.get("status") == "dormant":
                name = empire.get("name") or "Unknown"
                archetype = empire.get("archetype", "Unknown")
                military_power = empire.get("military_power")
                power_text = f" ({military_power:,.0f} power)" if military_power else ""
                events.append(
                    DetectedEvent(
                        event_type="fallen_empire_awakened",
                        summary=f"Fallen Empire awakened: {name} ({archetype}){power_text}",
                        data={
                            "name": name,
                            "archetype": archetype,
                            "ethics": empire.get("ethics"),
                            "military_power": military_power,
                            "from_snapshot_id": from_snapshot_id,
                            "to_snapshot_id": to_snapshot_id,
                        },
                    )
                )

    # War in Heaven detection
    prev_fe_data = get_fallen_empires(prev)
    curr_fe_data = get_fallen_empires(curr)
    prev_war_in_heaven = prev_fe_data.get("war_in_heaven", False)
    curr_war_in_heaven = curr_fe_data.get("war_in_heaven", False)
    if not prev_war_in_heaven and curr_war_in_heaven:
        awakened_names = [e.get("name") for e in curr_fe.values() if e.get("status") == "awakened"]
        events.append(
            DetectedEvent(
                event_type="war_in_heaven_started",
                summary="War in Heaven has begun! Two Awakened Empires are at war.",
                data={
                    "awakened_empires": awakened_names,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Great Khan spawn/death detection
    prev_khan = get_great_khan(prev)
    curr_khan = get_great_khan(curr)

    prev_khan_risen = prev_khan.get("khan_risen", False)
    curr_khan_risen = curr_khan.get("khan_risen", False)
    curr_khan_status = curr_khan.get("khan_status")

    if not prev_khan_risen and curr_khan_risen:
        events.append(
            DetectedEvent(
                event_type="great_khan_spawned",
                summary="The Great Khan has arisen from the Marauders!",
                data={
                    "khan_country_id": curr_khan.get("khan_country_id"),
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    prev_khan_status = prev_khan.get("khan_status")
    # One gap can hold both the rise and the fall.
    if (
        prev_khan_status != "defeated"
        and curr_khan_status == "defeated"
        and (prev_khan_status == "active" or comparable("great_khan"))
    ):
        events.append(
            DetectedEvent(
                event_type="great_khan_died",
                summary="The Great Khan has fallen!",
                data={
                    "khan_country_id": prev_khan.get("khan_country_id"),
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Galactic Community join/leave detection
    prev_gc = get_galactic_community(prev)
    curr_gc = get_galactic_community(curr)

    prev_member = prev_gc.get("member", False)
    curr_member = curr_gc.get("member", False)
    if not prev_member and curr_member:
        events.append(
            DetectedEvent(
                event_type="galactic_community_joined",
                summary="Joined the Galactic Community",
                data={
                    "members_count": curr_gc.get("members_count", 0),
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    if prev_member and not curr_member:
        events.append(
            DetectedEvent(
                event_type="galactic_community_left",
                summary="Left the Galactic Community",
                data={
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    prev_council = prev_gc.get("council_member", False)
    curr_council = curr_gc.get("council_member", False)
    if not prev_council and curr_council:
        events.append(
            DetectedEvent(
                event_type="galactic_community_council_joined",
                summary="Joined the Galactic Council",
                data={
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Leaving the community also ends a council seat, and is its own event.
    if prev_council and not curr_council and curr_member:
        events.append(
            DetectedEvent(
                event_type="galactic_community_council_left",
                summary="Lost the seat on the Galactic Council",
                data={
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Tradition tree completion detection
    prev_finished_trees = get_finished_traditions(prev)
    curr_finished_trees = get_finished_traditions(curr)
    new_finished_trees = listed(sorted(curr_finished_trees - prev_finished_trees), "traditions", 5)
    for tree in new_finished_trees:
        tree_name = _format_tradition_tree_name(tree)
        events.append(
            DetectedEvent(
                event_type="tradition_tree_completed",
                summary=f"Completed the {tree_name} tradition tree",
                data={
                    "tree": tree,
                    "tree_name": tree_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    # Precursor homeworld discovered detection
    prev_homeworlds = get_discovered_homeworlds(prev)
    curr_homeworlds = get_discovered_homeworlds(curr)
    new_homeworlds = listed(sorted(curr_homeworlds - prev_homeworlds), "precursors", 3)
    for precursor_key in new_homeworlds:
        precursor_name = _get_precursor_name(precursor_key, curr)
        events.append(
            DetectedEvent(
                event_type="precursor_homeworld_discovered",
                summary=f"Discovered the {precursor_name} homeworld",
                data={
                    "precursor_key": precursor_key,
                    "precursor_name": precursor_name,
                    "from_snapshot_id": from_snapshot_id,
                    "to_snapshot_id": to_snapshot_id,
                },
            )
        )

    return events
