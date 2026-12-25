"""What the Advisor is told matches what the save says, on hand-written saves."""

from __future__ import annotations

import json

import pytest

from backend.core.chronicle import ChronicleGenerator
from backend.core.chronicle_store import compact_chronicle_context
from backend.core.model_briefing import build_model_briefing
from stellaris_save_extractor.fleet_classification import classify_owned_fleet
from tests.report_regressions._synthetic import ingest_synthetic_save

NULL_ID = "4294967295"


def _empire(name: str, toward_player: dict | None = None, **fields) -> dict:
    country = {"type": "default", "name": {"key": name, "literal": "yes"}, **fields}
    if toward_player is not None:
        country["relations_manager"] = {"relation": [{"country": "0", **toward_player}]}
    return country


def _sections() -> dict:
    return {
        "player": [{"name": "tester", "country": "0"}],
        "galaxy": {"difficulty": "grand_admiral"},
        "country": {
            "0": _empire(
                "Players",
                founder_species_ref="1",
                used_naval_capacity="60",
                ascension_perks=["ap_become_the_crisis"],
                modules={"standard_economy_module": {"resources": {"menace": "1500"}}},
                fleets_manager={"owned_fleets": [{"fleet": "7"}, {"fleet": "8"}]},
                events={
                    "special_project": [
                        {"id": "1", "days_left": "-1"},
                        {"id": "2", "days_left": "509"},
                        {
                            "id": "3",
                            "special_project": "CRYSTALS_PROJECT",
                            "status": "in_progress",
                        },
                        {
                            "id": "4",
                            "special_project": "CYBREX_ARCHEOLOGY_8",
                            "status": "completed",
                            "days_left": "100",
                        },
                    ]
                },
                flags={"first_league_intro": "1", "league_world_found": "2"},
                tech_status={
                    "technology": ["tech_lgate_activation"],
                    "level": ["1"],
                    "physics_queue": [
                        {"technology": "tech_a", "progress": "5"},
                        {"technology": "tech_b", "progress": "0"},
                    ],
                    "alternatives": {"physics": ["tech_a", "tech_b", "tech_c"]},
                },
                relations_manager={
                    "relation": [
                        {
                            "owner": "0",
                            "country": "1",
                            "communications": "yes",
                            "relation_current": "400",
                        },
                        {"owner": "0", "country": "2", "communications": "yes"},
                    ]
                },
            ),
            "1": _empire(
                "Neighbors",
                {"relation_current": "-350", "is_rival": "yes", "closed_borders": "yes"},
                founder_species_ref="2",
            ),
            "2": _empire("Vassals", {}, founder_species_ref="1"),
            "3": _empire("Strangers"),
        },
        "species_db": {
            "1": {"class": "HUM", "name": {"key": "Humans", "literal": "yes"}},
            "2": {"class": "MAM", "name": {"key": "Mammals", "literal": "yes"}},
        },
        "fleet": {
            "7": {
                "ship_class": "shipclass_military",
                "ships": ["70"],
                "military_power": "500",
                "movement_manager": {"coordinate": {"origin": "10"}},
            },
            "8": {
                "ship_class": "shipclass_military_special",
                "ships": ["80"],
                "military_power": "0",
            },
        },
        "galactic_object": {"10": {"name": {"key": "Sol", "literal": "yes"}}},
        "war": {
            "5": {
                "name": {"key": "Border War", "literal": "yes"},
                "start_date": "2300.01.01",
                "attackers": [{"country": "1"}],
                "defenders": [{"country": "0"}],
                "attacker_war_goal": {"type": "wg_subjugation"},
                "defender_war_goal": {"type": "wg_humiliation"},
            }
        },
        "pop_factions": {
            "1": {"country": "0", "type": "xenophile", "support_percent": "0.34"},
            "2": {"country": "0", "type": "militarist", "support_percent": "0.5"},
        },
        "galactic_community": {
            "members": ["0", "1", "3"],
            "council": ["0", "3"],
            "passed": [str(i) for i in range(30)],
            "voting": NULL_ID,
            "last": NULL_ID,
        },
    }


@pytest.fixture
def briefing(monkeypatch, tmp_path) -> dict:
    payload = ingest_synthetic_save(monkeypatch, tmp_path, _sections())
    return json.loads(payload["briefing_json"])


def test_difficulty_bonuses_for_ai_empires_do_not_raise_the_players_naval_cap(briefing):
    analysis = briefing["military"]["naval_capacity"]["analysis"]
    assert analysis["derived_limit"] == 50
    assert analysis["derived_status"] == "over"


def test_the_other_empires_opinion_and_stances_are_reported(briefing):
    neighbor, vassal = briefing["diplomacy"]["relations"]
    assert (neighbor["opinion"], neighbor["opinion_of_player"]) == (400, -350)
    assert neighbor["rivals_player"] is True
    assert neighbor["closed_borders_to_player"] is True
    assert "opinion_of_player" not in vassal and "rivals_player" not in vassal
    assert briefing["diplomacy"]["summary"] == {
        "positive": 0,
        "negative": 1,
        "neutral": 0,
        "unknown": 1,
        "total_contacts": 2,
    }


def test_the_chronicle_is_told_that_a_neighbor_is_hostile(briefing):
    stored = compact_chronicle_context(briefing)
    text = ChronicleGenerator._format_diplomatic_context(None, stored)
    [line] = [line for line in text.splitlines() if "Neighbors" in line]
    assert "their opinion of us -350 | our opinion of them +400" in line
    assert "declared us a rival, closed their borders to us" in line


def test_hiding_an_unmet_empire_recounts_the_opinions(briefing):
    briefing["diplomacy"]["relations"][1]["has_contact"] = False
    model = build_model_briefing(briefing)
    assert model["diplomacy"]["summary"] == {
        "positive": 0,
        "negative": 1,
        "neutral": 0,
        "total_contacts": 1,
    }
    assert model["situation"]["empire_count"] == 1


def test_a_defender_sees_both_war_goals(briefing):
    for wars in (briefing["military"]["wars"]["wars"], briefing["situation"]["wars"]):
        assert wars[0]["our_side"] == "defender"
        assert wars[0]["our_war_goal"] == "wg_humiliation"
        assert wars[0]["their_war_goal"] == wars[0]["war_goal"] == "wg_subjugation"


def test_fleets_have_a_location_and_a_colossus_is_a_military_fleet(briefing):
    fleets = {fleet["id"]: fleet for fleet in briefing["military"]["fleets"]["fleets"]}
    assert fleets["7"]["system_name"] == "Sol"
    assert "8" in fleets and "system_name" not in fleets["8"]


def test_defense_platforms_are_not_military_fleets():
    platform = {"ship_class": "shipclass_military_station", "military_power": "800"}
    assert classify_owned_fleet(platform) == "starbase"


def test_a_projects_time_limit_is_not_its_completion_date(briefing):
    projects = briefing["projects"]
    assert projects["active_projects"][:2] == [
        {"id": 1, "started": False},
        {"id": 2, "started": False, "days_until_expiry": 509},
    ]
    assert projects["soonest_expiry_days"] == 509
    assert projects["precursor_progress"]["first_league"]["homeworld_found"] is True


def test_a_finished_project_is_not_active(briefing):
    projects = briefing["projects"]
    assert projects["active_count"] == 3
    assert projects["active_projects"][2] == {"id": 3, "key": "CRYSTALS_PROJECT", "started": True}


def test_research_options_leave_out_what_is_already_queued(briefing):
    assert briefing["technology"]["available_techs"]["physics"] == ["tech_c"]


def test_faction_support_is_a_percentage(briefing):
    support = [f["support_percent"] for f in briefing["progression"]["factions"]["factions"]]
    assert support == [50.0, 34.0]


def test_empires_sharing_a_founder_species_are_all_listed(briefing):
    species = briefing["species"]
    assert species["player_species"]["empire"] == "Players"
    assert [(s["empire"], s["name"]) for s in species["known_empire_species"]] == [
        ("Vassals", "Humans"),
        ("Neighbors", "Mammals"),
    ]


def test_galactic_community_council_votes_and_resolutions(briefing):
    community = briefing["progression"]["galactic_community"]
    assert community["player_on_council"] is True
    # Country 3 has not been met, so its name stays hidden.
    assert community["council_member_names"] == ["Players", "Unknown Empire"]
    assert community["voting_resolution_id"] is None
    assert community["last_resolution_id"] is None
    assert len(community["resolutions"]["passed"]) == 30


def test_crisis_values_are_read_or_unknown_but_never_a_made_up_zero(briefing):
    menace = briefing["endgame"]["menace"]
    assert menace["menace_level"] == 1500
    assert menace["crisis_level"] is None
