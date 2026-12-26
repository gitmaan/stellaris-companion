"""Willpower state reaches the briefing, the Advisor and the MCP relay (#175).

Every save here is hand-written. Layouts follow real 4.6.2 saves; no name or value
comes from one.
"""

from __future__ import annotations

import copy
import json

import pytest

from backend.core.database import GameDatabase
from backend.core.model_briefing import build_model_briefing
from backend.mcp.context import StellarisMcpContext
from tests.report_regressions._synthetic import (
    advisor_request,
    country,
    ingest_synthetic_save,
    synthetic_meta,
    system,
)


def literal(name: str) -> dict:
    return {"key": name, "literal": "yes"}


def ideology_module(**fields) -> dict:
    return {"standard_ideology_module": fields}


def willpower_sections() -> dict:
    """The player leads one Ideology, has met one rival and has not met another.

    Empires: 0 the player, 1 a contacted follower of the player's Ideology, 2 a contacted
    rival Authority, 3 an Authority the player has never met.
    """
    return {
        "player": [{"name": "Player", "country": "0"}],
        "country": {
            "0": country(
                "Synthetic Concord",
                government={"type": "gov_democracy", "authority": "auth_democratic", "civics": []},
                ethos={"ethics": ["ethic_fanatic_materialist"]},
                relations_manager={
                    "relation": [
                        {"country": "1", "communications": "yes"},
                        {"country": "2", "communications": "yes"},
                    ]
                },
                fleets_manager={
                    "owned_fleets": [{"fleet": "10"}, {"fleet": "11"}, {"fleet": "12"}]
                },
                crisis_progression={
                    "path": "force_of_will_path",
                    "level": ["crisis_force_of_will_level_1", "crisis_force_of_will_level_2"],
                    "objective": [{"objective": "crisobj_convert_pops", "progress": "40"}],
                },
                modules={
                    "standard_economy_module": {"resources": {"willpower": "340"}},
                    **ideology_module(
                        adopted_ideology="0",
                        active_tenets=["0"],
                        value="620.5",
                        # Strength fell from 1,000 to 750 when it was spent; the monthly
                        # gains did not stop.
                        past_monthly_strength_values=["996", "750", "753"],
                        past_monthly_strength_momenta=["4", "3", "2.5"],
                        intel={
                            "0": {"intel": "100"},
                            "1": {"intel": "42.5"},
                            "2": {"intel": "100"},
                        },
                    ),
                },
            ),
            "1": country("Contacted Follower", modules=ideology_module(value="300")),
            "2": country("Contacted Rival", modules=ideology_module(value="810.25")),
            "3": country("Unmet Empire", modules=ideology_module(value="900")),
        },
        "ideologies": {
            "ideologies": {
                "0": {
                    "type": "materialist",
                    "name": literal("Synthetic Reason"),
                    "custodian": "0",
                    "adopting_countries": ["0", "1", "3"],
                    "tenet_info": [{"tenet": "0"}, {"tenet": "1"}],
                },
                "1": {
                    "type": "spiritualist",
                    "name": literal("Rival Creed"),
                    "custodian": "2",
                    "adopting_countries": ["2"],
                    "tenet_info": [{"tenet": "2"}],
                },
                "2": {
                    "type": "pacifist",
                    "name": literal("Distant Peace"),
                    "custodian": "3",
                    "adopting_countries": ["3"],
                    "tenet_info": [{"tenet": "2"}],
                },
                "3": {
                    "type": "militarist",
                    "name": literal("Unheard Doctrine"),
                    "custodian": "3",
                    "adopting_countries": ["3"],
                },
            }
        },
        "tenets": {
            "0": {"type": "tenet_curiosity", "tier": "1"},
            "1": {"type": "tenet_rationality", "tier": "2"},
            "2": {"type": "tenet_unism", "tier": "1"},
        },
        "pop_factions": {
            "20": {
                "country": "0",
                "type": "technologist",
                "name": literal("Reason Front"),
                "ideology": "0",
                "is_faction_fanatic": "yes",
                "support_percent": "0.7",
                "faction_approval": "0.9",
            },
            # The save leaves out an approval of 0.
            "21": {
                "country": "0",
                "type": "traditionalist",
                "name": literal("Creed Cell"),
                "ideology": "1",
                "is_faction_fanatic": "yes",
                "support_percent": "0.05",
            },
            "22": {
                "country": "0",
                "type": "xenoist",
                "name": literal("Ordinary Faction"),
                "support_percent": "0.25",
                "faction_approval": "0.5",
            },
            "23": {
                "country": "2",
                "type": "technologist",
                "name": literal("Foreign Cell"),
                "ideology": "0",
                "is_faction_fanatic": "yes",
                "support_percent": "0.1",
            },
        },
        "fleet": {
            "10": {
                "ship_class": "shipclass_cultural_envoy",
                "ships": ["100"],
                "current_order": {
                    "cultural_envoy_convert_order": {"colony": "7", "progress": "12.5"}
                },
            },
            "11": {"ship_class": "shipclass_cultural_envoy", "ships": ["101"]},
            "12": {"ship_class": "shipclass_military", "ships": ["102"]},
        },
        "ships": {
            "100": {
                "name": literal("First Lecture"),
                "leader": "50",
                "coordinate": {"origin": "5"},
            },
            "101": {"name": literal("Second Lecture"), "coordinate": {"origin": "6"}},
            "102": {"name": literal("Warship"), "coordinate": {"origin": "6"}},
        },
        "colony": {"7": {"carrier": {"type": "planet", "reference": "70"}}},
        "planets": {"planet": {"70": {"name": literal("Rivalheim"), "owner": "2"}}},
        "megastructures": {
            "30": {
                "type": "galactic_halls_0_materialist",
                "owner": "0",
                "coordinate": {"origin": "5"},
                "modules": [{"type": "galactic_hall_module_peace", "is_active": "yes"}],
            },
            "31": {
                "type": "galactic_halls_0_spiritualist",
                "owner": "2",
                "coordinate": {"origin": "6"},
            },
            "32": {"type": "gateway_final", "owner": "0", "coordinate": {"origin": "5"}},
        },
        "galactic_object": {"5": system("Tau Ceti"), "6": system("Kepler")},
    }


META = synthetic_meta(name="Synthetic Concord", version="Corona Borealis v4.6.2")


@pytest.fixture
def ideology(monkeypatch, tmp_path) -> dict:
    payload = ingest_synthetic_save(monkeypatch, tmp_path, willpower_sections(), meta=META)
    return json.loads(payload["briefing_json"])["ideology"]


def test_the_followed_ideology_carries_strength_tenets_and_its_authority(ideology):
    followed = ideology["followed"]

    assert followed["name"] == "Synthetic Reason"
    assert followed["ethic"] == "materialist"
    assert followed["player_is_authority"] is True
    assert followed["strength"] == {"current": 620.5, "maximum": 1000, "last_month_change": 2.5}
    assert followed["tenets"] == [
        {"type": "tenet_curiosity", "tier": 1, "active": True},
        {"type": "tenet_rationality", "tier": 2, "active": False},
    ]


def test_momentum_leaves_out_strength_spent_on_leverage(ideology):
    """The values fell by 243 over these months, but the game's Momentum is positive."""
    assert ideology["followed"]["momentum"] == 9.5


def test_empires_the_player_has_not_met_are_never_named(ideology):
    assert ideology["followed"]["other_followers"] == ["Contacted Follower"]
    distant = next(i for i in ideology["other_ideologies"] if i["name"] == "Distant Peace")
    assert distant["authority"] is None
    assert distant["known_followers"] == []
    assert "authority_strength" not in distant
    assert "Unmet Empire" not in json.dumps(ideology)


def test_a_foreign_ideology_shows_only_what_the_players_intel_shows(ideology):
    names = [entry["name"] for entry in ideology["other_ideologies"]]
    assert names == ["Rival Creed", "Distant Peace"], "no intel, so Unheard Doctrine is left out"

    rival = ideology["other_ideologies"][0]
    assert rival["intel"] == 42
    assert rival["authority"] == "Contacted Rival"
    assert "tenets" not in rival
    assert "authority_strength" not in rival


def test_a_xenophobe_ideology_carries_both_of_its_ethics(monkeypatch, tmp_path):
    sections = willpower_sections()
    sections["ideologies"]["ideologies"]["1"]["type"] = "xenophobe_militarist"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    ideology = json.loads(payload["briefing_json"])["ideology"]

    rival = ideology["other_ideologies"][0]
    assert (rival["ethic"], rival["secondary_ethic"]) == ("xenophobe", "militarist")
    assert "secondary_ethic" not in ideology["followed"]


def test_a_multi_word_ideology_type_is_not_split_into_ethics(monkeypatch, tmp_path):
    sections = willpower_sections()
    sections["ideologies"]["ideologies"]["1"]["type"] = "hive_mind"
    sections["ideologies"]["ideologies"]["2"]["type"] = "xenophobe_militarist"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    others = {
        entry["name"]: entry
        for entry in json.loads(payload["briefing_json"])["ideology"]["other_ideologies"]
    }

    assert others["Rival Creed"]["ethic"] == "hive_mind"
    assert "secondary_ethic" not in others["Rival Creed"]
    assert (others["Distant Peace"]["ethic"], others["Distant Peace"]["secondary_ethic"]) == (
        "xenophobe",
        "militarist",
    )


def test_full_intel_adds_a_foreign_ideologys_tenets_and_strength(monkeypatch, tmp_path):
    sections = willpower_sections()
    module = sections["country"]["0"]["modules"]["standard_ideology_module"]
    module["intel"]["1"]["intel"] = "100"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    rival = json.loads(payload["briefing_json"])["ideology"]["other_ideologies"][0]

    assert rival["tenets"] == [{"type": "tenet_unism", "tier": 1}]
    assert rival["authority_strength"] == 810.25


@pytest.mark.parametrize(("intel", "shown"), [("99.6", 99), ("10.4", 10)])
def test_partial_intel_is_never_rounded_up_to_full(monkeypatch, tmp_path, intel, shown):
    sections = willpower_sections()
    module = sections["country"]["0"]["modules"]["standard_ideology_module"]
    module["intel"]["1"]["intel"] = intel
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    rival = json.loads(payload["briefing_json"])["ideology"]["other_ideologies"][0]

    assert (rival["name"], rival["intel"]) == ("Rival Creed", shown)
    assert "tenets" not in rival
    assert "authority_strength" not in rival


def test_a_foreign_ideology_below_low_intel_is_left_out(monkeypatch, tmp_path):
    sections = willpower_sections()
    module = sections["country"]["0"]["modules"]["standard_ideology_module"]
    module["intel"]["1"]["intel"] = "9.9"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)

    assert "Rival Creed" not in json.dumps(
        json.loads(payload["briefing_json"])["ideology"].get("other_ideologies", [])
    )


def test_only_the_players_fanatic_factions_are_listed(ideology):
    assert ideology["fanatic_factions"] == [
        {
            "name": "Reason Front",
            "type": "technologist",
            "ideology": "Synthetic Reason",
            "supports_our_ideology": True,
            "support_percent": 70.0,
            "approval_percent": 90.0,
        },
        {
            "name": "Creed Cell",
            "type": "traditionalist",
            "ideology": "Rival Creed",
            "supports_our_ideology": False,
            "support_percent": 5.0,
            "approval_percent": 0.0,
        },
    ]


def test_cultural_envoys_show_who_has_no_official_and_where_they_convert(ideology):
    envoys = ideology["cultural_envoys"]

    assert (envoys["count"], envoys["without_official"], envoys["converting"]) == (2, 1, 1)
    assert envoys["ships"] == [
        {
            "name": "First Lecture",
            "system": "Tau Ceti",
            "has_official": True,
            "converting": True,
            "target": {"colony": "Rivalheim", "empire": "Contacted Rival"},
        },
        {
            "name": "Second Lecture",
            "system": "Kepler",
            "has_official": False,
            "converting": False,
        },
    ]


def test_galactic_halls_and_force_of_will_are_the_players_own(ideology):
    assert ideology["galactic_halls"] == [
        {
            "type": "galactic_halls_0_materialist",
            "system": "Tau Ceti",
            "modules": ["galactic_hall_module_peace"],
        }
    ]
    assert ideology["force_of_will"] == {
        "level": 2,
        "maximum_level": 5,
        "willpower": 340.0,
        "willpower_sources": {"convert_pops": 40.0},
    }


def test_another_ambition_is_not_reported_as_force_of_will(monkeypatch, tmp_path):
    sections = willpower_sections()
    sections["country"]["0"]["crisis_progression"] = {
        "path": "defender_path",
        "level": "crisis_defender_level_1",
    }
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)

    assert "force_of_will" not in json.loads(payload["briefing_json"])["ideology"]


def test_an_empire_without_an_ideology_still_sees_the_others(monkeypatch, tmp_path):
    sections = willpower_sections()
    module = sections["country"]["0"]["modules"]["standard_ideology_module"]
    del module["adopted_ideology"]
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    ideology = json.loads(payload["briefing_json"])["ideology"]

    assert ideology["followed"] is None
    assert "Rival Creed" in [entry["name"] for entry in ideology["other_ideologies"]]


@pytest.mark.parametrize("empty", [None, {}, {"ideologies": {}}, {"ideologies": "none"}])
def test_a_save_without_ideologies_has_no_section(monkeypatch, tmp_path, empty):
    sections = copy.deepcopy(willpower_sections())
    del sections["country"]["0"]["crisis_progression"]
    del sections["ideologies"]
    if empty is not None:
        sections["ideologies"] = empty
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    briefing = json.loads(payload["briefing_json"])

    assert "ideology" not in briefing
    assert "ideology" not in build_model_briefing(briefing)["model_context"]


def test_the_advisor_receives_the_ideology_and_how_to_read_it(monkeypatch, tmp_path):
    payload = ingest_synthetic_save(monkeypatch, tmp_path, willpower_sections(), meta=META)
    _, _, snapshot = advisor_request(monkeypatch, payload, "How strong is our Ideology?")

    assert snapshot["ideology"]["followed"]["strength"]["current"] == 620.5
    assert "strength" in snapshot["model_context"]["ideology"]
    assert "Unmet Empire" not in json.dumps(snapshot["ideology"])


@pytest.fixture
def relay(monkeypatch, tmp_path):
    """The MCP relay for the synthetic campaign, with full intel on the rival's Ideology."""
    sections = willpower_sections()
    module = sections["country"]["0"]["modules"]["standard_ideology_module"]
    module["intel"]["1"]["intel"] = "100"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    db = GameDatabase(tmp_path / "mcp.db")
    try:
        session = db.get_or_create_active_session(
            save_id="synthetic-willpower",
            save_path=str(payload["save_path"]),
            empire_name="Synthetic Concord",
            last_game_date="2300.01.01",
        )
        db.insert_snapshot_if_new(
            session_id=session,
            game_date="2300.01.01",
            save_hash="synthetic",
            military_power=0,
            colony_count=0,
            wars_count=0,
            energy_net=0.0,
            alloys_net=0.0,
            full_briefing_json=payload["briefing_json"],
            event_state_json="{}",
        )
        db.update_session_latest_briefing(
            session_id=session,
            latest_briefing_json=payload["briefing_json"],
            last_game_date="2300.01.01",
        )
        yield StellarisMcpContext(db=db)
    finally:
        db.close()


@pytest.mark.parametrize(
    "question,focus",
    [
        ("How do I use my Academy Ships?", "ideology"),
        ("Which tenet should we take next?", "ideology"),
        ("How close is Force of Will?", "ideology"),
        ("Are our warships strong enough?", "military"),
        ("Have we lost momentum in the war?", "military"),
    ],
)
def test_mcp_questions_about_willpower_get_the_ideology_section(relay, question, focus):
    context = relay.get_strategy_context(question=question)

    assert context["focus"] == focus
    if focus == "ideology":
        assert context["briefing"]["ideology"]["followed"]["name"] == "Synthetic Reason"


def test_no_mcp_answer_cuts_off_tenets_or_an_envoys_target(relay):
    answers = {
        "strategy": relay.get_strategy_context(focus="ideology")["briefing"]["ideology"],
        **{
            detail: relay.get_empire_briefing(sections=["ideology"], max_detail=detail)["sections"][
                "ideology"
            ]
            for detail in ("compact", "full")
        },
    }
    for detail, ideology in answers.items():
        tenets = ideology["followed"]["tenets"]
        assert "Curiosity (tier 1, active)" in tenets, detail
        assert "Rationality (tier 2, not active)" in tenets, detail
        assert "Unism (tier 1)" in ideology["other_ideologies"][0]["tenets"], detail
    for detail in ("strategy", "full"):
        envoy = answers[detail]["cultural_envoys"]["ships"][0]
        assert envoy["target"] == "Rivalheim (Contacted Rival)", detail
    # The compact answer leaves out each ship, but keeps the totals.
    assert answers["compact"]["cultural_envoys"]["without_official"] == 1


def test_a_question_about_an_ideology_war_keeps_the_military_sections(relay, monkeypatch):
    monkeypatch.setattr("backend.mcp.context.MAX_ADVISOR_BRIEFING_CHARS", 1)
    context = relay.get_strategy_context(question="Should I declare an ideology war?")

    assert (context["focus"], context["briefing_mode"]) == ("ideology", "focused_fallback")
    assert {"ideology", "military", "defense"} <= set(context["briefing"])


@pytest.mark.parametrize("willpower", [True, False])
def test_fanatic_factions_show_before_the_first_ideology(monkeypatch, tmp_path, willpower):
    sections = willpower_sections()
    del sections["country"]["0"]["crisis_progression"]
    del sections["ideologies"]
    names = '"Willpower"' if willpower else '"Utopia"'
    meta = f"{META}\nrequired_dlcs={{\n\t{names}\n}}\n"
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=meta)
    ideology = json.loads(payload["briefing_json"]).get("ideology")

    if not willpower:
        assert ideology is None
        return
    assert ideology["followed"] is None
    assert [entry["name"] for entry in ideology["fanatic_factions"]] == [
        "Reason Front",
        "Creed Cell",
    ]
