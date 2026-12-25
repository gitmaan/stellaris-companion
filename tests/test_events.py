"""Tests for backend.core.events module.

Tests the event detection system which computes derived events by comparing
two game snapshots (previous vs current).
"""

import os
import sys

import pytest

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.events import (
    _federation,
    _get_leader_name,
    _is_placeholder_recruitment_date,
    _pct_change,
    _sign_changed,
    compute_events,
)

# --- Fixtures ---


@pytest.fixture
def base_prev_snapshot():
    """Create a base previous snapshot for testing."""
    return {
        "meta": {"date": "2250.01.01", "player_id": 0},
        "military": {"military_power": 10000, "military_fleets": 5},
        "territory": {"colonies": {"total_count": 3}},
        "technology": {"tech_count": 10},
        "economy": {
            "net_monthly": {
                "energy": 50.0,
                "alloys": 20.0,
                "consumer_goods": 10.0,
                "food": 15.0,
                "minerals": 100.0,
            }
        },
        "diplomacy": {"federation": None},
        "history": {
            "wars": {"wars": []},
            "leaders": {"leaders": []},
            "diplomacy": {"allies": [], "rivals": [], "treaties": {}, "empire_names": {}},
            "galaxy": {"mid_game_start": 50, "end_game_start": 150},
            "technology": {"techs": []},
            "policies": {"policies": {}},
            "edicts": {"edicts": []},
            "megastructures": {"megastructures": []},
            "crisis": {"active": False, "type": None},
            "fallen_empires": {"fallen_empires": [], "war_in_heaven": False},
            "systems": {"system_count": 10},
        },
    }


@pytest.fixture
def base_curr_snapshot():
    """Create a base current snapshot for testing."""
    return {
        "meta": {"date": "2260.01.01", "player_id": 0},
        "military": {"military_power": 15000, "military_fleets": 7},
        "territory": {"colonies": {"total_count": 5}},
        "technology": {"tech_count": 15},
        "economy": {
            "net_monthly": {
                "energy": 75.0,
                "alloys": 30.0,
                "consumer_goods": 15.0,
                "food": 20.0,
                "minerals": 150.0,
            }
        },
        "diplomacy": {"federation": None},
        "history": {
            "wars": {"wars": []},
            "leaders": {"leaders": []},
            "diplomacy": {"allies": [], "rivals": [], "treaties": {}, "empire_names": {}},
            "galaxy": {"mid_game_start": 50, "end_game_start": 150},
            "technology": {"techs": []},
            "policies": {"policies": {}},
            "edicts": {"edicts": []},
            "megastructures": {"megastructures": []},
            "crisis": {"active": False, "type": None},
            "fallen_empires": {"fallen_empires": [], "war_in_heaven": False},
            "systems": {"system_count": 12},
        },
    }


# --- Tests for helper functions ---


class TestPctChange:
    """Tests for _pct_change helper function."""

    def test_calculates_increase(self):
        """Calculates percentage increase."""
        result = _pct_change(100, 150)
        assert result == 0.5  # 50% increase

    def test_calculates_decrease(self):
        """Calculates percentage decrease."""
        result = _pct_change(100, 75)
        assert result == -0.25  # 25% decrease

    def test_returns_none_for_zero_before(self):
        """Returns None when before value is zero."""
        assert _pct_change(0, 100) is None

    def test_returns_none_for_none_values(self):
        """Returns None when either value is None."""
        assert _pct_change(None, 100) is None
        assert _pct_change(100, None) is None


class TestSignChanged:
    """Tests for _sign_changed helper function."""

    def test_positive_to_negative(self):
        """Detects change from positive to negative."""
        assert _sign_changed(10, -5) is True

    def test_negative_to_positive(self):
        """Detects change from negative to positive."""
        assert _sign_changed(-10, 5) is True

    def test_same_sign(self):
        """Returns False when sign is unchanged."""
        assert _sign_changed(10, 20) is False
        assert _sign_changed(-10, -20) is False

    def test_returns_false_for_none(self):
        """Returns False when either value is None."""
        assert _sign_changed(None, 10) is False
        assert _sign_changed(10, None) is False


def _in_federation(snapshot: dict, federation_id: int | None, name: str | None = None) -> None:
    """Put the player in a federation the way a briefing records it."""
    snapshot["diplomacy"]["federation"] = federation_id
    snapshot["federation_details"] = {"federation_id": federation_id, "name": name}


class TestFederation:
    """The player's federation is read as its ID and its name."""

    def test_no_federation(self):
        assert _federation({"diplomacy": {"federation": None}}) == (None, None)
        assert _federation({}) == (None, None)

    def test_the_first_federation_in_a_galaxy_has_id_zero(self):
        briefing = {
            "diplomacy": {"federation": 0},
            "federation_details": {"federation_id": 0, "name": "Free Academy Coalition"},
        }
        assert _federation(briefing) == (0, "Free Academy Coalition")

    def test_a_snapshot_from_before_names_were_recorded_has_no_name(self):
        briefing = {"diplomacy": {"federation": 3}, "federation_details": {"federation_id": 3}}
        assert _federation(briefing) == (3, None)


class TestGetLeaderName:
    """Tests for _get_leader_name helper function."""

    def test_returns_name_if_present(self):
        """Returns name field if present."""
        leader = {"id": 1, "name": "Admiral Korath"}
        assert _get_leader_name(leader) == "Admiral Korath"

    def test_falls_back_to_name_key(self):
        """Falls back to name_key if name not present."""
        leader = {"id": 1, "name_key": "NAME_Admiral"}
        assert _get_leader_name(leader) == "Admiral"

    def test_handles_chr_pattern(self):
        """Handles _CHR_ pattern in name_key."""
        leader = {"id": 1, "name_key": "prefix_CHR_Zyx"}
        assert _get_leader_name(leader) == "Zyx"

    def test_falls_back_to_id(self):
        """Falls back to ID if no name available."""
        leader = {"id": 42}
        assert _get_leader_name(leader) == "#42"

    def test_returns_unknown_for_empty_leader(self):
        """Returns #unknown for completely empty leader."""
        assert _get_leader_name({}) == "#unknown"


class TestRecruitmentDateFiltering:
    """Tests for leader recruitment pool placeholder detection."""

    def test_detects_placeholder_year_zero_date(self):
        """Treats year-0 recruitment dates as unrecruited pool entries."""
        assert _is_placeholder_recruitment_date("0.01.01") is True

    def test_ignores_real_recruitment_dates(self):
        """Real recruited leaders should not be filtered out."""
        assert _is_placeholder_recruitment_date("2200.01.01") is False
        assert _is_placeholder_recruitment_date("2391.11.12") is False
        assert _is_placeholder_recruitment_date(None) is False


# --- Tests for compute_events ---


class TestComputeEvents:
    """Tests for the main compute_events function."""

    def test_detects_military_power_change(self, base_prev_snapshot, base_curr_snapshot):
        """Detects significant military power changes."""
        base_prev_snapshot["military"]["military_power"] = 10000
        base_curr_snapshot["military"]["military_power"] = 20000

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "military_power_change" in event_types

    def test_detects_colony_change(self, base_prev_snapshot, base_curr_snapshot):
        """Detects colony count changes."""
        base_prev_snapshot["territory"]["colonies"]["total_count"] = 3
        base_curr_snapshot["territory"]["colonies"]["total_count"] = 5

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "colony_count_change" in event_types

    def test_detects_tech_completed(self, base_prev_snapshot, base_curr_snapshot):
        """Detects technology completion."""
        base_prev_snapshot["technology"]["tech_count"] = 10
        base_curr_snapshot["technology"]["tech_count"] = 15

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "tech_completed" in event_types

    def test_detects_federation_joined(self, base_prev_snapshot, base_curr_snapshot):
        """Detects joining a federation."""
        # The galaxy's first federation, whose ID is 0.
        _in_federation(base_curr_snapshot, 0, "Free Academy Coalition")

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        joined = [e for e in result if e.event_type == "federation_joined"]
        assert [e.summary for e in joined] == ["Joined a federation: Free Academy Coalition"]
        assert joined[0].data["after"] == "Free Academy Coalition"
        assert joined[0].data["after_id"] == 0

    def test_detects_federation_left(self, base_prev_snapshot, base_curr_snapshot):
        """Detects leaving a federation."""
        _in_federation(base_prev_snapshot, 0, "Free Academy Coalition")

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        left = [e for e in result if e.event_type == "federation_left"]
        assert [e.summary for e in left] == ["Left federation: Free Academy Coalition"]

    def test_detects_moving_to_another_federation(self, base_prev_snapshot, base_curr_snapshot):
        _in_federation(base_prev_snapshot, 0, "Free Academy Coalition")
        _in_federation(base_curr_snapshot, 3, "Star Compact")

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        changed = [e for e in result if e.event_type == "federation_changed"]
        assert [e.summary for e in changed] == [
            "Federation changed: Free Academy Coalition → Star Compact"
        ]

    def test_a_federation_named_for_the_first_time_is_not_a_change(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        # The earlier snapshot was taken before federation names were recorded.
        _in_federation(base_prev_snapshot, 3)
        _in_federation(base_curr_snapshot, 3, "Star Compact")

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        assert not [e for e in result if e.event_type.startswith("federation_")]

    def test_joining_a_federation_without_a_recorded_name(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        _in_federation(base_curr_snapshot, 3)

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        joined = [e for e in result if e.event_type == "federation_joined"]
        assert [e.summary for e in joined] == ["Joined a federation"]

    def test_detects_war_started(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new wars starting."""
        base_prev_snapshot["history"]["wars"] = {"wars": [], "by_id": {}}
        base_curr_snapshot["history"]["wars"] = {
            "wars": ["Conquest of Terra"],
            "by_id": {"4": "Conquest of Terra"},
        }

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        started = [e for e in result if e.event_type == "war_started"]
        assert [e.data["war_name"] for e in started] == ["Conquest of Terra"]

    def test_detects_war_ended(self, base_prev_snapshot, base_curr_snapshot):
        """Detects wars ending."""
        base_prev_snapshot["history"]["wars"] = {
            "wars": ["Conquest of Terra"],
            "by_id": {"4": "Conquest of Terra"},
            "battle_locations": {"Conquest of Terra": ["Sol"]},
        }
        base_curr_snapshot["history"]["wars"] = {"wars": [], "by_id": {}}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        ended = [e for e in result if e.event_type == "war_ended"]
        assert [e.summary for e in ended] == ["War ended: Conquest of Terra (fought at Sol)"]

    def test_a_war_read_under_another_name_is_the_same_war(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """The same war ID is one war, however each snapshot's reading named it."""
        base_prev_snapshot["history"]["wars"] = {
            "wars": ["Steccashi MekoNass War"],
            "by_id": {"4": "Steccashi MekoNass War"},
        }
        base_curr_snapshot["history"]["wars"] = {
            "wars": ["Steccashian - Meko'Naan War"],
            "by_id": {"4": "Steccashian - Meko'Naan War"},
        }

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        assert not [e for e in result if e.event_type in {"war_started", "war_ended"}]

    def test_wars_from_a_snapshot_without_ids_are_not_compared(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """Older snapshots only named their wars; a new name is not a new war."""
        base_prev_snapshot["history"]["wars"] = {"wars": ["Steccashi-MekoNass War"]}
        base_curr_snapshot["history"]["wars"] = {
            "wars": ["Steccashian - Meko'Naan War"],
            "by_id": {"4": "Steccashian - Meko'Naan War"},
        }

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        assert not [e for e in result if e.event_type in {"war_started", "war_ended"}]

    def test_a_neighbor_read_under_another_name_is_not_a_new_neighbor(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        def geography(*neighbors):
            return {
                "border_neighbors": [
                    {"empire_id": empire_id, "empire_name": name} for empire_id, name in neighbors
                ]
            }

        base_prev_snapshot["history"]["geography"] = geography((7, "MekoNass Hive"))
        base_curr_snapshot["history"]["geography"] = geography(
            (7, "Meko'Naan Hive"), (9, "Empire of Izk")
        )

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        new = [e.data["empire_name"] for e in result if e.event_type == "new_border_contact"]
        assert new == ["Empire of Izk"]

    def test_detects_leader_hired(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new leaders being hired."""
        base_prev_snapshot["history"]["leaders"]["leaders"] = []
        base_curr_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 1, "class": "admiral", "name": "Admiral Korath", "level": 3}
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "leader_hired" in event_types

    def test_detects_leader_removed(self, base_prev_snapshot, base_curr_snapshot):
        """Detects leaders being removed."""
        base_prev_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 1, "class": "admiral", "name": "Admiral Korath"}
        ]
        base_curr_snapshot["history"]["leaders"]["leaders"] = []

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "leader_removed" in event_types

    def test_detects_leader_died(self, base_prev_snapshot, base_curr_snapshot):
        """Detects leader death (death_date appears)."""
        base_prev_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 1, "class": "admiral", "name": "Admiral Korath", "death_date": None}
        ]
        base_curr_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 1, "class": "admiral", "name": "Admiral Korath", "death_date": "2258.03.15"}
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "leader_died" in event_types

    def test_ignores_recruitment_pool_leader_churn(self, base_prev_snapshot, base_curr_snapshot):
        """Pool rerolls should not appear as hired/removed roster events."""
        base_prev_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 100, "class": "scientist", "name": "Pool A", "recruitment_date": "0.01.01"}
        ]
        base_curr_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 101, "class": "scientist", "name": "Pool B", "recruitment_date": "0.01.01"}
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "leader_hired" not in event_types
        assert "leader_removed" not in event_types

    def test_tracks_real_hire_while_ignoring_pool_reroll(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """A real recruited leader still emits hire even if pool rerolls too."""
        base_prev_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 100, "class": "scientist", "name": "Pool A", "recruitment_date": "0.01.01"},
            {
                "id": 200,
                "class": "commander",
                "name": "Veteran",
                "recruitment_date": "2230.05.20",
            },
        ]
        base_curr_snapshot["history"]["leaders"]["leaders"] = [
            {"id": 101, "class": "scientist", "name": "Pool B", "recruitment_date": "0.01.01"},
            {
                "id": 200,
                "class": "commander",
                "name": "Veteran",
                "recruitment_date": "2230.05.20",
            },
            {
                "id": 201,
                "class": "scientist",
                "name": "Dr. Nova",
                "recruitment_date": "2260.01.01",
            },
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "leader_hired" in event_types
        assert "leader_removed" not in event_types

    def test_detects_alliance_formed(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new alliances forming."""
        base_prev_snapshot["history"]["diplomacy"]["allies"] = []
        base_curr_snapshot["history"]["diplomacy"]["allies"] = [1]
        base_curr_snapshot["history"]["diplomacy"]["empire_names"] = {1: "Friendly Empire"}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "alliance_formed" in event_types

    def test_detects_rivalry_declared(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new rivalries."""
        base_prev_snapshot["history"]["diplomacy"]["rivals"] = []
        base_curr_snapshot["history"]["diplomacy"]["rivals"] = [2]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "rivalry_declared" in event_types

    def test_detects_treaty_signed(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new treaties being signed."""
        base_prev_snapshot["history"]["diplomacy"]["treaties"] = {}
        base_curr_snapshot["history"]["diplomacy"]["treaties"] = {"defensive_pact": [1]}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "treaty_signed" in event_types

    def test_detects_a_treaty_ending_when_it_was_the_last_of_its_kind(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        base_prev_snapshot["history"]["diplomacy"]["treaties"] = {"commercial_pact": [1]}
        base_curr_snapshot["history"]["diplomacy"]["treaties"] = {}

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        assert [e.summary for e in result if e.event_type == "treaty_ended"] == [
            "Treaty ended (commercial_pact) with empire #1"
        ]

    def test_a_corrected_treaty_reading_is_not_recorded_as_history(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """An app update that reads treaties differently did not sign or end anything."""
        base_prev_snapshot["history"]["diplomacy"]["treaties"] = {"defensive_pact": [1, 2]}
        base_curr_snapshot["history"]["diplomacy"].update(
            {"treaties": {"migration_treaty": [3, 4]}, "treaty_reading": 2}
        )

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        assert not [e for e in result if e.event_type in {"treaty_signed", "treaty_ended"}]

        base_prev_snapshot["history"]["diplomacy"]["treaty_reading"] = 2
        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )
        assert sorted(e.event_type for e in result if e.event_type.startswith("treaty_")) == [
            "treaty_ended",
            "treaty_ended",
            "treaty_signed",
            "treaty_signed",
        ]

    def test_detects_midgame_milestone(self, base_prev_snapshot, base_curr_snapshot):
        """Detects entering midgame."""
        base_prev_snapshot["meta"]["date"] = "2249.01.01"
        base_curr_snapshot["meta"]["date"] = "2251.01.01"

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "milestone_midgame" in event_types

    def test_detects_endgame_milestone(self, base_prev_snapshot, base_curr_snapshot):
        """Detects entering endgame."""
        base_prev_snapshot["meta"]["date"] = "2349.01.01"
        base_curr_snapshot["meta"]["date"] = "2351.01.01"

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "milestone_endgame" in event_types

    def test_detects_technology_researched(self, base_prev_snapshot, base_curr_snapshot):
        """Detects individual technologies being researched."""
        base_prev_snapshot["history"]["technology"]["techs"] = ["tech_lasers_1"]
        base_curr_snapshot["history"]["technology"]["techs"] = ["tech_lasers_1", "tech_lasers_2"]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "technology_researched" in event_types

    def test_technology_researched_uses_in_game_names(self, base_prev_snapshot, base_curr_snapshot):
        """Issue #104: tech_cryostasis_1 is "Automated Colony Ships", not "Cryostasis 1"."""
        base_prev_snapshot["history"]["technology"]["techs"] = []
        base_curr_snapshot["history"]["technology"]["techs"] = [
            "tech_cryostasis_1",
            "tech_my_mod_reactor",
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        summaries = {
            e.data["tech"]: e.summary for e in result if e.event_type == "technology_researched"
        }
        assert summaries == {
            "tech_cryostasis_1": "Researched: Automated Colony Ships",
            "tech_my_mod_reactor": "Researched: My Mod Reactor",
        }

    def test_detects_systems_gained(self, base_prev_snapshot, base_curr_snapshot):
        """Detects gaining systems."""
        base_prev_snapshot["history"]["systems"]["system_count"] = 10
        base_curr_snapshot["history"]["systems"]["system_count"] = 15

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "systems_gained" in event_types

    def test_detects_systems_lost(self, base_prev_snapshot, base_curr_snapshot):
        """Detects losing systems."""
        base_prev_snapshot["history"]["systems"]["system_count"] = 15
        base_curr_snapshot["history"]["systems"]["system_count"] = 10

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "systems_lost" in event_types

    def test_detects_policy_changed(self, base_prev_snapshot, base_curr_snapshot):
        """Detects policy changes."""
        base_prev_snapshot["history"]["policies"]["policies"] = {"war_policy": "defensive"}
        base_curr_snapshot["history"]["policies"]["policies"] = {"war_policy": "aggressive"}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "policy_changed" in event_types

    def test_detects_edict_activated(self, base_prev_snapshot, base_curr_snapshot):
        """Detects edicts being activated."""
        base_prev_snapshot["history"]["edicts"]["edicts"] = []
        base_curr_snapshot["history"]["edicts"]["edicts"] = ["edict_research_subsidies"]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "edict_activated" in event_types

    def test_detects_edict_expired(self, base_prev_snapshot, base_curr_snapshot):
        """Detects edicts expiring."""
        base_prev_snapshot["history"]["edicts"]["edicts"] = ["edict_research_subsidies"]
        base_curr_snapshot["history"]["edicts"]["edicts"] = []

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "edict_expired" in event_types

    def test_detects_megastructure_started(self, base_prev_snapshot, base_curr_snapshot):
        """Detects new megastructures starting construction."""
        base_prev_snapshot["history"]["megastructures"]["megastructures"] = []
        base_curr_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "dyson_sphere_0",
                "stage": 0,
                "raw_stage": 0,
                "status": "under_construction",
            }
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "megastructure_started" in event_types

    def test_detects_megastructure_upgraded(self, base_prev_snapshot, base_curr_snapshot):
        """Detects megastructure stage upgrades."""
        base_prev_snapshot["history"]["megastructures"]["megastructures"] = [
            {"id": 0, "type": "dyson_sphere_1", "stage": 1, "raw_stage": 1, "status": "complete"}
        ]
        base_curr_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "dyson_sphere_2",
                "stage": 2,
                "raw_stage": 2,
                "status": "under_construction",
            }
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "megastructure_upgraded" in event_types

    def test_detects_megastructure_construction_completed_without_stage_change(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """Detects same-type construction finishing via status transition."""
        base_prev_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "grand_archive_0",
                "stage": 0,
                "raw_stage": 0,
                "status": "under_construction",
            }
        ]
        base_curr_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "grand_archive_0",
                "stage": 0,
                "raw_stage": 0,
                "status": "complete",
            }
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "megastructure_construction_completed" in event_types

    def test_detects_megastructure_restored(self, base_prev_snapshot, base_curr_snapshot):
        """Detects a ruined megastructure being restored."""
        base_prev_snapshot["history"]["megastructures"]["megastructures"] = [
            {"id": 0, "type": "interstellar_assembly_ruined", "stage": 0, "status": "ruined"}
        ]
        base_curr_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "interstellar_assembly_restored",
                "stage": 0,
                "status": "restored",
            }
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "megastructure_restored" in event_types

    def test_detects_megastructure_ruined(self, base_prev_snapshot, base_curr_snapshot):
        """Detects a megastructure becoming ruined."""
        base_prev_snapshot["history"]["megastructures"]["megastructures"] = [
            {
                "id": 0,
                "type": "interstellar_assembly_4",
                "stage": 4,
                "raw_stage": 4,
                "status": "complete",
            }
        ]
        base_curr_snapshot["history"]["megastructures"]["megastructures"] = [
            {"id": 0, "type": "interstellar_assembly_ruined", "stage": 0, "status": "ruined"}
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "megastructure_ruined" in event_types

    def test_detects_crisis_started(self, base_prev_snapshot, base_curr_snapshot):
        """Detects crisis beginning."""
        base_prev_snapshot["history"]["crisis"] = {"active": False, "type": None}
        base_curr_snapshot["history"]["crisis"] = {"active": True, "type": "prethoryn"}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "crisis_started" in event_types

    def test_detects_crisis_defeated(self, base_prev_snapshot, base_curr_snapshot):
        """Detects crisis being defeated."""
        base_prev_snapshot["history"]["crisis"] = {"active": True, "type": "prethoryn"}
        base_curr_snapshot["history"]["crisis"] = {"active": False, "type": None}

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "crisis_defeated" in event_types

    def test_tells_crises_apart_when_several_run(self, base_prev_snapshot, base_curr_snapshot):
        """One crisis can end or begin while another is still in progress."""
        both = {
            "active": True,
            "type": "prethoryn",
            "crisis_types_detected": ["contingency", "prethoryn"],
        }
        one = {"active": True, "type": "contingency"}

        def crisis_events(before, after):
            base_prev_snapshot["history"]["crisis"] = before
            base_curr_snapshot["history"]["crisis"] = after
            result = compute_events(
                prev=base_prev_snapshot,
                curr=base_curr_snapshot,
                from_snapshot_id=1,
                to_snapshot_id=2,
            )
            return [
                (e.event_type, e.data["crisis_type"])
                for e in result
                if e.event_type.startswith("crisis_")
            ]

        assert crisis_events(both, one) == [("crisis_defeated", "prethoryn")]
        assert crisis_events(one, both) == [("crisis_started", "prethoryn")]
        assert crisis_events(both, both) == []

    def test_a_crisis_beaten_between_two_snapshots_is_recorded(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        def defeats(before, after):
            base_prev_snapshot["history"]["crisis"] = before
            base_curr_snapshot["history"]["crisis"] = after
            result = compute_events(
                prev=base_prev_snapshot,
                curr=base_curr_snapshot,
                from_snapshot_id=1,
                to_snapshot_id=2,
            )
            return [e.data["crisis_type"] for e in result if e.event_type == "crisis_defeated"]

        beaten = {"active": False, "type": None, "defeated": ["prethoryn"]}
        assert defeats({"active": False, "type": None, "defeated": []}, beaten) == ["prethoryn"]
        assert defeats({"active": True, "type": "prethoryn", "defeated": []}, beaten) == [
            "prethoryn"
        ]
        assert defeats(beaten, beaten) == []
        # A snapshot that never recorded defeats cannot date this one.
        assert defeats({"active": False, "type": None}, beaten) == []

    def test_full_border_list_does_not_invent_new_neighbors(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """The save reader lists 15 neighbors; one that moves up the list is not new."""

        def new_neighbors(before, after):
            for snapshot, ids in ((base_prev_snapshot, before), (base_curr_snapshot, after)):
                snapshot["history"]["geography"] = {
                    "border_neighbors": [
                        {"empire_id": i, "empire_name": f"Empire {i}"} for i in ids
                    ]
                }
            result = compute_events(
                prev=base_prev_snapshot,
                curr=base_curr_snapshot,
                from_snapshot_id=1,
                to_snapshot_id=2,
            )
            return [e.summary for e in result if e.event_type == "new_border_contact"]

        assert new_neighbors(range(15), [*range(14), 20]) == []
        assert new_neighbors(range(14), [*range(14), 20]) == ["New border neighbor: Empire 20"]

    def test_detects_fallen_empire_awakened(self, base_prev_snapshot, base_curr_snapshot):
        """Detects fallen empire awakening."""
        base_prev_snapshot["history"]["fallen_empires"]["fallen_empires"] = [
            {"name": "Ancient Preservers", "status": "dormant", "archetype": "xenophile"}
        ]
        base_curr_snapshot["history"]["fallen_empires"]["fallen_empires"] = [
            {"name": "Ancient Preservers", "status": "awakened", "archetype": "xenophile"}
        ]

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "fallen_empire_awakened" in event_types

    def test_a_fallen_empire_that_takes_a_new_name_on_awakening_is_still_seen(
        self, base_prev_snapshot, base_curr_snapshot
    ):
        """The game renames an empire when it awakens; its ID stays the same."""
        base_prev_snapshot["history"]["fallen_empires"]["fallen_empires"] = [
            {"country_id": 15, "name": "Steccashian Conservers", "status": "dormant"}
        ]
        base_curr_snapshot["history"]["fallen_empires"]["fallen_empires"] = [
            {"country_id": 15, "name": "Steccashian Guardians", "status": "awakened"}
        ]

        result = compute_events(
            prev=base_prev_snapshot, curr=base_curr_snapshot, from_snapshot_id=1, to_snapshot_id=2
        )

        awakened = [e for e in result if e.event_type == "fallen_empire_awakened"]
        assert [e.data["name"] for e in awakened] == ["Steccashian Guardians"]

    def test_detects_war_in_heaven_started(self, base_prev_snapshot, base_curr_snapshot):
        """Detects War in Heaven beginning."""
        base_prev_snapshot["history"]["fallen_empires"]["war_in_heaven"] = False
        base_curr_snapshot["history"]["fallen_empires"]["war_in_heaven"] = True

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        event_types = [e.event_type for e in result]
        assert "war_in_heaven_started" in event_types

    def test_no_events_for_identical_snapshots(self, base_prev_snapshot):
        """Returns empty list for identical snapshots."""
        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_prev_snapshot,
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        assert result == []

    def test_handles_empty_snapshots(self):
        """Handles empty snapshot dicts gracefully."""
        result = compute_events(
            prev={},
            curr={},
            from_snapshot_id=1,
            to_snapshot_id=2,
        )
        assert isinstance(result, list)

    def test_event_data_includes_snapshot_ids(self, base_prev_snapshot, base_curr_snapshot):
        """Event data includes from/to snapshot IDs."""
        base_prev_snapshot["territory"]["colonies"]["total_count"] = 3
        base_curr_snapshot["territory"]["colonies"]["total_count"] = 5

        result = compute_events(
            prev=base_prev_snapshot,
            curr=base_curr_snapshot,
            from_snapshot_id=42,
            to_snapshot_id=43,
        )
        colony_event = next((e for e in result if e.event_type == "colony_count_change"), None)
        assert colony_event is not None
        assert colony_event.data["from_snapshot_id"] == 42
        assert colony_event.data["to_snapshot_id"] == 43


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def _nomad_state(stage, *, energy, minerals, nomadic=True):
    state = {"economy": {"net_monthly": {"energy": energy, "minerals": minerals}}}
    if nomadic:
        state["nomad"] = {"is_nomadic": True, "operational_reserves": {"stage": stage}}
    return state


def test_nomad_reserve_stage_replaces_pooled_resource_swings():
    events = compute_events(
        prev=_nomad_state("high", energy=40.0, minerals=-10.0),
        curr=_nomad_state("critical", energy=-80.0, minerals=150.0),
        from_snapshot_id=1,
        to_snapshot_id=2,
    )
    assert [event.event_type for event in events] == ["operational_reserves_stage_change"]
    assert events[0].summary == "Operational Reserves: high → critical"


def test_first_nomad_snapshot_after_an_older_state_reports_no_swing():
    events = compute_events(
        prev=_nomad_state(None, energy=40.0, minerals=-10.0, nomadic=False),
        curr=_nomad_state("medium", energy=-80.0, minerals=150.0),
        from_snapshot_id=1,
        to_snapshot_id=2,
    )
    assert events == []


def test_settled_empires_still_report_energy_and_mineral_swings():
    events = compute_events(
        prev=_nomad_state(None, energy=40.0, minerals=-10.0, nomadic=False),
        curr=_nomad_state(None, energy=-80.0, minerals=150.0, nomadic=False),
        from_snapshot_id=1,
        to_snapshot_id=2,
    )
    assert {event.event_type for event in events} == {"energy_net_change", "minerals_net_change"}
