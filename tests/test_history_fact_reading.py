"""Small misreadings that reached the campaign history as events that never happened."""

from __future__ import annotations

import pytest

from backend.core.signals import _extract_systems_signals
from backend.core.snapshot_reader import get_system_count
from stellaris_save_extractor.geography import UNKNOWN_EMPIRE_NAME
from stellaris_save_extractor.name_resolution import resolve_name
from stellaris_save_extractor.save_values import has_truce
from tests.report_regressions._synthetic import country
from tests.test_extractor_hardening import _with_session


@pytest.mark.parametrize(
    ("relation", "expected"),
    [
        ({"truce": "12"}, True),
        ({"truce": "0"}, True),
        ({"truce": "4294967295"}, False),
        ({}, False),
    ],
)
def test_the_no_truce_value_is_not_a_truce(relation, expected):
    assert has_truce(relation) is expected


def test_a_name_the_player_typed_is_never_looked_up():
    typed = resolve_name({"key": "SPEC_Humanoid_01", "literal": "yes"}, default="?")
    assert (typed.display, typed.source) == ("SPEC_Humanoid_01", "literal")


def test_orbital_rings_and_deep_space_citadels_are_not_extra_systems():
    class Extractor:
        def get_player_empire_id(self):
            return 0

        def get_starbases(self):
            levels = {"outpost": 3, "orbital_ring_tier_1": 2, "deep_space_citadel_1": 1}
            return {"count": 6, "by_level": levels}

    assert _extract_systems_signals(Extractor())["count"] == 3


def test_an_empire_that_lost_every_system_has_none_not_an_unknown_number():
    assert get_system_count({"history": {"systems": {"count": 0}}}) == 0
    assert get_system_count({"history": {"systems": {}}}) is None


def test_a_claim_by_an_empire_the_player_has_not_met_does_not_name_it(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                fleets_manager={"owned_fleets": [{"fleet": "100"}]},
                relations_manager={
                    "relation": [
                        {"owner": "0", "country": "1"},
                        {"owner": "0", "country": "2", "communications": "yes"},
                    ]
                },
            ),
            "1": country("Secret Purifiers"),
            "2": country("Neighbors"),
        },
        "ships": {"1000": {"fleet": "100"}},
        "starbase_mgr": {"starbases": {"10": {"owner": "0", "system": "55", "station": "1000"}}},
        "galactic_object": {
            "55": {
                "name": {"key": "Vega", "literal": "yes"},
                "starbases": ["10"],
                "claims": [{"owner": "1", "claims": "2"}],
            }
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        claims = ext.get_claims()
    assert [c["claimant_name"] for c in claims["claims_against_player"]] == [UNKNOWN_EMPIRE_NAME]
