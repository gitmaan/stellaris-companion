"""Battle logs grow with every war, so an extraction reads and decodes them once."""

from __future__ import annotations

import contextlib

import pytest

from stellaris_companion import rust_bridge
from stellaris_save_extractor import SaveExtractor
from tests.report_regressions._synthetic import (
    SyntheticSession,
    country,
    synthetic_meta,
    system,
    write_meta_only_save,
)


class RecordingSession(SyntheticSession):
    """Records which sections were streamed, with which fields, or read whole."""

    def __init__(self, sections: dict) -> None:
        super().__init__(sections)
        self.streams: list[tuple[str, list[str] | None]] = []
        self.whole_sections: list[str] = []

    def iter_section(self, section, batch_size=100, *, fields=None, timeout=None):
        self.streams.append((section, fields))
        yield from super().iter_section(section, batch_size, fields=fields)

    def extract_sections(self, sections):
        self.whole_sections += sections
        return super().extract_sections(sections)


@contextlib.contextmanager
def _extractor(tmp_path, sections: dict):
    save_path = write_meta_only_save(tmp_path / "wars.sav", synthetic_meta())
    session = RecordingSession(sections)
    session._save_path = save_path
    previous = getattr(rust_bridge._tls, "session", None)
    rust_bridge._tls.session = session
    try:
        yield SaveExtractor(str(save_path)), session
    finally:
        rust_bridge._tls.session = previous


def _battle(**fields) -> dict:
    return {
        "attackers": ["0"],
        "defenders": ["1"],
        "system": "8",
        "attacker_victory": "yes",
        "attacker_losses": "1",
        "defender_losses": "2",
        "type": "ships",
        **fields,
    }


def _war(battles, *, attackers=("0",), defenders=("1",)) -> dict:
    return {
        "name": {"key": "Synthetic War", "literal": "yes"},
        "start_date": "2290.01.01",
        "attackers": [{"country": cid} for cid in attackers],
        "defenders": [{"country": cid} for cid in defenders],
        "battles": battles,
    }


def _sections(wars: dict, **extra) -> dict:
    relations = [{"owner": "0", "country": cid, "communications": "no"} for cid in ("1", "2")]
    return {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country("United Earth", relations_manager={"relation": relations}),
            "1": country("Enemy"),
            "2": country("Bystander"),
        },
        "galactic_object": {"7": {"star_class": "sc_g"}, "8": system("Sol"), "9": system("Vega")},
        "war": wars,
        **extra,
    }


def test_a_briefing_reads_the_battle_logs_once(tmp_path):
    wars = {"0": _war([_battle()]), "1": "none", "2": _war([], attackers=["2"])}
    with _extractor(tmp_path, _sections(wars)) as (extractor, session):
        briefing = extractor.get_complete_briefing()

    reads = [fields for section, fields in session.streams if section == "war"]
    assert len(reads) > 1
    assert [fields for fields in reads if fields is None or "battles" in fields] == [None]
    assert briefing["military"]["wars"]["count"] == 1


@pytest.mark.parametrize("player_side", ["attackers", "defenders"])
def test_hostile_neighbours_and_met_empires_come_from_the_two_sides(tmp_path, player_side):
    other_side = "defenders" if player_side == "attackers" else "attackers"
    wars = {
        "0": _war([_battle()], **{player_side: ["0"], other_side: ["1"]}),
        "1": "none",
        "2": {"attackers": [{"country": "0"}]},
    }
    with _extractor(tmp_path, _sections(wars)) as (extractor, _):
        assert extractor._get_war_opponent_ids("0") == {1}
        assert extractor._get_contacted_country_ids() == {1}


def test_each_battle_is_decoded_once_and_each_system_named_once(tmp_path, monkeypatch):
    battles = [_battle(), _battle(system="9"), _battle()]
    with _extractor(tmp_path, _sections({"0": _war(battles), "1": _war(battles)})) as (ext, _):
        decoded, named = [], []
        decode, resolve = ext._battle_participant_ids, ext.resolve_name
        monkeypatch.setattr(
            ext, "_battle_participant_ids", lambda ids: decoded.append(ids) or decode(ids)
        )
        monkeypatch.setattr(
            ext,
            "resolve_name",
            lambda value, **options: named.append(value) or resolve(value, **options),
        )
        wars = ext.get_wars()["wars"]

        assert len(decoded) == 2 * 2 * len(battles)
        assert [named.count(system(name)["name"]) for name in ("Sol", "Vega")] == [1, 1]
        assert [war["battle_stats"]["battle_locations"] for war in wars] == [
            [
                {"system": "Sol", "battles": 2, "total_losses": 6},
                {"system": "Vega", "battles": 1, "total_losses": 3},
            ]
        ] * 2

        ext.release_gamestate()
        assert ext._system_names_cache == {}


def test_malformed_battles_count_what_they_hold(tmp_path):
    battles = [
        _battle(),
        "none",
        _battle(attackers=["2"], defenders=["1"]),  # not the player's battle
        _battle(system="4294967295"),
        _battle(system="none"),
        _battle(system="7"),  # a system without a name
        _battle(system="404"),
        _battle(attacker_losses="unknown", attacker_victory="unknown"),
        {"attackers": ["0"]},
    ]
    with _extractor(tmp_path, _sections({"0": _war(battles)})) as (extractor, _):
        [war] = extractor.get_wars()["wars"]

    assert war["battle_stats"] == {
        "total_battles": 7,
        "our_victories": 5,
        "their_victories": 0,
        "unknown_outcomes": 2,
        "our_ship_losses": 5,
        "their_ship_losses": 12,
        "our_army_losses": 0,
        "their_army_losses": 0,
        "battle_locations": [{"system": "Sol", "battles": 2, "total_losses": 5}],
    }


def test_building_types_are_read_without_the_rest_of_each_building(tmp_path):
    buildings = {
        "1": {"type": "building_research_lab_1", "position": "0"},
        "2": {"position": "1"},
        "3": "none",
    }
    with _extractor(tmp_path, _sections({}, buildings=buildings)) as (extractor, session):
        assert extractor._get_building_types() == {"1": "building_research_lab_1"}

    assert ("buildings", ["type"]) in session.streams
    assert "buildings" not in session.whole_sections


@pytest.mark.parametrize("buildings", [[], "none"])
def test_a_save_without_buildings_loads(tmp_path, buildings):
    """The parser gives an empty block as a list."""
    with _extractor(tmp_path, _sections({}, buildings=buildings)) as (extractor, _):
        assert extractor._get_building_types() == {}
