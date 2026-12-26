"""The briefing gives the number of districts built, on hand-written saves."""

from __future__ import annotations

import json

import pytest

from backend.core.model_briefing import build_model_briefing
from tests.report_regressions._synthetic import country, ingest_synthetic_save, synthetic_meta


def _planet(monkeypatch, tmp_path, sections: dict, meta: str | None = None) -> dict:
    payload = ingest_synthetic_save(monkeypatch, tmp_path, sections, meta=meta)
    briefing = build_model_briefing(json.loads(payload["briefing_json"]))
    (planet,) = briefing["territory"]["planets"]["planets"]
    return planet


def _leveled_sections(districts: dict) -> dict:
    return {
        "player": [{"name": "tester", "country": "0"}],
        "country": {"0": country("Players", controlled_colonies=["7"])},
        "colony": {
            "7": {"carrier": {"type": "planet", "reference": "24"}, "districts": ["1", "2", "3"]}
        },
        "planets": {
            "planet": {
                "24": {
                    "name": {
                        "key": "NEW_COLONY_NAME_1",
                        "variables": [{"key": "NAME", "value": {"key": "NAME_Barcal"}}],
                    },
                    "planet_class": "pc_ocean",
                    "owner": "0",
                }
            }
        },
        "districts": districts,
    }


def test_leveled_districts_are_totalled(monkeypatch, tmp_path):
    planet = _planet(
        monkeypatch,
        tmp_path,
        _leveled_sections(
            {
                "1": {"type": "district_city", "level": "4"},
                "2": {"type": "district_mining", "level": "7"},
                "3": {"type": "district_farming", "level": "0"},
                "9": {"type": "district_city", "level": "30"},  # on another planet
            }
        ),
    )

    assert planet["name"] == "Barcal Prime"
    assert planet["district_kinds"] == 3
    assert planet["district_count"] == 11


@pytest.mark.parametrize("unreadable", [None, {"type": "district_farming"}, {"level": "none"}])
def test_no_total_when_a_level_is_unknown(monkeypatch, tmp_path, unreadable):
    districts = {"1": {"level": "4"}, "2": {"level": "7"}}
    if unreadable is not None:
        districts["3"] = unreadable
    planet = _planet(monkeypatch, tmp_path, _leveled_sections(districts))

    assert planet["district_kinds"] == 3
    assert "district_count" not in planet


@pytest.mark.parametrize(
    ("written", "built"),
    [
        ({"district": ["district_city", "district_city", "district_mining"]}, 3),
        ({"district": "district_city"}, 1),
        ({}, 0),
    ],
)
def test_older_saves_repeat_a_key_for_every_district(monkeypatch, tmp_path, written, built):
    planet = _planet(
        monkeypatch,
        tmp_path,
        {
            "player": [{"name": "tester", "country": "0"}],
            "country": {"0": country("Players", owned_planets=["24"])},
            "planets": {
                "planet": {
                    "24": {
                        "name": {"key": "Barcal", "literal": "yes"},
                        "planet_class": "pc_ocean",
                        "owner": "0",
                        **written,
                    }
                }
            },
        },
        meta=synthetic_meta(version="Pyxis v3.10.4"),
    )

    assert planet["district_count"] == built
    assert "district_kinds" not in planet
