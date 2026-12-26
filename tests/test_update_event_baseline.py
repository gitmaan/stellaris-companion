"""An app update that reads saves more accurately is not something that happened in the game."""

from __future__ import annotations

import json
from contextlib import closing

import pytest

from backend.core.database import GameDatabase
from backend.core.history import EVENT_READING_VERSION, record_snapshot_from_briefing


def _briefing(date: str, *, energy: float, colonies: int, wars: dict | None = None) -> dict:
    return {
        "meta": {"date": date, "empire_name": "Aurora Union", "campaign_id": "c1", "player_id": 0},
        "military": {"military_power": 5000 if energy > 0 else 50000},
        "economy": {"net_monthly": {"energy": energy}},
        "territory": {"colonies": {"total_count": colonies}},
        "technology": {},
        "diplomacy": {},
        "history": {
            "wars": {"count": len(wars or {}), "by_id": wars or {}},
            "crisis": {"active": energy < 0, "type": "voidworms"},
        },
    }


def _record(
    db: GameDatabase,
    briefing: dict,
    *,
    reading: int | None = EVENT_READING_VERSION,
    is_new: bool = True,
):
    inserted, snapshot_id, _ = record_snapshot_from_briefing(
        db=db, save_path=None, save_hash=json.dumps(briefing), briefing=briefing
    )
    assert inserted is is_new
    if reading != EVENT_READING_VERSION:
        state = json.loads(db.get_snapshot_row(snapshot_id)["event_state_json"])
        state.pop("reading_version")
        if reading is not None:
            state["reading_version"] = reading
        db.execute(
            "UPDATE snapshots SET event_state_json = ? WHERE id = ?;",
            (json.dumps(state), snapshot_id),
        )


def _event_types(db: GameDatabase) -> set[str]:
    return {row["event_type"] for row in db.execute("SELECT event_type FROM events;").fetchall()}


CHANGES = {"energy_net_change", "colony_count_change", "military_power_change", "crisis_started"}
WAR = {"7": "Synthetic War"}


@pytest.mark.parametrize("reading", [None, EVENT_READING_VERSION - 1])
def test_rereading_the_same_save_after_an_update_corrects_its_snapshot(tmp_path, reading):
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        _record(db, _briefing("2300.01.01", energy=250, colonies=19), reading=reading)
        _record(db, _briefing("2300.01.01", energy=-80, colonies=17), is_new=False)
        assert _event_types(db) == set()
        rows = db.execute("SELECT colony_count, energy_net FROM snapshots;").fetchall()
        assert [tuple(row) for row in rows] == [(17, -80)]

        # The corrected reading is the new baseline, so real changes count again.
        _record(db, _briefing("2301.01.01", energy=200, colonies=21))
        assert {"energy_net_change", "colony_count_change"} <= _event_types(db)


def test_another_save_from_the_same_date_after_an_update_keeps_its_war(tmp_path):
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        _record(db, _briefing("2300.01.01", energy=250, colonies=19), reading=None)
        _record(db, _briefing("2300.01.01", energy=-80, colonies=17, wars=WAR))
        # The readings are still from different versions, so only the war is trusted.
        assert _event_types(db) == {"war_started"}


def test_a_later_save_after_an_update_keeps_only_events_that_can_be_trusted(tmp_path):
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        _record(db, _briefing("2300.01.01", energy=250, colonies=19), reading=None)
        _record(db, _briefing("2301.01.01", energy=-80, colonies=17, wars=WAR))
        assert _event_types(db) == {"war_started"}


def test_saves_read_by_the_same_version_are_compared_in_full(tmp_path):
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        _record(db, _briefing("2300.01.01", energy=250, colonies=19))
        _record(db, _briefing("2301.01.01", energy=-80, colonies=17, wars=WAR))
        assert {*CHANGES, "war_started"} <= _event_types(db)


def test_two_saves_on_one_date_read_by_the_same_version_stay_separate(tmp_path):
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        _record(db, _briefing("2300.01.01", energy=250, colonies=19))
        _record(db, _briefing("2300.01.01", energy=-80, colonies=17, wars=WAR))
        assert {*CHANGES, "war_started"} <= _event_types(db)
