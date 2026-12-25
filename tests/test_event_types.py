"""Every event type, from the two snapshots that cause it to the line the app shows."""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from backend.core import events as events_module
from backend.core.chronicle import CURRENT_ERA_IMMEDIATE_REFRESH_EVENT_TYPES, NOTABLE_EVENT_TYPES
from backend.core.database import GameDatabase
from backend.core.event_display import event_display
from backend.core.events import compute_events
from backend.core.history import record_snapshot_from_briefing
from backend.mcp import context as mcp_context

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "electron/renderer/i18n/locales"


def _snapshot(date: str = "2230.01.01", history: dict[str, Any] | None = None, **sections):
    return {"meta": {"date": date}, "history": history or {}, **sections}


def _events(before: dict[str, Any], after: dict[str, Any]):
    return compute_events(prev=before, curr=after, from_snapshot_id=1, to_snapshot_id=2)


def _row(event) -> dict[str, Any]:
    """The event as the database returns it."""
    return {
        "event_type": event.event_type,
        "summary": event.summary,
        "data_json": json.dumps(event.data),
    }


def _changed(signal: str, before: dict[str, Any], after: dict[str, Any]):
    return _snapshot(history={signal: before}), _snapshot(history={signal: after})


def _net(resource: str, before: float, after: float):
    return tuple(_snapshot(economy={"net_monthly": {resource: value}}) for value in (before, after))


def _federation(before: str | None, after: str | None):
    ids = {None: None, "Iron Pact": 0, "Star League": 7}
    return tuple(
        _snapshot(diplomacy={"federation": ids[name]}, federation_details={"name": name})
        for name in (before, after)
    )


def _diplomacy(**after):
    names = {"empire_names": {"4": "Vhel Union"}, "known_empire_ids": [4]}
    base = {"allies": [], "rivals": [], "treaties": {}, **names}
    return _changed("diplomacy", base, {**base, **after})


def _leaders(before: list[dict], after: list[dict]):
    return _changed("leaders", {"leaders": before}, {"leaders": after})


def _subjects(**after):
    details = {"subject_details": {"4": {"preset": "preset_vassal"}}}
    before, now = _changed(
        "subjects",
        {"as_overlord": [], "as_subject": [], **details},
        {"as_overlord": [], "as_subject": [], **details, **after},
    )
    for snapshot in (before, now):
        snapshot["history"]["diplomacy"] = {"empire_names": {"4": "Vhel Union"}}
    return before, now


def _structures(before: list[dict], after: list[dict]):
    return _changed("megastructures", {"megastructures": before}, {"megastructures": after})


def _structure(status: str, stage: int = 0) -> dict[str, Any]:
    return {
        "id": 1,
        "type": f"dyson_sphere_{stage}",
        "display_type": "dyson_sphere",
        "status": status,
        "stage": stage,
    }


def _reversed(pair):
    return pair[1], pair[0]


RIA = {
    "id": 3,
    "name": "Ria",
    "class": "scientist",
    "level": 2,
    "recruitment_date": "2210.01.01",
}
FALLEN = {"name": "Old Ones", "archetype": "Holy Guardians", "status": "dormant"}
KHAN_NONE = {"khan_risen": False, "khan_status": None}
KHAN_ACTIVE = {"khan_risen": True, "khan_status": "active"}
KHAN_DEAD = {"khan_risen": True, "khan_status": "defeated"}
NO_CRISIS_LEVEL = {"has_crisis_perk": True, "crisis_level": 1}

# event type -> (snapshots before and after, recorded summary)
CASES: dict[str, tuple[tuple[dict, dict], str]] = {
    "military_power_change": (
        tuple(_snapshot(military={"military_power": power}) for power in (10000, 15000)),
        "Military power: 10,000 → 15,000 (+5,000, +50%)",
    ),
    "military_fleet_change": (
        tuple(_snapshot(military={"military_fleets": count}) for count in (5, 8)),
        "Military fleets: 5 → 8 (+3)",
    ),
    "colony_count_change": (
        tuple(_snapshot(territory={"colonies": {"total_count": count}}) for count in (3, 2)),
        "Colonies: 3 → 2 (-1)",
    ),
    "tech_completed": (
        tuple(_snapshot(technology={"completed_count": count}) for count in (10, 12)),
        "Technology completed: +2 (total 10 → 12)",
    ),
    "operational_reserves_stage_change": (
        tuple(
            _snapshot(nomad={"is_nomadic": True, "operational_reserves": {"stage": stage}})
            for stage in ("low", "high")
        ),
        "Operational Reserves: low → high",
    ),
    "energy_net_change": (_net("energy", 50, -10), "Energy net: +50.0 → -10.0 (-60.0)"),
    "alloys_net_change": (_net("alloys", 20, 40), "Alloys net: +20.0 → +40.0 (+20.0)"),
    "consumer_goods_net_change": (
        _net("consumer_goods", 10, 20),
        "Consumer Goods net: +10.0 → +20.0 (+10.0)",
    ),
    "food_net_change": (_net("food", 10, 20), "Food net: +10.0 → +20.0 (+10.0)"),
    "minerals_net_change": (_net("minerals", 50, 80), "Minerals net: +50.0 → +80.0 (+30.0)"),
    "federation_joined": (_federation(None, "Iron Pact"), "Joined a federation: Iron Pact"),
    "federation_left": (_federation("Iron Pact", None), "Left federation: Iron Pact"),
    "federation_changed": (
        _federation("Iron Pact", "Star League"),
        "Federation changed: Iron Pact → Star League",
    ),
    "war_started": (
        _changed("wars", {"by_id": {}}, {"by_id": {"9": "Border War"}}),
        "War started: Border War",
    ),
    "war_ended": (
        _changed(
            "wars",
            {"by_id": {"9": "Border War"}, "battle_locations": {"Border War": ["Sol", "Deneb"]}},
            {"by_id": {}},
        ),
        "War ended: Border War (fought at Sol, Deneb)",
    ),
    "new_border_contact": (
        _changed(
            "geography",
            {"border_neighbors": [{"empire_id": 1, "empire_name": "Blorg"}]},
            {
                "border_neighbors": [
                    {"empire_id": 1, "empire_name": "Blorg"},
                    {"empire_id": 4, "empire_name": "Vhel Union", "direction": "north"},
                ]
            },
        ),
        "New border neighbor: Vhel Union to the north",
    ),
    "leader_hired": (_leaders([], [RIA]), "Hired scientist: Ria (Lv2)"),
    "leader_removed": (_leaders([RIA], []), "Leader removed: scientist Ria"),
    "leader_died": (
        _leaders([RIA], [{**RIA, "death_date": "2229.05.01"}]),
        "Leader died: scientist Ria (death_date 2229.05.01)",
    ),
    "ruler_changed": (
        _changed(
            "leaders",
            {"leaders": [], "ruler_id": 1, "ruler_name": "Kira"},
            {"leaders": [], "ruler_id": 2, "ruler_name": "Tol"},
        ),
        "New ruler: Tol (replacing Kira)",
    ),
    "alliance_formed": (_diplomacy(allies=[4]), "Alliance formed with Vhel Union"),
    "alliance_ended": (_reversed(_diplomacy(allies=[4])), "Alliance ended with Vhel Union"),
    "rivalry_declared": (_diplomacy(rivals=[4]), "Rivalry declared with Vhel Union"),
    "rivalry_ended": (_reversed(_diplomacy(rivals=[4])), "Rivalry ended with Vhel Union"),
    "treaty_signed": (
        _diplomacy(treaties={"research_agreement": [4]}),
        "Treaty signed (research agreement) with Vhel Union",
    ),
    "treaty_ended": (
        _reversed(_diplomacy(treaties={"research_agreement": [4]})),
        "Treaty ended (research agreement) with Vhel Union",
    ),
    "first_contact": (
        _diplomacy(known_empire_ids=[4, 5], empire_names={"4": "Vhel Union", "5": "Blorg"}),
        "First contact with Blorg",
    ),
    "subject_gained": (_subjects(as_overlord=[4]), "New vassal: Vhel Union"),
    "subject_lost": (_reversed(_subjects(as_overlord=[4])), "Lost vassal: Vhel Union"),
    "became_subject": (_subjects(as_subject=[4]), "Became vassal of Vhel Union"),
    "freed_from_subject": (_reversed(_subjects(as_subject=[4])), "Freed from Vhel Union"),
    "milestone_midgame": (
        tuple(
            _snapshot(date, {"galaxy": {"mid_game_start": 100}})
            for date in ("2299.01.01", "2300.01.01")
        ),
        "Entered Midgame (year 2300)",
    ),
    "milestone_endgame": (
        tuple(
            _snapshot(date, {"galaxy": {"end_game_start": 200}})
            for date in ("2399.01.01", "2400.01.01")
        ),
        "Entered Endgame (year 2400)",
    ),
    "technology_researched": (
        _changed("technology", {"techs": ["tech_a"]}, {"techs": ["tech_a", "tech_test_beam"]}),
        "Researched: Test Beam",
    ),
    "systems_gained": (
        _changed("systems", {"system_count": 10}, {"system_count": 12}),
        "Gained 2 systems (10 → 12)",
    ),
    "systems_lost": (
        _changed("systems", {"system_count": 10}, {"system_count": 9}),
        "Lost 1 system (10 → 9)",
    ),
    "policy_changed": (
        _changed(
            "policies",
            {"policies": {"war_philosophy": "unrestricted_wars"}},
            {"policies": {"war_philosophy": "liberation_wars"}},
        ),
        "Policy changed: War Philosophy (Unrestricted Wars → Liberation Wars)",
    ),
    "edict_activated": (
        _changed("edicts", {"edicts": []}, {"edicts": ["map_the_stars"]}),
        "Edict activated: Map The Stars",
    ),
    "edict_expired": (
        _changed("edicts", {"edicts": ["edict_capacity_subsidies"]}, {"edicts": []}),
        "Edict expired: Capacity Subsidies",
    ),
    "ascension_perk_selected": (
        _changed("ascension_perks", {"perks": []}, {"perks": ["ap_world_shaper"]}),
        "Selected ascension perk: World Shaper",
    ),
    "megastructure_started": (
        _structures([], [_structure("under_construction")]),
        "Megastructure started: Dyson Sphere",
    ),
    "megastructure_gained": (
        _structures([], [_structure("complete", 5)]),
        "Megastructure gained: Dyson Sphere",
    ),
    "routine_structure_gained": (
        _structures([], [{"id": 1, "type": "hyper_relay", "status": "complete"}]),
        "Megastructure gained: Hyper Relay",
    ),
    "megastructure_upgraded": (
        _structures([_structure("under_construction", 4)], [_structure("complete", 5)]),
        "Megastructure upgraded: Dyson Sphere (stage 4 → 5)",
    ),
    "megastructure_construction_completed": (
        _structures([_structure("under_construction")], [_structure("complete")]),
        "Megastructure construction completed: Dyson Sphere",
    ),
    "megastructure_ruined": (
        _structures([_structure("complete")], [_structure("ruined")]),
        "Megastructure ruined: Dyson Sphere",
    ),
    "megastructure_restored": (
        _structures([_structure("ruined")], [_structure("restored")]),
        "Megastructure restored: Dyson Sphere",
    ),
    "crisis_started": (
        _changed("crisis", {"active": False}, {"active": True, "type": "prethoryn"}),
        "Crisis begun: Prethoryn",
    ),
    "crisis_defeated": (
        _changed("crisis", {"active": True, "type": "prethoryn"}, {"active": False}),
        "Crisis defeated: Prethoryn",
    ),
    "lgate_opened": (
        _changed("lgate", {"opened": False}, {"opened": True}),
        "The L-Gate has been opened!",
    ),
    "crisis_level_increased": (
        _changed("menace", NO_CRISIS_LEVEL, {**NO_CRISIS_LEVEL, "crisis_level": 2}),
        "Crisis level increased to 2",
    ),
    "fallen_empire_awakened": (
        _changed(
            "fallen_empires",
            {"fallen_empires": [FALLEN]},
            {"fallen_empires": [{**FALLEN, "status": "awakened", "military_power": 250000}]},
        ),
        "Fallen Empire awakened: Old Ones (Holy Guardians) (250,000 power)",
    ),
    "war_in_heaven_started": (
        _changed(
            "fallen_empires",
            {"fallen_empires": [], "war_in_heaven": False},
            {"fallen_empires": [], "war_in_heaven": True},
        ),
        "War in Heaven has begun! Two Awakened Empires are at war.",
    ),
    "great_khan_spawned": (
        _changed("great_khan", KHAN_NONE, KHAN_ACTIVE),
        "The Great Khan has arisen from the Marauders!",
    ),
    "great_khan_died": (
        _changed("great_khan", KHAN_ACTIVE, KHAN_DEAD),
        "The Great Khan has fallen!",
    ),
    "galactic_community_joined": (
        _changed("galactic_community", {"member": False}, {"member": True}),
        "Joined the Galactic Community",
    ),
    "galactic_community_left": (
        _changed(
            "galactic_community",
            {"member": True, "council_member": True},
            {"member": False, "council_member": False},
        ),
        "Left the Galactic Community",
    ),
    "galactic_community_council_joined": (
        _changed(
            "galactic_community",
            {"member": True, "council_member": False},
            {"member": True, "council_member": True},
        ),
        "Joined the Galactic Council",
    ),
    "galactic_community_council_left": (
        _changed(
            "galactic_community",
            {"member": True, "council_member": True},
            {"member": True, "council_member": False},
        ),
        "Lost the seat on the Galactic Council",
    ),
    "tradition_tree_completed": (
        _changed(
            "traditions", {"finished_trees": []}, {"finished_trees": ["statecraft"], "by_tree": {}}
        ),
        "Completed the Statecraft tradition tree",
    ),
    "precursor_homeworld_discovered": (
        _changed(
            "precursors",
            {"discovered_homeworlds": []},
            {"discovered_homeworlds": ["precursor_first_league"]},
        ),
        "Discovered the First League homeworld",
    ),
}


def test_every_event_type_has_a_case():
    source = Path(events_module.__file__).read_text(encoding="utf-8")
    types = set(re.findall(r'event_type(?: =|=)\s*"(\w+)"', source))
    types |= {
        f"{resource}_net_change"
        for resource in re.findall(r'\("(\w+)", "[\w ]+ net", [\d.]+\)', source)
    }
    assert types == set(CASES)


@pytest.mark.parametrize("event_type", CASES)
def test_event_is_recorded_once_and_only_when_it_happens(event_type):
    (before, after), summary = CASES[event_type]
    assert [(event.event_type, event.summary) for event in _events(before, after)] == [
        (event_type, summary)
    ]
    assert _events(before, before) == []
    assert _events(after, after) == []


def _catalog(locale: str) -> dict[str, Any]:
    path = LOCALES / locale / "common.json"
    return json.loads(path.read_text(encoding="utf-8"))["events"]


def _variants() -> list[tuple[dict, dict]]:
    """Snapshot pairs for the other wordings an event type can have."""
    ruler = {"leaders": [RIA], "ruler_id": 3, "ruler_name": "Ria"}
    other = {**RIA, "id": 2, "name": "Tol"}
    successor = {"leaders": [other], "ruler_id": 2, "ruler_name": "Tol"}
    dead = {**successor, "leaders": [other, {**RIA, "death_date": "2229.05.01"}]}
    structures = [{**_structure("complete"), "id": number} for number in range(3)]
    unnamed = [_snapshot(diplomacy={"federation": number}) for number in (None, 0, 7)]
    levels = [
        {**NO_CRISIS_LEVEL, "crisis_level": 5, "crisis_path": path}
        for path in ("galactic_nemesis", "cosmogenesis", "behemoth_fury")
    ]
    return [
        tuple(_snapshot(military={"military_power": power}) for power in (0, 15000)),
        (unnamed[0], unnamed[1]),
        (unnamed[1], unnamed[0]),
        (unnamed[1], unnamed[2]),
        _reversed(CASES["war_started"][0]),
        _changed(
            "geography",
            {"border_neighbors": []},
            {"border_neighbors": [{"empire_id": 4, "empire_name": "Vhel Union"}]},
        ),
        _leaders([], [{**RIA, "level": None}]),
        _changed("leaders", ruler, successor),
        _changed("leaders", ruler, dead),
        _structures([], structures),
        *(_changed("menace", NO_CRISIS_LEVEL, level) for level in levels),
        _changed(
            "fallen_empires",
            {"fallen_empires": [FALLEN]},
            {"fallen_empires": [{**FALLEN, "status": "awakened"}]},
        ),
    ]


def test_every_event_line_has_a_message_that_uses_exactly_its_values():
    catalog = _catalog("en")
    used = set()
    for before, after in [case[0] for case in CASES.values()] + _variants():
        for event in _events(before, after):
            display = event_display(_row(event))
            assert display is not None, event
            key = display["key"]
            used.add(key)
            message = catalog.get(key) or catalog[f"{key}_other"]
            assert set(re.findall(r"\{\{(\w+)\}\}", message)) == set(display["params"]), key
            for value in display["params"].values():
                if isinstance(value, dict):
                    assert value["id"] in catalog["terms"][value["term"]]
    messages = {re.sub(r"_(one|other)$", "", key) for key in catalog if key != "terms"}
    assert used == messages


@pytest.mark.parametrize(
    ("event_type", "summary", "data", "expected"),
    [
        (
            "subject_gained",
            "New preset_vassal: Vhel Union",
            {"empire_name": "Vhel Union", "preset": "preset_vassal"},
            {
                "subjectType": {"term": "subjectType", "id": "vassal", "name": "vassal"},
                "empire": "Vhel Union",
            },
        ),
        (
            "became_subject",
            "Became overlord of Vhel Union",
            {"empire_name": "Vhel Union", "preset": "overlord"},
            {
                "subjectType": {"term": "subjectType", "id": "subject", "name": "subject"},
                "empire": "Vhel Union",
            },
        ),
        (
            "policy_changed",
            "Policy changed: war_philosophy (unrestricted_wars → liberation_wars)",
            {
                "policy": "war_philosophy",
                "before": "unrestricted_wars",
                "after": "liberation_wars",
            },
            {
                "policy": "War Philosophy",
                "before": "Unrestricted Wars",
                "after": "Liberation Wars",
            },
        ),
        (
            "megastructure_ruined",
            "Megastructure ruined: Ring World",
            {"type": "ring_world_ruined"},
            {"name": "Ring World"},
        ),
    ],
)
def test_events_recorded_by_older_versions_are_readable(event_type, summary, data, expected):
    row = {"event_type": event_type, "summary": summary, "data_json": json.dumps(data)}
    assert event_display(row) == {"key": event_type, "params": expected}


@pytest.mark.parametrize("data_json", [None, "", "{}", "[]", "not json", '{"war_name": null}'])
def test_an_event_without_its_values_keeps_its_summary(data_json):
    assert event_display({"event_type": "war_started", "data_json": data_json}) is None
    assert event_display({"event_type": "from_a_newer_version", "data_json": data_json}) is None


# --- Several changes between two saves ---


def _numbered(count: int, make) -> list[Any]:
    return [make(number) for number in range(count)]


@pytest.mark.parametrize(
    ("event_type", "pair"),
    [
        (
            "technology_researched",
            _changed(
                "technology",
                {"techs": ["tech_start"]},
                {"techs": ["tech_start", *_numbered(14, lambda n: f"tech_new_{n}")]},
            ),
        ),
        ("leader_hired", _leaders([], _numbered(14, lambda n: {**RIA, "id": n}))),
        ("leader_removed", _leaders(_numbered(14, lambda n: {**RIA, "id": n}), [])),
        (
            "war_started",
            _changed("wars", {"by_id": {}}, {"by_id": {str(n): f"War {n}" for n in range(14)}}),
        ),
        (
            "war_ended",
            _changed("wars", {"by_id": {str(n): f"War {n}" for n in range(14)}}, {"by_id": {}}),
        ),
        ("alliance_formed", _diplomacy(allies=list(range(14)))),
        ("treaty_signed", _diplomacy(treaties={"embassy": list(range(14))})),
        ("first_contact", _diplomacy(known_empire_ids=[4, *range(20, 34)])),
        ("subject_gained", _subjects(as_overlord=list(range(14)))),
        (
            "edict_activated",
            _changed("edicts", {"edicts": []}, {"edicts": _numbered(14, lambda n: f"edict_{n}")}),
        ),
        (
            "new_border_contact",
            _changed(
                "geography",
                {"border_neighbors": []},
                {"border_neighbors": _numbered(14, lambda n: {"empire_name": f"E{n}"})},
            ),
        ),
    ],
)
def test_every_change_in_one_gap_is_recorded(event_type, pair):
    assert [event.event_type for event in _events(*pair)] == [event_type] * 14


def test_a_signal_an_older_version_did_not_record_does_not_flood_the_history():
    techs = {"technology": {"techs": _numbered(200, lambda n: f"tech_{n}")}}
    structures = {"megastructures": {"megastructures": [_structure("complete")]}}
    after = _snapshot(history={**techs, **structures, "great_khan": KHAN_DEAD})

    for before in (
        _snapshot(history={"crisis": {"active": False}}),
        _snapshot(history={"technology": {"techs": []}}),
    ):
        types = [event.event_type for event in _events(before, after)]
        assert types.count("technology_researched") == 10
        assert "megastructure_gained" not in types
        assert "great_khan_died" not in types


def test_taking_over_another_empire_does_not_flood_the_history():
    before, after = CASES["megastructure_gained"][0]
    for snapshot, player, count in ((before, 0, 1), (after, 5, 200)):
        snapshot = snapshot["history"]
        snapshot["diplomacy"] = {"player_id": player}
        snapshot["technology"] = {"techs": _numbered(count, lambda n: f"tech_{n}")}
    try:
        types = [event.event_type for event in _events(before, after)]
    finally:
        for snapshot in (before, after):
            del snapshot["history"]["diplomacy"], snapshot["history"]["technology"]
    assert types == ["technology_researched"] * 10


def test_a_khan_who_rose_and_fell_between_two_saves_is_recorded_twice():
    pair = _changed("great_khan", KHAN_NONE, KHAN_DEAD)
    assert [e.event_type for e in _events(*pair)] == ["great_khan_spawned", "great_khan_died"]


def test_structures_gained_together_share_one_event_per_kind():
    relays = [{"id": n, "type": "hyper_relay", "status": "complete", "stage": 0} for n in range(12)]
    events = _events(*_structures([], [*relays, {**_structure("complete"), "id": 50}]))
    assert [event.summary for event in events] == [
        "Megastructure gained: Hyper Relay ×12",
        "Megastructure gained: Dyson Sphere",
    ]


def test_a_structure_that_disappears_or_arrives_ruined_is_not_reported():
    """The game removes the site of some finished structures, so a gap is not a loss."""
    assert _events(*_structures([_structure("complete")], [])) == []
    assert _events(*_structures([], [_structure("ruined")])) == []


# --- What the app receives ---


def _record(db, tmp_path, *snapshots) -> str:
    """Record the snapshots as saves of one campaign, and return its ID."""
    for number, snapshot in enumerate(snapshots):
        briefing = {
            **snapshot,
            "meta": {**snapshot["meta"], "campaign_id": "c", "player_id": 0, "empire_name": "E"},
            "identity": {"empire_name": "E"},
        }
        record_snapshot_from_briefing(
            db=db, save_path=tmp_path / "a.sav", save_hash=str(number), briefing=briefing
        )
    return db.execute("SELECT save_id FROM sessions").fetchone()[0]


@pytest.mark.parametrize("kind", ["hyper_relay", "gateway_final", "orbital_ring_tier_1"])
def test_routine_structures_are_recorded_but_are_not_turning_points(tmp_path, kind):
    def year(number: int):
        relays = [{"id": n, "type": kind, "status": "complete"} for n in range(2 * number + 1)]
        perks = [f"ap_{n}" for n in range(number // 6)]
        return _snapshot(
            f"{2300 + number}.01.01",
            {
                "megastructures": {"megastructures": relays},
                "ascension_perks": {"perks": perks},
                "wars": {"by_id": {"9": "Great War"} if number == 3 else {}},
            },
        )

    with closing(GameDatabase(tmp_path / "history.db")) as db:
        save_id = _record(db, tmp_path, *(year(number) for number in range(61)))
        recorded = [row["event_type"] for row in db.get_all_events_by_save_id(save_id=save_id)]
        milestones = db.get_campaign_timeline(save_id=save_id)["milestones"]
        catchup = db.get_campaign_catchup(save_id=save_id)["recent_events"]

    assert recorded.count("routine_structure_gained") == 60
    important = ["war_started", "war_ended", *["ascension_perk_selected"] * 10]
    assert [event["event_type"] for event in milestones] == important
    assert [event["event_type"] for event in catchup] == important
    for turning_points in (
        NOTABLE_EVENT_TYPES,
        CURRENT_ERA_IMMEDIATE_REFRESH_EVENT_TYPES,
        mcp_context.NOTABLE_EVENT_TYPES,
    ):
        assert "routine_structure_gained" not in turning_points
        assert "megastructure_gained" in turning_points


def test_many_small_events_do_not_push_a_war_out_of_the_catchup(tmp_path):
    def snapshot(date: str, known: int, wars: dict[str, str]):
        names = {str(n): f"Empire {n}" for n in range(1, known + 1)}
        diplomacy = {"known_empire_ids": list(range(1, known + 1)), "empire_names": names}
        return _snapshot(date, {"wars": {"by_id": wars}, "diplomacy": diplomacy})

    with closing(GameDatabase(tmp_path / "history.db")) as db:
        save_id = _record(
            db,
            tmp_path,
            snapshot("2300.01.01", 1, {}),
            snapshot("2310.01.01", 15, {"9": "Great War"}),
        )
        shown = db.get_campaign_catchup(save_id=save_id)["recent_events"]

    # The latest contacts fill the rest, and everything stays in the order it was recorded.
    assert [event["summary"] for event in shown] == [
        "War started: Great War",
        *(f"First contact with Empire {n}" for n in range(5, 16)),
    ]


def test_chapter_events_keep_their_summary_and_add_the_display_form(tmp_path):
    with_data = {"war_id": "9", "war_name": "Border War"}
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        session = db.get_or_create_active_session(
            save_id="save", save_path="/tmp/save.sav", empire_name="Test", last_game_date=None
        )
        db.insert_events(
            session_id=session,
            captured_at=1,
            game_date="2230.01.01",
            events=[
                {"event_type": "war_started", "summary": "War started: Border War", "data": data}
                for data in (with_data, with_data, {})
            ],
        )
        stored = db.get_all_events(session_id=session)
        bundle = [
            {k: row[k] for k in ("id", "game_date", "event_type", "summary")} for row in stored
        ]
        # An event whose copy in the chapter differs from the stored one keeps its own words.
        bundle[1]["summary"] = "Another event"
        chapters = {
            "chapters": [{"number": 1, "title": "One", "source_bundle": {"events": bundle}}]
        }
        db.upsert_cached_chronicle(
            session, "text", 3, 1, chapters_json=json.dumps(chapters), save_id="save"
        )
        events = db.get_chapter_source_events(save_id="save", chapter_number=1)["events"]

    assert [event["summary"] for event in events] == [event["summary"] for event in bundle]
    assert [event["display"] for event in events] == [
        {"key": "war_started", "params": {"war": "Border War"}},
        None,
        None,
    ]
