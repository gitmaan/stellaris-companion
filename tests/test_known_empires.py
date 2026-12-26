"""What the player's intel shows of other empires, and demands nobody accepted.

Every save here is hand-written; no name or value comes from a real one.
"""

from __future__ import annotations

import json

import pytest

from backend.core.database import GameDatabase
from backend.core.events import compute_events
from backend.core.history import build_event_state_from_briefing
from backend.core.model_briefing import build_model_briefing
from backend.mcp.context import StellarisMcpContext
from stellaris_save_extractor import SaveExtractor, base, geography, player
from tests.report_regressions._synthetic import (
    SyntheticSession,
    country,
    ingest_synthetic_save,
    synthetic_meta,
)

META = synthetic_meta(name="Synthetic Concord", version="Corona Borealis v4.6.2")


def view(holder: str, *opinions: tuple[str, int], rival: str | None = None) -> dict:
    """A country's relations: its opinion of each other country."""
    return {
        "relation": [
            {
                "owner": holder,
                "country": target,
                "relation_current": str(opinion),
                "communications": "yes",
                **({"is_rival": "yes"} if target == rival else {}),
            }
            for target, opinion in opinions
        ]
    }


def galaxy(**intel: str) -> dict:
    """The player (0), three met empires (1 to 3), one never met (4) and an enclave (9).

    2 rivals 1 and hates it. 3 likes 1. The unmet 4 hates 1 most of all.
    """
    scores = {"1": "90", "2": "50", "3": "50", "4": "0", **{k[1:]: v for k, v in intel.items()}}
    player = country(
        "Synthetic Concord",
        military_power="1000",
        relations_manager=view("0", ("9", 0), ("1", 10), ("2", -5), ("3", 0)),
        intel_manager={
            "intel": [[key, {"intel": score, "stale_intel": []}] for key, score in scores.items()]
        },
    )
    player["relations_manager"]["relation"].append(
        {"owner": "0", "country": "4", "communications": "no"}
    )
    return {
        "player": [{"name": "Player", "country": "0"}],
        "country": {
            "0": player,
            "1": country(
                "Watched Union",
                military_power="1500",
                used_naval_capacity="220",
                relations_manager=view("1", ("0", 40), ("2", -80), ("3", 30)),
            ),
            "2": country(
                "Bitter Kingdom",
                military_power="300",
                relations_manager=view("2", ("0", -60), ("1", -900), ("3", -10), rival="1"),
            ),
            "3": country(
                "Friendly Order",
                military_power="900",
                relations_manager=view("3", ("0", 5), ("1", 33), ("2", 0)),
            ),
            "4": country(
                "Unmet Horde", military_power="9000", relations_manager=view("4", ("1", -1000))
            ),
            "9": country("Quiet Enclave", type="enclave"),
        },
    }


@pytest.fixture
def briefing_of(monkeypatch, tmp_path):
    def build(sections: dict) -> dict:
        payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
        return json.loads(payload["briefing_json"])

    return build


def test_intel_shows_an_empires_fleet_and_who_hates_it(briefing_of):
    empires = briefing_of(galaxy())["diplomacy"]["known_empires"]

    assert empires["Watched Union"] == {
        "country_id": 1,
        "intel": 90,
        "opinion_of_player": 40,
        "military_power": 1500,
        "times_our_military_power": 1.5,
        "naval_capacity_used": 220,
        "dislikes": {"Bitter Kingdom": -80},
        "disliked_by": {"Bitter Kingdom": -900},
        "liked_by": {"Friendly Order": 33},
    }
    assert empires["Bitter Kingdom"]["rivals"] == ["Watched Union"]
    assert empires["Bitter Kingdom"]["fleet"] == "much weaker than ours"
    # 50 intel compares fleets but does not show the exact figure.
    assert "military_power" not in empires["Bitter Kingdom"]


def test_low_intel_shows_only_what_the_game_shows(briefing_of):
    empires = briefing_of(galaxy(_1="29", _2="19", _3="49"))["diplomacy"]["known_empires"]

    assert empires["Watched Union"] == {"country_id": 1, "intel": 29, "opinion_of_player": 40}
    # Its rivalry is known from the intel on the empire it rivals.
    assert empires["Bitter Kingdom"] == {
        "country_id": 2,
        "intel": 19,
        "opinion_of_player": -60,
        "rivals": ["Watched Union"],
    }
    assert empires["Friendly Order"]["fleet"].startswith("equivalent to ours")


def test_zero_player_military_power_keeps_intel_fleet_info(briefing_of):
    sections = galaxy()
    sections["country"]["0"]["military_power"] = "0"
    sections["country"]["3"]["military_power"] = "0"
    empires = briefing_of(sections)["diplomacy"]["known_empires"]

    watched = empires["Watched Union"]
    assert watched["military_power"] == 1500
    assert watched["naval_capacity_used"] == 220
    assert "times_our_military_power" not in watched

    assert empires["Bitter Kingdom"]["fleet"] == "much stronger than ours"
    assert empires["Friendly Order"]["fleet"].startswith("equivalent to ours")


def test_an_empire_the_player_has_not_met_is_never_named(briefing_of):
    briefing = briefing_of(galaxy(_4="100"))

    assert set(briefing["diplomacy"]["known_empires"]) == {
        "Watched Union",
        "Bitter Kingdom",
        "Friendly Order",
    }
    assert "Unmet Horde" not in json.dumps(build_model_briefing(briefing))


def demand(status: str, owner: str = "1", target: str = "0") -> dict:
    """The save's date is 2300.01.01."""
    return {
        "agreements": {
            "agreements": {
                "0": {
                    "owner": owner,
                    "target": target,
                    "active_status": status,
                    "date_added": "2229.06.01",
                    "date_changed": "2229.06.01",
                    "term_data": {
                        "agreement_preset": "preset_vassal",
                        "can_subject_vote": "no",
                        "discrete_terms": [
                            {"key": "naval_capacity", "value": "naval_cap_minus_25"}
                        ],
                    },
                }
            }
        }
    }


def test_a_demand_nobody_accepted_does_not_make_the_player_a_subject(briefing_of):
    briefing = briefing_of({**galaxy(), **demand("demanded")})

    subjects = briefing["diplomacy"]["subjects"]
    assert (subjects["count"], subjects["as_subject"]["count"]) == (0, 0)
    [old] = subjects["unaccepted"]
    assert (old["owner_empire_name"], old["preset"]) == ("Watched Union", "preset_vassal")
    assert (old["date_changed"], old["years_ago"]) == ("2229.06.01", 70)
    # Terms that never applied would read as limits on the player.
    assert "terms" not in old
    assert briefing["history"]["subjects"]["as_subject"] == []


def test_a_demand_nobody_accepted_changes_nothing_else(monkeypatch):
    def reads(agreements: dict) -> tuple:
        session = SyntheticSession({**galaxy(), **agreements})
        for module in (player, geography, base):
            monkeypatch.setattr(module, "_get_active_session", lambda: session, raising=False)
        extractor = SaveExtractor.__new__(SaveExtractor)
        extractor._extract_sections_if_session = session.extract_sections
        extractor.get_player_empire_id = lambda: 0
        extractor._get_player_country_entry = lambda _id: session.get_entry("country", "0")
        return (
            extractor._get_naval_cap_subject_analysis(0),
            extractor._get_friendly_empire_ids(0),
        )

    assert reads(demand("demanded")) == reads({})
    # Both are different when the agreement is in force.
    assert all(a != b for a, b in zip(reads(demand("active")), reads({}), strict=True))


def test_an_agreement_in_force_is_still_reported(briefing_of):
    subjects = briefing_of({**galaxy(), **demand("active")})["diplomacy"]["subjects"]

    assert subjects["as_subject"]["overlords"][0]["owner_empire_name"] == "Watched Union"
    assert "unaccepted" not in subjects


def subject_changes(before: dict, after: dict) -> list[str]:
    events = compute_events(prev=before, curr=after, from_snapshot_id=1, to_snapshot_id=2)
    return [event.event_type for event in events if "subject" in event.event_type]


def test_correcting_an_old_snapshot_is_not_an_event(briefing_of):
    current = build_event_state_from_briefing(briefing_of({**galaxy(), **demand("demanded")}))
    earlier = json.loads(json.dumps(current))
    # As 1.3.0 recorded it: the demand counted as an overlord.
    earlier["history"]["subjects"] = {
        "as_overlord": [],
        "as_subject": [1],
        "subject_details": {"1": {"preset": "preset_vassal"}},
        "empire_names": {"1": "Watched Union"},
    }

    assert subject_changes(earlier, current) == []
    # A real end of an agreement leaves no demand behind.
    del current["history"]["subjects"]["unaccepted"]
    assert subject_changes(earlier, current) == ["freed_from_subject"]


def vassal_with_an_old_demand() -> dict:
    """1 is the player's vassal, and the save still holds a demand 1 never accepted."""
    sections = demand("demanded", owner="0", target="1")
    in_force = demand("active", owner="0", target="1")["agreements"]["agreements"]["0"]
    sections["agreements"]["agreements"]["1"] = in_force
    return sections


def test_a_vassal_with_an_old_demand_is_new_only_once(briefing_of):
    without = build_event_state_from_briefing(briefing_of(galaxy()))
    current = build_event_state_from_briefing(
        briefing_of({**galaxy(), **vassal_with_an_old_demand()})
    )
    subjects = current["history"]["subjects"]
    assert (subjects["as_overlord"], subjects["unaccepted"]) == ([1], [0, 1])

    assert subject_changes(without, current) == ["subject_gained"]
    assert subject_changes(current, current) == []
    # 1.3.0 did not list the demand, but the vassal was already one.
    earlier = json.loads(json.dumps(current))
    del earlier["history"]["subjects"]["unaccepted"]
    assert subject_changes(earlier, current) == []


def test_losing_a_vassal_with_an_old_demand_is_an_event(briefing_of):
    vassal = build_event_state_from_briefing(
        briefing_of({**galaxy(), **vassal_with_an_old_demand()})
    )
    # The agreement ended; the demand stays in the save.
    lost = build_event_state_from_briefing(
        briefing_of({**galaxy(), **demand("demanded", owner="0", target="1")})
    )
    subjects = lost["history"]["subjects"]
    assert (subjects["as_overlord"], subjects["unaccepted"]) == ([], [0, 1])

    assert subject_changes(vassal, lost) == ["subject_lost"]


def test_losing_a_subject_then_receiving_a_demand_between_new_snapshots(briefing_of):
    before_vassal = build_event_state_from_briefing(
        briefing_of({**galaxy(), **demand("active", owner="0", target="1")})
    )
    after_vassal = build_event_state_from_briefing(
        briefing_of({**galaxy(), **demand("demanded", owner="0", target="1")})
    )
    assert before_vassal["history"]["subjects"]["unaccepted"] == []
    assert subject_changes(before_vassal, after_vassal) == ["subject_lost"]

    before_overlord = build_event_state_from_briefing(
        briefing_of({**galaxy(), **demand("active", owner="1", target="0")})
    )
    after_overlord = build_event_state_from_briefing(
        briefing_of({**galaxy(), **demand("demanded", owner="1", target="0")})
    )
    assert before_overlord["history"]["subjects"]["unaccepted"] == []
    assert subject_changes(before_overlord, after_overlord) == ["freed_from_subject"]


def test_undated_unaccepted_demands_sort_last(briefing_of):
    undated = demand("demanded", owner="1", target="0")["agreements"]["agreements"]["0"]
    del undated["date_changed"]
    older = demand("demanded", owner="2", target="0")["agreements"]["agreements"]["0"]
    older["date_changed"] = "2229.06.01"
    recent = demand("demanded", owner="3", target="0")["agreements"]["agreements"]["0"]
    recent["date_changed"] = "2295.01.01"

    sections = {
        **galaxy(),
        "agreements": {"agreements": {"0": undated, "1": older, "2": recent}},
    }
    unaccepted = briefing_of(sections)["diplomacy"]["subjects"]["unaccepted"]
    assert [entry["years_ago"] for entry in unaccepted] == [5, 70, None]


@pytest.mark.parametrize(
    ("intel", "exact", "fleet"),
    [("10", False, None), ("30", False, "much stronger than ours"), ("90", True, None)],
)
def test_a_fallen_empires_strength_needs_intel(briefing_of, intel, exact, fleet):
    sections = galaxy(_1=intel)
    sections["country"]["1"].update(type="fallen_empire", military_power="482315")
    briefing = briefing_of(sections)
    model = build_model_briefing(briefing)
    entry = model["fallen_empires"]["fallen_empires"][0]

    assert ("military_power" in entry) is exact
    assert ("power_ratio" in entry) is exact
    if fleet:
        assert entry["fleet"] == fleet
    if not exact:
        assert "482315" not in json.dumps(model)


def test_mcp_answers_name_every_empire_before_creatures(monkeypatch, tmp_path):
    sections = galaxy()
    # The save lists many contacts that are not empires ahead of the real ones.
    creatures = {str(n): country(f"Creature {n}", type="amoeba") for n in range(20, 40)}
    sections["country"].update(creatures)
    relations = sections["country"]["0"]["relations_manager"]["relation"]
    relations[:0] = [{"owner": "0", "country": key, "communications": "yes"} for key in creatures]
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=META)
    db = GameDatabase(tmp_path / "mcp.db")
    try:
        session = db.get_or_create_active_session(
            save_id="synthetic-known-empires",
            save_path=str(payload["save_path"]),
            empire_name="Synthetic Concord",
            last_game_date="2300.01.01",
        )
        db.update_session_latest_briefing(
            session_id=session,
            latest_briefing_json=payload["briefing_json"],
            last_game_date="2300.01.01",
        )
        relay = StellarisMcpContext(db=db)
        answers = [
            relay.get_strategy_context(question="Who hates the Watched Union?")["briefing"],
            relay.get_empire_briefing(sections=["diplomacy"])["sections"],
        ]
    finally:
        db.close()

    for answer in answers:
        diplomacy = answer["diplomacy"]
        watched = diplomacy["known_empires"]["Watched Union"]
        assert watched["disliked_by"] == "Bitter Kingdom (-900)"
        assert watched["military_power"] == 1500
        assert diplomacy["known_empires"]["Bitter Kingdom"]["rivals"] == "Watched Union"
    first = [relation["empire_name"] for relation in answers[0]["diplomacy"]["relations"][:3]]
    assert set(first) == {"Watched Union", "Bitter Kingdom", "Friendly Order"}


def test_empires_that_share_a_name_keep_their_own_opinions(briefing_of):
    sections = galaxy()
    sections["country"]["3"]["name"] = sections["country"]["1"]["name"]
    empires = briefing_of(sections)["diplomacy"]["known_empires"]

    assert set(empires) == {"Watched Union (1)", "Bitter Kingdom", "Watched Union (3)"}
    assert empires["Bitter Kingdom"]["rivals"] == ["Watched Union (1)"]
    assert empires["Watched Union (1)"]["liked_by"] == {"Watched Union (3)": 33}
