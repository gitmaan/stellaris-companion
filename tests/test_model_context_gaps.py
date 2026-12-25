"""Figures the save records and the advisor asks for must reach it: empire size, and
what uses up a resource."""

from __future__ import annotations

import pytest

from backend.mcp.context import _compact_briefing_section
from backend.mcp.server import _economy_summary
from tests.test_extractor_hardening import _with_session, country

_ECONOMY = {
    "empire_size": 143,
    "net_monthly": {"energy": -12.5, "minerals": 40},
    "budget_breakdown": {
        "by_resource": {
            "energy": {
                "income_total": 100,
                "expenses_total": 112.5,
                "net": -12.5,
                "top_income": [{"source": "planet_technician", "amount": 100}],
                "top_expenses": [
                    {"source": "ships", "amount": 80},
                    {"source": "planet_buildings", "amount": 32.5},
                ],
            },
            "minerals": {
                "net": 40,
                "top_expenses": [{"source": "planet_metallurgists", "amount": 5}],
            },
        }
    },
}


def test_empire_size_is_read(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {"0": country("United Earth", empire_size="143")},
    }
    with _with_session(tmp_path, sections) as (extractor, _, _):
        assert extractor.get_player_status()["empire_size"] == 143


def test_used_starbase_capacity_is_read_from_older_saves(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {"0": country("United Earth", starbase_capacity="6", num_upgraded_starbase="4")},
    }
    with _with_session(tmp_path, sections) as (extractor, _, _):
        capacity = extractor.get_naval_capacity()
    assert (capacity["used_starbase_capacity"], capacity["starbase_capacity"]) == (4, 6)


@pytest.mark.parametrize("max_depth", [3, 4, 5])
def test_mcp_keeps_what_each_resource_is_spent_on(max_depth):
    economy = _compact_briefing_section("economy", _ECONOMY, max_depth=max_depth)

    energy = economy["budget_breakdown"]["by_resource"]["energy"]
    assert list(energy["top_expenses"].values()) == [80, 32.5]
    assert "_truncated" not in str(economy["budget_breakdown"])


@pytest.mark.parametrize("game_installed", [False, True])
def test_mcp_text_names_the_largest_expense_of_a_falling_resource_only(monkeypatch, game_installed):
    # With the game installed, compaction shows resources by their in-game names.
    names = {"energy": "Energy Credits", "minerals": "Minerals"} if game_installed else {}
    monkeypatch.setattr(
        "backend.core.briefing_names.game_name",
        lambda *ids: next((names[i] for i in ids if i in names), None),
    )

    text = _economy_summary(_compact_briefing_section("economy", _ECONOMY))

    assert "Energy -12.5/mo, Minerals +40/mo" in text
    assert "Largest expense of each falling resource: Energy: ships 80/mo" in text
    assert "Empire size 143" in text
    assert "Minerals: " not in text
