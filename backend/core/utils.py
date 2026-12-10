"""Shared utility functions for the backend.core package."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def safe_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except Exception:
        return None


def compute_save_hash_from_briefing(briefing: dict[str, Any]) -> str | None:
    """Compute a stable hash for deduping snapshots.

    Uses a compact, canonical projection of high-signal briefing fields so
    same-date updates with meaningful state changes are less likely to collide.
    """
    if not isinstance(briefing, dict):
        return None

    meta = briefing.get("meta", {}) if isinstance(briefing.get("meta", {}), dict) else {}
    military = (
        briefing.get("military", {}) if isinstance(briefing.get("military", {}), dict) else {}
    )
    economy = briefing.get("economy", {}) if isinstance(briefing.get("economy", {}), dict) else {}
    territory = (
        briefing.get("territory", {}) if isinstance(briefing.get("territory", {}), dict) else {}
    )
    technology = (
        briefing.get("technology", {}) if isinstance(briefing.get("technology", {}), dict) else {}
    )

    diplomacy = (
        briefing.get("diplomacy", {}) if isinstance(briefing.get("diplomacy", {}), dict) else {}
    )
    federation_details = (
        briefing.get("federation_details", {})
        if isinstance(briefing.get("federation_details", {}), dict)
        else {}
    )
    history = briefing.get("history", {}) if isinstance(briefing.get("history", {}), dict) else {}
    nomad = briefing.get("nomad", {}) if isinstance(briefing.get("nomad", {}), dict) else {}

    colonies = (
        territory.get("colonies", {}) if isinstance(territory.get("colonies", {}), dict) else {}
    )
    net_monthly = (
        economy.get("net_monthly", {}) if isinstance(economy.get("net_monthly", {}), dict) else {}
    )

    tech_count = (
        technology.get("completed_count")
        if technology.get("completed_count") is not None
        else technology.get("tech_count")
    )
    fleet_count = (
        military.get("military_fleets")
        if military.get("military_fleets") is not None
        else military.get("fleet_count")
    )

    history_sig: dict[str, Any] = {}
    if history:
        wars = history.get("wars") if isinstance(history.get("wars"), dict) else None
        if wars:
            history_sig["wars"] = {
                "count": wars.get("count"),
                "by_id": wars.get("by_id") if isinstance(wars.get("by_id"), dict) else None,
                "details_by_id": (
                    wars.get("details_by_id")
                    if isinstance(wars.get("details_by_id"), dict)
                    else None
                ),
                "wars": wars.get("wars") if not isinstance(wars.get("by_id"), dict) else None,
            }
        hist_tech = (
            history.get("technology") if isinstance(history.get("technology"), dict) else None
        )
        if hist_tech:
            techs = hist_tech.get("techs")
            history_sig["technology"] = {
                "count": hist_tech.get("count"),
                "techs": sorted(str(t) for t in techs) if isinstance(techs, list) else None,
            }
        policies = history.get("policies") if isinstance(history.get("policies"), dict) else None
        if policies:
            history_sig["policies"] = policies.get("policies", policies)
        edicts = history.get("edicts")
        if isinstance(edicts, dict):
            history_sig["edicts"] = edicts.get("edicts")
        elif isinstance(edicts, list):
            history_sig["edicts"] = edicts
        perks = (
            history.get("ascension_perks")
            if isinstance(history.get("ascension_perks"), dict)
            else None
        )
        if perks:
            history_sig["ascension_perks"] = perks.get("perks")
        traditions = (
            history.get("traditions") if isinstance(history.get("traditions"), dict) else None
        )
        if traditions:
            history_sig["traditions"] = traditions.get("finished_trees")
        hist_dip = history.get("diplomacy") if isinstance(history.get("diplomacy"), dict) else None
        if hist_dip:
            history_sig["diplomacy"] = {
                "allies": hist_dip.get("allies"),
                "rivals": hist_dip.get("rivals"),
                "treaties": hist_dip.get("treaties"),
                "known_empire_ids": hist_dip.get("known_empire_ids"),
            }
        subjects = history.get("subjects") if isinstance(history.get("subjects"), dict) else None
        if subjects:
            history_sig["subjects"] = {
                "as_overlord": subjects.get("as_overlord"),
                "as_subject": subjects.get("as_subject"),
            }
        megas = (
            history.get("megastructures")
            if isinstance(history.get("megastructures"), dict)
            else None
        )
        if megas and isinstance(megas.get("megastructures"), list):
            history_sig["megastructures"] = [
                (m.get("id"), m.get("type"), m.get("status"), m.get("stage"))
                for m in megas["megastructures"]
                if isinstance(m, dict)
            ]
        crisis = history.get("crisis") if isinstance(history.get("crisis"), dict) else None
        if crisis:
            history_sig["crisis"] = (
                crisis.get("active"),
                crisis.get("type"),
                crisis.get("defeated"),
            )
        fe = (
            history.get("fallen_empires")
            if isinstance(history.get("fallen_empires"), dict)
            else None
        )
        if fe:
            fe_list = fe.get("fallen_empires")
            history_sig["fallen_empires"] = {
                "war_in_heaven": fe.get("war_in_heaven"),
                "items": [
                    (item.get("country_id") or item.get("name"), item.get("status"))
                    for item in fe_list
                    if isinstance(item, dict)
                ]
                if isinstance(fe_list, list)
                else None,
            }
        lgate = history.get("lgate") if isinstance(history.get("lgate"), dict) else None
        if lgate:
            history_sig["lgate"] = (lgate.get("opened"), lgate.get("insights_collected"))
        menace = history.get("menace") if isinstance(history.get("menace"), dict) else None
        if menace:
            history_sig["menace"] = (menace.get("has_crisis_perk"), menace.get("crisis_level"))
        khan = history.get("great_khan") if isinstance(history.get("great_khan"), dict) else None
        if khan:
            history_sig["great_khan"] = (khan.get("khan_risen"), khan.get("khan_status"))
        gc = (
            history.get("galactic_community")
            if isinstance(history.get("galactic_community"), dict)
            else None
        )
        if gc:
            history_sig["galactic_community"] = (
                gc.get("exists"),
                gc.get("member"),
                gc.get("council_member"),
            )
        precursors = (
            history.get("precursors") if isinstance(history.get("precursors"), dict) else None
        )
        if precursors:
            history_sig["precursors"] = precursors.get("discovered_homeworlds")
        systems = history.get("systems") if isinstance(history.get("systems"), dict) else None
        if systems:
            history_sig["systems"] = (
                systems.get("count")
                if systems.get("count") is not None
                else systems.get("system_count")
            )
        leaders = history.get("leaders") if isinstance(history.get("leaders"), dict) else None
        if leaders:
            raw_leaders = leaders.get("leaders")
            history_sig["leaders"] = {
                "ruler_id": leaders.get("ruler_id"),
                "roster": [
                    (l.get("id"), l.get("death_date")) for l in raw_leaders if isinstance(l, dict)
                ]
                if isinstance(raw_leaders, list)
                else None,
            }
        geo = history.get("geography") if isinstance(history.get("geography"), dict) else None
        if geo and isinstance(geo.get("border_neighbors"), list):
            history_sig["border_neighbors"] = [
                n.get("empire_id") if n.get("empire_id") is not None else n.get("empire_name")
                for n in geo["border_neighbors"]
                if isinstance(n, dict)
            ]

    nomad_stage = None
    if nomad.get("is_nomadic") is True and isinstance(nomad.get("operational_reserves"), dict):
        nomad_stage = nomad["operational_reserves"].get("stage")

    situation = (
        briefing.get("situation", {}) if isinstance(briefing.get("situation", {}), dict) else {}
    )
    key_resources = (
        economy.get("key_resources", {})
        if isinstance(economy.get("key_resources", {}), dict)
        else {}
    )
    resources = (
        economy.get("resources", {}) if isinstance(economy.get("resources", {}), dict) else {}
    )
    resources_summary = (
        resources.get("summary", {}) if isinstance(resources.get("summary", {}), dict) else {}
    )
    pop_statistics = (
        economy.get("pop_statistics", {})
        if isinstance(economy.get("pop_statistics", {}), dict)
        else {}
    )
    total_pops = colonies.get("total_population")
    if total_pops is None:
        total_pops = pop_statistics.get("total_pops")
    research_total = key_resources.get("research_total")
    if research_total is None:
        research_total = resources_summary.get("research_total")
    telemetry_sig = {
        k: v
        for k, v in (
            ("tech_power", economy.get("tech_power")),
            ("economy_power", economy.get("economy_power")),
            ("total_pops", total_pops),
            ("research_total", research_total),
            ("trade_net", net_monthly.get("trade")),
            ("war_count", situation.get("war_count")),
        )
        if v is not None
    }

    signature: dict[str, Any] = {
        "date": meta.get("date"),
        "campaign_id": meta.get("campaign_id"),
        "player_id": meta.get("player_id"),
        "empire_name": meta.get("empire_name") or meta.get("name"),
        "military_power": military.get("military_power"),
        "fleet_count": fleet_count,
        "military_fleets": military.get("military_fleets"),
        "colony_count": colonies.get("total_count"),
        "tech_count": tech_count,
        "federation": diplomacy.get("federation"),
        "federation_name": federation_details.get("name"),
        "net_monthly": {
            "energy": net_monthly.get("energy"),
            "alloys": net_monthly.get("alloys"),
            "minerals": net_monthly.get("minerals"),
            "food": net_monthly.get("food"),
            "consumer_goods": net_monthly.get("consumer_goods"),
        },
    }
    if history_sig:
        signature["history"] = history_sig
    if nomad_stage is not None:
        signature["nomad_stage"] = nomad_stage
    if telemetry_sig:
        signature["telemetry"] = telemetry_sig

    has_signal = (
        any(
            value is not None
            for value in (
                signature["date"],
                signature["campaign_id"],
                signature["player_id"],
                signature["empire_name"],
                signature["military_power"],
                signature["fleet_count"],
                signature["military_fleets"],
                signature["colony_count"],
                signature["tech_count"],
                signature["federation"],
                signature["federation_name"],
                nomad_stage,
                *signature["net_monthly"].values(),
            )
        )
        or bool(history_sig)
        or bool(telemetry_sig)
    )
    if not has_signal:
        return None

    key_data = json.dumps(signature, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(key_data.encode("utf-8", errors="replace")).hexdigest()[:16]


def compute_legacy_snapshot_fingerprint(briefing: dict[str, Any]) -> str | None:
    """Compute the pre-1.1.4 (v1.1.3) snapshot fingerprint for upgrade deduplication."""
    if not isinstance(briefing, dict):
        return None

    meta = briefing.get("meta", {}) if isinstance(briefing.get("meta", {}), dict) else {}
    military = (
        briefing.get("military", {}) if isinstance(briefing.get("military", {}), dict) else {}
    )
    territory = (
        briefing.get("territory", {}) if isinstance(briefing.get("territory", {}), dict) else {}
    )
    economy = briefing.get("economy", {}) if isinstance(briefing.get("economy", {}), dict) else {}
    technology = (
        briefing.get("technology", {}) if isinstance(briefing.get("technology", {}), dict) else {}
    )
    colonies = (
        territory.get("colonies", {}) if isinstance(territory.get("colonies", {}), dict) else {}
    )
    net_monthly = (
        economy.get("net_monthly", {}) if isinstance(economy.get("net_monthly", {}), dict) else {}
    )

    signature = {
        "date": meta.get("date"),
        "campaign_id": meta.get("campaign_id"),
        "player_id": meta.get("player_id"),
        "empire_name": meta.get("empire_name") or meta.get("name"),
        "military_power": military.get("military_power"),
        "fleet_count": military.get("fleet_count"),
        "military_fleets": military.get("military_fleets"),
        "colony_count": colonies.get("total_count"),
        "tech_count": technology.get("tech_count"),
        "net_monthly": {
            "energy": net_monthly.get("energy"),
            "alloys": net_monthly.get("alloys"),
            "minerals": net_monthly.get("minerals"),
            "food": net_monthly.get("food"),
            "consumer_goods": net_monthly.get("consumer_goods"),
        },
    }

    has_signal = any(
        value is not None
        for value in (
            signature["date"],
            signature["campaign_id"],
            signature["player_id"],
            signature["empire_name"],
            signature["military_power"],
            signature["fleet_count"],
            signature["military_fleets"],
            signature["colony_count"],
            signature["tech_count"],
            *signature["net_monthly"].values(),
        )
    )
    if not has_signal:
        return None

    key_data = json.dumps(signature, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(key_data.encode("utf-8", errors="replace")).hexdigest()[:16]
