"""Build a provider-neutral, model-facing view of extracted campaign data."""

from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from typing import Any

from backend.core.briefing_names import briefing_key_names, briefing_value_name
from backend.core.json_utils import json_dumps
from stellaris_companion.campaign_evidence import (
    resolve_content_availability,
    resolve_empire_identity,
)
from stellaris_companion.evidence_policy import build_evidence_policy
from stellaris_companion.technology_names import (
    catalog_covers_game_version,
    name_usage,
    names_game_version,
    names_source,
    technology_display_name,
    technology_names_for,
    technology_variant_names,
)
from stellaris_save_extractor.diplomacy import INTEL_ALL_FLEETS, opinion_summary

MODEL_BRIEFING_SCHEMA_VERSION = 3

# Sections left as they are when values are given their in-game names: identity
# holds the raw IDs other code reads (model_context.empire_identity has the names),
# and technology is named by _name_technologies, which keeps research options by ID.
_SECTIONS_KEPT_AS_IDS = frozenset({"meta", "identity", "technology", "model_context"})
# Codes that instructions and code refer to by value, not things with a name on screen.
_FIELDS_KEPT_AS_IDS = frozenset({"country_type"})


def get_briefing_metadata(briefing: dict[str, Any]) -> dict[str, Any]:
    """Recover only copied version metadata from older model-facing snapshots.

    Old contexts can retain the source version after metadata compaction. Their
    derived availability and identity are never reused. Raw evidence stays intact.
    """
    metadata = briefing.get("meta")
    result = dict(metadata) if isinstance(metadata, dict) else {}
    previous_context = briefing.get("model_context")
    if not result.get("version") and isinstance(previous_context, dict):
        version = previous_context.get("game_version")
        if isinstance(version, str) and version.strip():
            result["version"] = version
    return result


def _resource_estimates(briefing: dict[str, Any]) -> list[dict[str, Any]]:
    """Estimate only stock-backed deficits observed together in this player snapshot."""
    economy = briefing.get("economy")
    if not isinstance(economy, dict):
        return []
    resources = economy.get("resources")
    if not isinstance(resources, dict):
        return []
    stocks = resources.get("stockpiles")
    balances = resources.get("net_monthly", economy.get("net_monthly"))
    if not isinstance(stocks, dict) or not isinstance(balances, dict):
        return []

    estimates = []
    for resource in ("energy", "minerals", "food", "consumer_goods", "alloys"):
        stock, net = stocks.get(resource), balances.get(resource)
        if any(type(x) not in (int, float) or not -math.inf < x < math.inf for x in (stock, net)):
            continue
        if stock < 0 or net >= 0:
            continue
        try:
            months = stock / -net
        except OverflowError:
            continue
        # A projection past 50 game years overstates the precision of a
        # single monthly balance, especially for a rounding-level deficit.
        if months <= 600:
            estimates.append(
                {
                    "resource": resource,
                    "stockpile": stock,
                    "net_monthly": net,
                    "months_at_current_rate": float(f"{months:.4g}"),
                }
            )
    return sorted(estimates, key=lambda row: row["months_at_current_rate"])


# Only known game categories and numeric values may enter the system-supplied
# summary. Free-form save and mod strings stay in the untrusted JSON.
_EXPENSE_CATEGORIES = frozenset(
    {
        "ships",
        "ship_components",
        "planet_jobs",
        "planet_pops",
        "pop_category_drones",
        "pop_category_slaves",
        "pop_category_bio_trophy",
        "pop_category_civilians",
        "starbase_modules",
        "starbase_buildings",
        "edicts",
        "trade_deals",
        "monthly_trades",
        "situations",
        "colonies",
        "orbital_ring_modules",
        "orbital_ring_buildings",
        "branch_office_buildings",
        "planet_buildings",
        "planet_districts",
        "starbase_stations",
        "station_gatherers",
        "station_researchers",
        "leader_scientists",
        "leader_commanders",
        "leader_officials",
        "pop_category_workers",
        "pop_category_specialists",
        "pop_category_rulers",
        "armies",
        "megastructures",
        "adopted_ideology",
        "campaigns",
        "commercial_pacts",
        "defensive_pacts",
        "federation",
        "megastructures_habitat",
        "migration_pacts",
        "non_aggression_pacts",
        "operations",
        "overlord_subsidy",
        "planet_administrators",
        "planet_ark_harvester",
        "planet_artisans",
        "planet_automated_jobs",
        "planet_biologists",
        "planet_branch_offices",
        "planet_buildings_clone_vats",
        "planet_buildings_hab_capital",
        "planet_buildings_storm_tech",
        "planet_buildings_strongholds",
        "planet_bureaucrats",
        "planet_chemists",
        "planet_civilians",
        "planet_culture_workers",
        "planet_deposits",
        "planet_districts_cities",
        "planet_districts_farming",
        "planet_districts_generator",
        "planet_districts_hab",
        "planet_districts_industrial",
        "planet_districts_mining",
        "planet_doctors",
        "planet_enforcers",
        "planet_engineers",
        "planet_entertainers",
        "planet_farmers",
        "planet_holdings",
        "planet_knights",
        "planet_managers",
        "planet_merchants",
        "planet_metallurgists",
        "planet_miners",
        "planet_physicists",
        "planet_politicians",
        "planet_pop_assemblers",
        "planet_pops_traits",
        "planet_refiners",
        "planet_researchers",
        "planet_resource_deficit",
        "planet_soldiers",
        "planet_technician",
        "planet_traders",
        "planet_translucers",
        "planet_zones",
        "pop_category_robot",
        "pop_category_slave",
        "rare_edicts",
        "research_agreements",
        "ship_edicts",
        "specimens",
        "starbase_arkship_upgrades",
        "starbase_arkships",
        "starbase_waystations",
        "starbase_waystations_modules",
        "starbases",
        "subject_tax",
        "trade_policy",
        "waystation_pacts",
    }
)


def is_deficit_question(question: str) -> bool:
    """Match the localized suggested questions and common typed variants."""
    folded = question.casefold()
    if re.search(
        r"\b(?:losing|negative|low on|out of|draining|burning through)\s+(?:my |our )?"
        r"(?:energy|credits|minerals?|food|consumer goods|alloys?|resources?)\b",
        folded,
    ):
        return True
    if re.search(
        r"\bfalta de (?:energ[ií]a|cr[ée]dito|minera|aliment|comida|bienes|bens|aleaci|liga"
        r"|recurso|influ|unida|com[eé]rcio)",
        folded,
    ):
        return True
    return any(
        term in folded
        for term in (
            "deficit",
            "déficit",
            "defizit",
            "赤字",
            "ďëƒïçïŧ",
            "shortage",
            "running out of",
            "mangel",
            "pénurie",
            "escasez",
            "不足",
            "短缺",
            # The first briefing can prioritize war or a crisis in the
            # appended question. Still include the verified reserve figures.
            "rank three priorities",
            "drei prioritäten",
            "tres prioridades",
            "trois priorités",
            "três prioridades",
            "優先順に3つ",
            "三项优先任务",
            "ŕàñķ~ ŧĥŕëë~ ṕŕïõŕïŧïëš",
        )
    )


def _brief_number(value: float) -> str:
    """Keep amounts compact without scientific notation or a spurious zero."""
    if 0 < abs(value) < 0.01:
        return "<0.01" if value > 0 else ">-0.01"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def deficit_summary(briefing: dict[str, Any], estimates: list[dict[str, Any]]) -> str:
    """Keep the most urgent verified balances near the question for small models."""
    if not estimates:
        return ""
    budget = briefing["economy"].get("budget_breakdown")
    by_resource = budget.get("by_resource") if isinstance(budget, dict) else None
    lines = ["CURRENT RESOURCE DEFICITS (player only, monthly):"]
    has_expense = False
    for row in estimates:
        resource = row["resource"]
        net = row["net_monthly"]
        months = _brief_number(row["months_at_current_rate"])
        unit = "month" if months == "1" else "months"
        line = (
            f"{resource.replace('_', ' ').capitalize()}: {_brief_number(row['stockpile'])} in reserve, "
            f"net {_brief_number(net)} per month. About {months} {unit} "
            "until depleted if unchanged."
        )
        entry = by_resource.get(resource) if isinstance(by_resource, dict) else None
        if isinstance(entry, dict) and entry.get("net") == net:
            expenses = entry.get("top_expenses")
            if isinstance(expenses, list) and expenses and isinstance(expenses[0], dict):
                source, amount = expenses[0].get("source"), expenses[0].get("amount")
                if (
                    isinstance(source, str)
                    and source in _EXPENSE_CATEGORIES
                    and type(amount) in (int, float)
                    and 0 < amount < math.inf
                ):
                    has_expense = True
                    line += (
                        f" Largest recorded expense: {source.replace('_', ' ')} "
                        f"({_brief_number(amount)}/month)."
                    )
        lines.append(line)
    expense_hint = "Name the largest recorded expense where listed. " if has_expense else ""
    lines.append(
        "For a deficit question, start with the matching figures above. "
        f"{expense_hint}Suggest a concrete first check. Do not invent causes. "
        "Keep each priority to one short sentence."
    )
    return "\n".join(lines)


def build_model_briefing(briefing: dict[str, Any]) -> dict[str, Any]:
    """Return extracted data plus explicit semantics shared by every model provider.

    The stored briefing remains the lossless extraction artifact. This view adds the
    interpretation rules models need without changing save-derived values.
    """
    if not isinstance(briefing, dict):
        return {}

    result = deepcopy(briefing)
    meta = get_briefing_metadata(result)
    # This legacy field is our old set-difference heuristic, not a save observation.
    # Preserve it in storage, but do not keep presenting a known-bad inference to models.
    if isinstance(result.get("meta"), dict):
        result["meta"].pop("missing_dlcs", None)
    version = str(meta.get("version") or "").strip()
    major_version = _major_version(version)

    _project_model_history(result)
    _strip_model_spoilers(result)
    _add_model_facing_war_stats(result)

    population: dict[str, Any] = {
        "unit": "in-game population",
        "instruction": "Report population values as provided; do not reinterpret them as jobs.",
    }
    if major_version is not None and major_version >= 4:
        population.update(
            {
                "scale": (
                    "Stellaris 4.x populations are intentionally measured in the thousands; "
                    "these values are normal and are not legacy one-pop counts."
                ),
                "workforce_rule": (
                    "Each population supplies 1 workforce and a typical job consumes about "
                    "100 workforce. Population and filled jobs are not interchangeable."
                ),
            }
        )

    result["model_context"] = {
        "schema_version": MODEL_BRIEFING_SCHEMA_VERSION,
        "game_version": version or None,
        "content_availability": resolve_content_availability(meta),
        "empire_identity": resolve_empire_identity(result.get("identity")),
        "population": population,
        "diplomacy": {
            "ordinary_empire_country_type": "default",
            "instruction": (
                "relations can include pirates, enclaves, marauders, space fauna, primitives, "
                "and fallen empires. Use diplomacy.empire_count for contacted empires and "
                "country_type to identify special contacts."
            ),
            "opinion_rule": (
                "opinion is the player's opinion of that empire; opinion_of_player is that "
                "empire's opinion of the player. Use opinion_of_player to judge who is friendly, "
                "who may accept a treaty and who may attack; when it is missing, say their "
                "opinion is not recorded. rivals_player and closed_borders_to_player are stances "
                "that empire took against the player."
            ),
            "known_empires": (
                "diplomacy.known_empires has one entry for each ordinary empire the player has "
                "met, with only what their intel on it shows in the game. Use it to compare "
                "fleets and to say who likes or hates whom: rivals, dislikes, disliked_by and "
                "liked_by are about the other empires, strongest first, and leave out the "
                "player. From 30 intel, fleet compares its military power with the player's; from "
                "90, military_power and times_our_military_power give it exactly. An empire's opinions of others need 50 intel "
                "on that empire. When a fact is missing, say the player's intel is too low to "
                "tell, not that the save does not record it."
            ),
            "subject_agreements": (
                "Only subjects.as_overlord and subjects.as_subject are agreements in force. "
                "subjects.unaccepted holds demands that never took effect. The save can keep them "
                "for decades, so check years_ago: an old one is history. Do not present it as a "
                "current demand, a threat or a sign of how that empire sees the player today."
            ),
        },
        "threats": {
            "instruction": (
                "Dormant fallen empires and living leviathans are background powers, not "
                "ordinary diplomatic partners or near-term threats without explicit border, "
                "hostility, awakening, or path-blocking evidence."
            )
        },
        "military": {
            "wars": {
                "war_goal_rule": (
                    "war_goal is always the attacker's goal. Use our_war_goal and their_war_goal "
                    "to say what each side wants."
                ),
                "participation_scope": (
                    "battle_stats cover only engagements where the player country directly "
                    "participated; allied-only engagements are excluded."
                ),
                "side_scope": (
                    "Victory and casualty fields are parent-war coalition totals. In a "
                    "multi-country engagement, our_side losses may include allied casualties."
                ),
                "assessment_rule": (
                    "Battle history is tactical evidence, not a complete measure of overall war "
                    "progress. Consider occupation, war goals, controlled capitals and systems, "
                    "and current military strength before declaring a war won or lost."
                ),
                "preferred_fields": (
                    "Use the explicit player_involved_battles, our_side_victories, "
                    "opposing_side_victories, our_side_ship_losses, and "
                    "opposing_side_ship_losses aliases when discussing battle history."
                ),
            }
        },
        "evidence": build_evidence_policy(),
    }
    technology = _name_technologies(result.get("technology"), version)
    if technology:
        result["model_context"]["technology"] = technology
    if _name_values(result):
        result["model_context"]["names"] = {
            "source": names_source(),
            "instruction": (
                "Buildings, districts, traditions, ascension perks, traits, starbase modules, "
                "megastructures and similar values in this briefing are written as the "
                "player's own game shows them. Use those names exactly as written. A value "
                "still written as an ID (lowercase_words_joined_by_underscores) has no "
                "in-game name here: describe it in plain words and never present a name "
                "guessed from it as the exact in-game name."
            ),
        }
    situation = result.get("situation")
    if isinstance(situation, dict) and situation.get("active_situations"):
        result["model_context"]["active_situations"] = {
            "instruction": (
                "situation.active_situations is the player's Situation Log. progress runs from 0 "
                "to progress_when_full, and change_last_month is how much it moved last month. "
                "For an entry with shortage_of, a positive change means the shortage is getting "
                "worse: the empire defaults when it is full, and it is over at 0. Raise a "
                "worsening shortage before other economic advice; months_until_default assumes "
                "the same change every month. For any other entry the save does not say whether "
                "full is a good or a bad outcome, so do not claim either."
            ),
        }
    if isinstance(result.get("ideology"), dict):
        result["model_context"]["ideology"] = _ideology_rules()
    nomad = result.get("nomad")
    if isinstance(nomad, dict) and nomad.get("is_nomadic") is True:
        result["model_context"]["nomad_economy"] = _nomad_economy_rules(version)
    elif isinstance(result.get("economy"), dict):
        result["model_context"]["economy"] = {
            # Read raw IDs before display-name localization changes resource keys.
            "resource_estimates": _resource_estimates(briefing),
            "instruction": (
                "Use months_at_current_rate only as an estimate if the monthly balance holds. "
                "Do not infer depletion from missing reserves. For a deficit, check "
                "budget_breakdown.by_resource and name the largest recorded expense when relevant. "
                "A large expense alone does not prove what changed. Suggest a concrete next action."
            ),
        }
    return result


def _name_values(briefing: dict[str, Any]) -> int:
    """Replace save IDs with the installed game's names, in place; return how many.

    The save records a building as ``building_factory_3`` and the player sees
    "Civilian Repli-Complexes". Values are renamed, and the keys of the few dicts
    that are keyed by save IDs (a tradition tree, a ship class), and only when the
    installed game has a name for that kind of thing; without an install nothing
    changes.
    """
    renamed = 0

    def name(value: Any, section: str, field: str) -> Any:
        nonlocal renamed
        if isinstance(value, str):
            shown = briefing_value_name(value, section, field)
            if shown and shown != value:
                renamed += 1
                return shown
        elif isinstance(value, list):
            value[:] = [name(item, section, field) for item in value]
        elif isinstance(value, dict):
            for key, item in value.items():
                if key not in _FIELDS_KEPT_AS_IDS:
                    value[key] = name(item, section, str(key))
            key_names = briefing_key_names(value, section, field)
            if key_names:
                renamed += len(key_names)
                items = [(key_names.get(key, key), item) for key, item in value.items()]
                value.clear()
                value.update(items)
        return value

    for section, value in briefing.items():
        if section not in _SECTIONS_KEPT_AS_IDS:
            name(value, section, "")
    return renamed


def _name_technologies(technology: Any, game_version: str) -> dict[str, Any] | None:
    """Give the model in-game technology names; the save only records internal IDs.

    Researched technologies are renamed in place in this model-facing copy, which
    costs nothing: a name is about as long as its ID. Current research and the
    research options keep their IDs and are named alongside, with the other names
    an empire-specific variant can show.
    """
    if not isinstance(technology, dict):
        return None
    identifiers: list[Any] = []
    for group in (technology.get("in_progress"), technology.get("available_techs")):
        if not isinstance(group, dict):
            continue
        for value in group.values():
            if isinstance(value, dict):
                identifiers.append(value.get("tech"))
                queued = value.get("queued_techs")
                identifiers.extend(queued if isinstance(queued, list) else [])
            elif isinstance(value, list):
                identifiers.extend(value)
    researched = technology.get("researched_techs")
    has_researched = isinstance(researched, list) and bool(researched)
    if has_researched:
        technology["researched_techs"] = [
            technology_display_name(identifier) or identifier for identifier in researched
        ]
    if not has_researched and not any(isinstance(i, str) and i for i in identifiers):
        return None

    names = technology_names_for(identifiers)
    context: dict[str, Any] = {
        "names": names,
        "names_source": names_source(),
        "instruction": (
            "Saves record technologies by internal ID, which often differs from what the "
            "player sees: tech_cryostasis_1 is Automated Colony Ships. names gives the "
            "in-game name of each ID in technology.in_progress and "
            "technology.available_techs, and technology.researched_techs already lists "
            "in-game names. A technology in in_progress (tech or queued_techs) is not "
            "researched yet; special_project means that field is working on a project first. "
            f"Refer to technologies by these names, {name_usage()}, "
            "and match a technology the player mentions against them before saying it is "
            "missing. An entry that still looks like an ID (tech_...) is one these names do not "
            "cover (a mod, or a newer game): never present it, or a name guessed from it, as the exact in-game "
            "name, and never invent an ID."
        ),
    }
    also_shown_as = {
        identifier: list(variants)
        for identifier in names
        if (variants := technology_variant_names(identifier))
    }
    if also_shown_as:
        context["also_shown_as"] = also_shown_as
        context["variant_rule"] = (
            "Some empire types (Wilderness, Nomads and others) see a technology under the "
            "also_shown_as name instead. The save does not say which; treat both as the same "
            "technology."
        )
    if catalog_covers_game_version(game_version, names_game_version()) is False:
        context["catalog_note"] = (
            f"This save is from {game_version}, newer than the name catalog "
            f"({names_game_version()}). Technologies added or renamed since may be missing or "
            "out of date here."
        )
    return context


def _nomad_economy_rules(version: str) -> dict[str, str]:
    """Rules for reading a Nomad empire's economy, regardless of the question asked."""
    parsed = _version_tuple(version)
    if parsed is not None and parsed >= (4, 4, 5):
        pool = (
            "Energy Credits and Minerals are pooled as Operational Reserves "
            "(nomad.operational_reserves.current); one point equals one Mineral or one "
            "Energy Credit."
        )
    else:
        pool = (
            "Energy Credits and Minerals are pooled as Operational Reserves "
            "(nomad.operational_reserves.current). The conversion rate changed in 4.4.5; "
            "do not assume a ratio for this version."
        )
    return {
        "applies_to": "This empire is Nomadic. These rules override settled-empire assumptions.",
        "operational_reserves": (
            f"{pool} Judge affordability and economic health against this pool and its "
            "stage, not against separate Energy and Mineral balances, and do not add them "
            "together yourself."
        ),
        "monthly_lines": (
            "Negative or missing monthly Mineral and Energy lines are normal for Nomads. "
            "Income arrives in lumps from harvesting and from collecting Waystation and "
            "Logistic Ship stockpiles, which do not appear as monthly production. The save "
            "holds the reserves' level and stage, not a monthly change, so do not state one; "
            "operational_reserves.festival_upkeep_last_month, when present, is only what the "
            "Festival approach drained last month. Never diagnose failing mining or an "
            "unhealthy economy from the empire balance alone."
        ),
        "stages": (
            "Reserve stages are critical, low, medium and high. Critical brings severe "
            "research and production penalties. The approach (conserve, balance, burn, "
            "festival) sets how fast reserves are spent."
        ),
        "collection_chain": (
            "Waystations collect resources into their own stockpile until a Logistic Ship "
            "or Arkship collects them; Logistic Ships carry cargo back to the Arkships. Use "
            "nomad.waystations and nomad.logistic_ships for this chain."
        ),
        "missing_data": (
            "If reserves, stockpiles or cargo are absent from the data, say the save "
            "information is not available rather than inferring the economy is unhealthy."
        ),
        "market": "Minerals and Energy can be bought on the market but not sold.",
    }


def _ideology_rules() -> dict[str, str]:
    """Rules for reading the Willpower section of a briefing."""
    return {
        "followed": (
            "ideology.followed is the Ideology the player's empire follows; null means it "
            "follows none. player_is_authority says whether the player leads it. A tenet with "
            "active false, or marked not active, is chosen but not in effect for the player "
            "yet."
        ),
        "strength": (
            "strength.current is the player's own Ideological Strength, from 0 to 1,000. "
            "momentum is the total of its monthly gains and losses over the last 10 years, "
            "or since adoption if that is shorter. Strength spent through the Ideological "
            "Leverage policy is not part of momentum, so a fall from 1,000 to 750 is not by "
            "itself a sign of trouble."
        ),
        "other_ideologies": (
            "Only Ideologies the player has intel on are listed. authority null means the "
            "leader is not known to the player. Tenets and authority_strength appear only at "
            "full intel (100): when they are missing, say more intel is needed and do not "
            "guess them."
        ),
        "fanatic_factions": (
            "These are Fanatic Factions inside the player's own empire. "
            "supports_our_ideology false means the faction backs a foreign Ideology or none."
        ),
        "cultural_envoys": (
            "Some empires see Cultural Envoys under another name, such as Academy Ship "
            "(Materialist), Divine Messenger (Spiritualist), Doctrine Carrier (Authoritarian) "
            "or Liberation Vessel (Egalitarian). They need an Official aboard: "
            "without_official counts those that have none. converting means the ship has an "
            "order to convert its target colony."
        ),
        "force_of_will": (
            "level is the Ambition level reached, up to 5. Force of Will uses the game's "
            "crisis progression in the save but does not make the player a crisis empire."
        ),
        "missing_data": (
            "A part listed under unavailable could not be read from this save. Galactic Halls "
            "built as Nomad Waystation modules are not listed."
        ),
    }


def _version_tuple(version: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _project_model_history(briefing: dict[str, Any]) -> None:
    """Replace duplicated briefing['history'] with an explicit non-spoiler allow-list.

    The full HISTORY_SIGNALS payload stays in SQLite for snapshot event detection,
    while models only receive unique history fields not already present in top-level
    briefing sections.
    """
    raw_history = briefing.get("history")
    if not isinstance(raw_history, dict):
        return

    projected: dict[str, Any] = {}

    edicts = raw_history.get("edicts")
    if edicts:
        projected["edicts"] = edicts

    galaxy = raw_history.get("galaxy")
    if isinstance(galaxy, dict) and galaxy:
        safe_galaxy = {k: v for k, v in galaxy.items() if k != "crisis_type" and v is not None}
        if safe_galaxy:
            projected["galaxy"] = safe_galaxy

    unread = raw_history.get("unread")
    if isinstance(unread, list) and unread:
        projected["unread"] = unread

    leaders = raw_history.get("leaders")
    if isinstance(leaders, dict):
        ruler_evidence: dict[str, Any] = {}
        if leaders.get("ruler_id") is not None:
            ruler_evidence["ruler_id"] = leaders["ruler_id"]
        if leaders.get("ruler_name"):
            ruler_evidence["ruler_name"] = leaders["ruler_name"]
        if ruler_evidence:
            projected["ruler"] = ruler_evidence

    subjects = raw_history.get("subjects")
    if isinstance(subjects, dict) and (
        subjects.get("as_overlord") or subjects.get("as_subject") or subjects.get("subject_details")
    ):
        projected["subjects"] = subjects

    if projected:
        briefing["history"] = projected
    else:
        briefing.pop("history", None)


# Shown for a border empire the player has not contacted yet.
UNCONTACTED_EMPIRE_NAME = "Unknown Empire"  # matches geography.UNKNOWN_EMPIRE_NAME

_DIPLOMATIC_EMPIRE_TYPES = frozenset({"default", "fallen_empire", "awakened_fallen_empire"})
_ACTIVE_RELATION_KEYS = (
    "alliance",
    "rival",
    "defensive_pact",
    "non_aggression_pact",
    "commercial_pact",
    "research_agreement",
    "migration_treaty",
    "embassy",
    "has_truce",
)


def _relation_has_contact(rel: dict[str, Any], enforce_positive_contact: bool) -> bool:
    """Return False when a diplomacy relation entry represents an uncontacted empire."""
    if rel.get("has_contact") is False:
        return False
    comms = rel.get("communications")
    if isinstance(comms, str) and comms.strip().lower() == "no":
        return False
    if enforce_positive_contact:
        if rel.get("has_contact") is True:
            return True
        if isinstance(comms, str) and comms.strip().lower() == "yes":
            return True
        return any(bool(rel.get(key)) for key in _ACTIVE_RELATION_KEYS)
    return True


def _strip_model_spoilers(briefing: dict[str, Any]) -> None:
    """Defense-in-depth stripping of hidden-state spoiler fields from model payloads."""
    species = briefing.get("species")
    if isinstance(species, dict):
        species.pop("galaxy_summary", None)

    leviathans = briefing.get("leviathans")
    if isinstance(leviathans, dict):
        lev_list = leviathans.get("leviathans")
        if isinstance(lev_list, list):
            for entry in lev_list:
                if isinstance(entry, dict):
                    entry.pop("reward", None)

    filtered_any_uncontacted = False
    visible_country_ids: set[str] = set()
    visible_empire_names: set[str] = set()
    uncontacted_country_ids: set[str] = set()
    uncontacted_empire_names: set[str] = set()

    # Whether the relation list says which empires the player has met. Without
    # it, nothing beyond explicit has_contact flags can be filtered.
    contacts_known = False

    diplomacy = briefing.get("diplomacy")
    if isinstance(diplomacy, dict):
        relations = diplomacy.get("relations")
        if isinstance(relations, list):
            dict_relations = [rel for rel in relations if isinstance(rel, dict)]
            contacts_known = not diplomacy.get("error") and bool(
                not relations or any(rel.get("country_id") is not None for rel in dict_relations)
            )
            enforce_positive_contact = any(
                "has_contact" in rel or "communications" in rel or "country_id" in rel
                for rel in dict_relations
            )
            visible_relations: list[Any] = []
            hidden_names: list[str] = []
            for rel in relations:
                if not isinstance(rel, dict):
                    visible_relations.append(rel)
                    continue
                if _relation_has_contact(rel, enforce_positive_contact):
                    visible_relations.append(rel)
                    if rel.get("country_id") is not None:
                        visible_country_ids.add(str(rel["country_id"]))
                    if isinstance(rel.get("empire_name"), str) and rel["empire_name"]:
                        visible_empire_names.add(rel["empire_name"])
                else:
                    if rel.get("country_id") is not None:
                        uncontacted_country_ids.add(str(rel["country_id"]))
                    if isinstance(rel.get("empire_name"), str) and rel["empire_name"]:
                        hidden_names.append(rel["empire_name"])

            uncontacted_empire_names = set(hidden_names) - visible_empire_names
            filtered_any_uncontacted = len(visible_relations) < len(relations)
            visible_dict_relations = [rel for rel in visible_relations if isinstance(rel, dict)]
            diplomacy["relations"] = visible_relations

            if filtered_any_uncontacted:
                if "relation_count" in diplomacy:
                    diplomacy["relation_count"] = len(visible_relations)
                has_country_type = any("country_type" in rel for rel in dict_relations)
                if "empire_count" in diplomacy or has_country_type:
                    diplomacy["empire_count"] = (
                        sum(
                            1
                            for rel in visible_dict_relations
                            if rel.get("country_type") in _DIPLOMATIC_EMPIRE_TYPES
                        )
                        if has_country_type
                        else len(visible_relations)
                    )
                if isinstance(diplomacy.get("summary"), dict):
                    summary = diplomacy["summary"]
                    if "total_contacts" in summary:
                        summary["total_contacts"] = len(visible_relations)
                    if any(k in summary for k in ("positive", "negative", "neutral")):
                        counts = opinion_summary(visible_dict_relations)
                        summary.pop("unknown", None)
                        summary.update(
                            {k: v for k, v in counts.items() if k in summary or k == "unknown"}
                        )
                if "relations_by_type" in diplomacy and isinstance(
                    diplomacy.get("relations_by_type"), dict
                ):
                    by_type: dict[str, int] = {}
                    for rel in visible_dict_relations:
                        ctype = rel.get("country_type") or "unknown"
                        by_type[ctype] = by_type.get(ctype, 0) + 1
                    diplomacy["relations_by_type"] = by_type

                for partner_key in (
                    "allies",
                    "rivals",
                    "defensive_pacts",
                    "non_aggression_pacts",
                    "closed_borders",
                    "migration_treaties",
                    "commercial_pacts",
                ):
                    partners = diplomacy.get(partner_key)
                    if isinstance(partners, list):
                        diplomacy[partner_key] = [
                            p
                            for p in partners
                            if not (
                                isinstance(p, dict)
                                and (
                                    (
                                        p.get("id") is not None
                                        and str(p["id"]) not in visible_country_ids
                                    )
                                    or (
                                        p.get("country_id") is not None
                                        and str(p["country_id"]) not in visible_country_ids
                                    )
                                )
                            )
                        ]
                treaties = diplomacy.get("treaties")
                if isinstance(treaties, list):
                    diplomacy["treaties"] = [
                        t
                        for t in treaties
                        if not (
                            isinstance(t, dict)
                            and t.get("country_id") is not None
                            and str(t["country_id"]) not in visible_country_ids
                        )
                    ]

            if contacts_known:
                espionage = diplomacy.get("espionage")
                if isinstance(espionage, dict) and isinstance(espionage.get("operations"), list):
                    espionage["operations"] = [
                        op
                        for op in espionage["operations"]
                        if not (
                            isinstance(op, dict)
                            and op.get("target_country_id") is not None
                            and str(op["target_country_id"]) not in visible_country_ids
                        )
                    ]
                    espionage["count"] = len(espionage["operations"])

        # Bound model-facing subject agreement details while preserving the full
        # count (complete briefings keep up to 50 for Chronicle history diffing).
        subjects = diplomacy.get("subjects")
        if isinstance(subjects, dict):
            as_overlord = subjects.get("as_overlord")
            if isinstance(as_overlord, dict) and isinstance(as_overlord.get("subjects"), list):
                as_overlord["subjects"] = as_overlord["subjects"][:15]
            as_subject = subjects.get("as_subject")
            if isinstance(as_subject, dict) and isinstance(as_subject.get("overlords"), list):
                as_subject["overlords"] = as_subject["overlords"][:5]

    economy = briefing.get("economy")
    if isinstance(economy, dict):
        market = economy.get("market")
        if isinstance(market, dict):
            host_id = market.get("galactic_market_host_country_id")
            meta_dict = briefing.get("meta") if isinstance(briefing.get("meta"), dict) else {}
            player_id = meta_dict.get("player_id")
            is_player_host = player_id is not None and str(host_id) == str(player_id)
            if not market.get("player_has_galactic_access") or (
                contacts_known
                and host_id is not None
                and not is_player_host
                and str(host_id) not in visible_country_ids
            ):
                market.pop("galactic_market_host_country_id", None)
                market.pop("galactic_market_host_name", None)

    if isinstance(species, dict) and filtered_any_uncontacted:
        known = species.get("known_empire_species")
        if isinstance(known, list):
            species["known_empire_species"] = [
                sp
                for sp in known
                if not (
                    isinstance(sp, dict)
                    and (
                        (
                            sp.get("country_id") is not None
                            and str(sp["country_id"]) in uncontacted_country_ids
                        )
                        or (
                            isinstance(sp.get("empire"), str)
                            and sp["empire"] in uncontacted_empire_names
                        )
                    )
                )
            ]
        if isinstance(species.get("_note"), str):
            kept_count = (
                len(species["known_empire_species"])
                if isinstance(species.get("known_empire_species"), list)
                else 0
            )
            species["_note"] = (
                f"Species data covers your empire and {kept_count} "
                f"diplomatically contacted empires in detail; uncontacted species "
                f"and gene-modded subspecies are not included."
            )

    def _keep_fallen_empire(fe: Any) -> bool:
        # Fallen empires stay hidden until met. A never-met one has no relation
        # entry at all, so it is kept only when its id is a contacted relation.
        if not isinstance(fe, dict):
            return True
        if fe.get("has_contact") is not None:
            return fe["has_contact"] is True
        if not contacts_known:
            return True
        cid = fe.get("country_id") if fe.get("country_id") is not None else fe.get("id")
        if cid is None:
            return False
        return str(cid) in visible_country_ids

    for section_key in ("strategic_geography", "geography"):
        section = briefing.get(section_key)
        if not isinstance(section, dict):
            continue
        borders = section.get("border_neighbors")
        if isinstance(borders, list):
            # Border empires are shown even before contact: the player can see
            # their borders on the map. The extractor names an uncontacted one
            # with a placeholder (has_contact False); one without that flag whose
            # id is not among the contacted relations gets the placeholder here.
            for border in borders:
                if (
                    isinstance(border, dict)
                    and border.get("has_contact") is None
                    and contacts_known
                    and border.get("empire_id") is not None
                    and str(border["empire_id"]) not in visible_country_ids
                ):
                    border["empire_name"] = UNCONTACTED_EMPIRE_NAME
                    border["has_contact"] = False
        fallen = section.get("fallen_empires")
        if isinstance(fallen, list):
            section["fallen_empires"] = [fe for fe in fallen if _keep_fallen_empire(fe)]

    top_fallen = briefing.get("fallen_empires")
    if isinstance(top_fallen, dict):
        fe_list = top_fallen.get("fallen_empires")
        if isinstance(fe_list, list):
            for fe in fe_list:
                # Exact strength needs high intel; ``fleet`` holds what lower intel shows.
                if isinstance(fe, dict) and fe.get("intel", 100) < INTEL_ALL_FLEETS:
                    fe.pop("military_power", None)
                    fe.pop("power_ratio", None)
            kept_fe: list[Any] = []
            hidden_fe: list[Any] = []
            for fe in fe_list:
                (kept_fe if _keep_fallen_empire(fe) else hidden_fe).append(fe)
            kept_ids = {
                str(fe["country_id"])
                for fe in kept_fe
                if isinstance(fe, dict) and fe.get("country_id") is not None
            }
            kept_names = {
                fe["name"]
                for fe in kept_fe
                if isinstance(fe, dict) and isinstance(fe.get("name"), str)
            }
            hidden_names = {
                fe["name"]
                for fe in hidden_fe
                if isinstance(fe, dict) and isinstance(fe.get("name"), str)
            } - kept_names

            top_fallen["fallen_empires"] = kept_fe
            top_fallen["total_count"] = len(kept_fe)
            top_fallen["dormant_count"] = sum(
                1 for fe in kept_fe if isinstance(fe, dict) and fe.get("status") == "dormant"
            )
            top_fallen["awakened_count"] = sum(
                1 for fe in kept_fe if isinstance(fe, dict) and fe.get("status") == "awakened"
            )
            situation = briefing.get("situation")
            if isinstance(situation, dict) and isinstance(situation.get("fallen_empires"), dict):
                if kept_fe:
                    sit_fe = situation["fallen_empires"]
                    sit_fe["total_count"] = top_fallen["total_count"]
                    sit_fe["dormant_count"] = top_fallen["dormant_count"]
                    sit_fe["awakened_count"] = top_fallen["awakened_count"]
                    if isinstance(sit_fe.get("empires"), list):
                        # Situation entries come from the same list; older ones
                        # carry only the name.
                        sit_fe["empires"] = [
                            fe
                            for fe in sit_fe["empires"]
                            if not isinstance(fe, dict)
                            or (
                                str(fe["country_id"]) in kept_ids
                                if fe.get("country_id") is not None
                                else fe.get("name") not in hidden_names
                            )
                        ]
                else:
                    situation.pop("fallen_empires", None)
    elif isinstance(top_fallen, list):
        briefing["fallen_empires"] = [fe for fe in top_fallen if _keep_fallen_empire(fe)]

    situation = briefing.get("situation")
    if (
        isinstance(situation, dict)
        and isinstance(diplomacy, dict)
        and isinstance(diplomacy.get("relation_count"), int)
        and "contact_count" in situation
    ):
        # Both come from the same relation list, which is filtered above.
        situation["contact_count"] = diplomacy["relation_count"]
        situation["contacts_made"] = diplomacy["relation_count"] > 0
        if "empire_count" in situation and isinstance(diplomacy.get("empire_count"), int):
            situation["empire_count"] = diplomacy["empire_count"]


def _add_model_facing_war_stats(briefing: dict[str, Any]) -> None:
    """Add unambiguous aliases without changing the stored extraction artifact."""
    aliases = {
        "player_involved_battles": "total_battles",
        "our_side_victories": "our_victories",
        "opposing_side_victories": "their_victories",
        "unknown_outcomes": "unknown_outcomes",
        "our_side_ship_losses": "our_ship_losses",
        "opposing_side_ship_losses": "their_ship_losses",
        "our_side_army_losses": "our_army_losses",
        "opposing_side_army_losses": "their_army_losses",
    }

    def _apply_aliases(wars_list: Any) -> None:
        if not isinstance(wars_list, list):
            return
        for war in wars_list:
            if not isinstance(war, dict):
                continue
            stats = war.get("battle_stats")
            if not isinstance(stats, dict):
                continue
            for alias, source in aliases.items():
                if source in stats:
                    stats[alias] = stats[source]

    military = briefing.get("military")
    if isinstance(military, dict):
        wars_block = military.get("wars")
        if isinstance(wars_block, dict):
            _apply_aliases(wars_block.get("wars"))

    situation = briefing.get("situation")
    if isinstance(situation, dict):
        _apply_aliases(situation.get("wars"))


def build_model_briefing_json(raw_briefing_json: str) -> str:
    """Convert a stored briefing JSON string into the model-facing contract."""
    try:
        briefing = json.loads(raw_briefing_json)
    except (TypeError, ValueError):
        return raw_briefing_json
    if not isinstance(briefing, dict):
        return raw_briefing_json
    return json_dumps(build_model_briefing(briefing), default=str)


def _major_version(version: str) -> int | None:
    match = re.search(r"(?:^|\bv)(\d+)(?:\.\d+)", version, flags=re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1))
