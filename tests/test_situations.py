"""The player's Situation Log is in the briefing, and nobody else's situations are."""

from __future__ import annotations

import pytest

import stellaris_companion.rust_bridge as rust_bridge
from backend.core.model_briefing import build_model_briefing
from stellaris_companion.game_names import GameNames, use_installed_game, use_names
from stellaris_save_extractor import SaveExtractor
from tests.report_regressions._synthetic import (
    SyntheticSession,
    synthetic_meta,
    write_meta_only_save,
)

QUARTERS = ("25", "50", "75", "100")


def situation(kind, *, country="0", progress="40", change="0", stage=None, ends=(), **more):
    entry = {
        "type": kind,
        "country": country,
        "progress": progress,
        "last_month_progress": change,
        "target": {"type": "none", "opener_id": "4294967295", "id": "0"},
        **more,
    }
    if stage is not None:
        starts = ("0", *ends[:-1])
        entry["stage"] = stage
        entry["stage_durations"] = [
            {"start": start, "end": end} for start, end in zip(starts, ends, strict=True)
        ]
    return entry


@pytest.fixture
def extractor(tmp_path, monkeypatch):
    def build(entries, **sections):
        path = write_meta_only_save(tmp_path / "s.sav", synthetic_meta(version="Cygnus v4.5.3"))
        save = {
            "player": [{"name": "tester", "country": "0"}],
            "country": {"0": {"type": "default", "owned_planets": ["7"]}},
            "situations": {"situations": entries},
            **sections,
        }
        monkeypatch.setattr(rust_bridge._tls, "session", SyntheticSession(save), raising=False)
        return SaveExtractor(str(path))

    return build


def test_a_worsening_shortage_says_how_far_it_is_from_a_default(extractor):
    shortage = situation(
        "situation_energy_deficit",
        progress="67",
        change="5",
        stage="2",
        ends=QUARTERS,
        approach="deficit_approach_do_nothing",
    )
    assert extractor({"402653195": shortage}).get_active_situations() == [
        {
            "type": "situation_energy_deficit",
            "progress": 67,
            "progress_when_full": 100,
            "change_last_month": 5,
            "stage": 3,
            "stage_count": 4,
            "approach": "deficit_approach_do_nothing",
            "shortage_of": "energy",
            "months_until_default": 7,
        }
    ]


@pytest.mark.parametrize("change", ["-5", "0"])
def test_a_shortage_that_is_not_getting_worse_has_no_default_ahead(extractor, change):
    shortage = situation(
        "situation_consumer_goods_deficit", progress="19", change=change, stage="0", ends=QUARTERS
    )
    (found,) = extractor({"1": shortage}).get_active_situations()
    assert (found["shortage_of"], found["change_last_month"]) == ("consumer_goods", int(change))
    assert "months_until_default" not in found


def test_only_the_players_own_situations_are_read(extractor):
    entries = {
        "1": "none",
        "2": situation("mercenary_dividends", country="12"),
        "3": situation("situation_synth_queen_doomclock", country="30"),
        "4": situation("situation_food_deficit", country="5", change="5"),
        "5": situation("situation_nomad_economy", progress="59872.83"),
        "6": situation("situation_voidworm_plague", progress="436", change="1.5"),
    }
    found = extractor(entries).get_active_situations()
    # The reserves of a Nomad empire have their own section.
    assert found == [
        {"type": "situation_voidworm_plague", "progress": 436, "change_last_month": 1.5}
    ]


@pytest.mark.parametrize(
    "target",
    [{"type": "colony", "id": "7"}, {"type": "planet", "id": "24"}],
)
def test_a_situation_on_a_colony_names_it(extractor, target):
    carried = {
        "colonies": {"7": {"carrier": {"type": "planet", "reference": "24"}, "owner": "0"}},
        "planets": {
            "planet": {
                "24": {"name": {"key": "Low Tide", "literal": "yes"}, "owner": "0"},
                "25": {"name": {"key": "Elsewhere", "literal": "yes"}, "owner": "9"},
            }
        },
    }
    revolt = situation("situation_planetary_revolt", target=target)
    assert extractor({"1": revolt}, **carried).get_active_situations()[0]["target"] == "Low Tide"

    for hidden in ({"type": "planet", "id": "25"}, {"type": "country", "id": "9"}):
        entry = situation("situation_planetary_revolt", target=hidden)
        assert "target" not in extractor({"1": entry}, **carried).get_active_situations()[0]


def test_an_arkship_is_not_mistaken_for_a_planet_with_the_same_id(extractor):
    carried = {
        "colonies": {"7": {"carrier": {"type": "ship", "reference": "42"}, "owner": "0"}},
        "ships": {"42": {"name": {"key": "Arkship Alpha", "literal": "yes"}}},
    }
    for target, name in (
        ({"type": "colony", "id": "7"}, "Arkship Alpha"),
        ({"type": "planet", "id": "42"}, None),
    ):
        entry = situation("situation_planetary_revolt", target=target)
        found = extractor({"1": entry}, **carried).get_active_situations()[0]
        assert found.get("target") == name


@pytest.mark.parametrize("section", [None, {}, {"situations": "none"}, {"situations": {}}])
def test_a_save_without_situations_has_none(extractor, section):
    assert extractor({}, situations=section).get_active_situations() == []


def test_the_model_reads_them_with_the_games_names_and_how_to_judge_them():
    entry = {"type": "situation_energy_deficit", "approach": "deficit_approach_do_nothing"}
    briefing = {"situation": {"active_situations": [entry]}}
    names = {
        "situation_energy_deficit": "Energy Shortages",
        "deficit_approach_do_nothing": "Maintain Current Expenditures",
    }
    use_names(GameNames(names, language="english", version=None))
    try:
        model = build_model_briefing(briefing)
    finally:
        use_installed_game()
    assert model["situation"]["active_situations"] == [
        {"type": "Energy Shortages", "approach": "Maintain Current Expenditures"}
    ]
    assert "defaults when it is full" in model["model_context"]["active_situations"]["instruction"]
    assert "active_situations" not in build_model_briefing({"situation": {}})["model_context"]
