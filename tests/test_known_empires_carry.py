"""An empire the player has met stays met when a later save no longer shows it.

An empire can be visible only through a war or a treaty. When that ends, the next
one must not be recorded as a first contact.
"""

from __future__ import annotations

from contextlib import closing
from typing import Any

import pytest

from backend.core.database import GameDatabase
from backend.core.events import carry_met_empires
from backend.core.history import record_snapshot_from_briefing

RIVAL = {15: "Aggressor Imperium"}


def _briefing(date: str, empires: dict[int, str], *, player_id: int = 0) -> dict[str, Any]:
    return {
        "meta": {
            "date": date,
            "campaign_id": "synthetic",
            "player_id": player_id,
            "empire_name": "Reporter Republic",
        },
        "history": {
            "diplomacy": {
                "player_id": player_id,
                "allies": [],
                "rivals": [],
                "treaties": {},
                "treaty_reading": 4,
                "empire_names": {str(cid): name for cid, name in empires.items()},
                "known_empire_ids": sorted(empires),
            }
        },
    }


def _first_contacts(tmp_path, sessions: list[list[tuple[str, dict[int, str]]]]) -> list[str]:
    """First contacts recorded for saves given as (date, visible empires), per app session."""
    dates: list[str] = []
    with closing(GameDatabase(tmp_path / "history.db")) as db:
        for saves in sessions:
            session_id = None
            for date, empires in saves:
                _, _, session_id = record_snapshot_from_briefing(
                    db=db,
                    save_path=tmp_path / f"{date}.sav",
                    save_hash=date,
                    briefing=_briefing(date, empires),
                )
            events = db.get_recent_events(session_id=session_id, limit=50)
            dates += [e["game_date"] for e in events if e["event_type"] == "first_contact"]
            db.execute("UPDATE sessions SET ended_at = 1 WHERE id = ?;", (session_id,))
    return dates


def test_meeting_an_empire_again_is_not_a_first_contact(tmp_path):
    saves = [("2250.01.01", {}), ("2251.01.01", RIVAL), ("2255.01.01", {}), ("2256.01.01", {})]
    assert _first_contacts(tmp_path, [[*saves, ("2260.01.01", RIVAL)]]) == ["2251.01.01"]


def test_a_new_app_session_remembers_empires_met_in_the_last_one(tmp_path):
    first = [("2250.01.01", {}), ("2251.01.01", RIVAL), ("2255.01.01", {})]
    second = [("2256.01.01", {}), ("2260.01.01", {**RIVAL, 16: "Newcomer Union"})]
    with_newcomer = _first_contacts(tmp_path, [first, second])
    assert with_newcomer == ["2251.01.01", "2260.01.01"]


def test_a_new_app_session_records_only_the_empire_that_is_new(tmp_path):
    first = [("2250.01.01", {}), ("2251.01.01", RIVAL), ("2255.01.01", {})]
    second = [("2256.01.01", {}), ("2260.01.01", RIVAL)]
    assert _first_contacts(tmp_path, [first, second]) == ["2251.01.01"]


def test_the_forgotten_empire_keeps_its_name():
    carried = carry_met_empires(_briefing("2250.01.01", RIVAL), _briefing("2251.01.01", {}))
    assert carried["history"]["diplomacy"]["empire_names"] == {"15": "Aggressor Imperium"}


@pytest.mark.parametrize(
    "current",
    [
        _briefing("2251.01.01", {}, player_id=3),
        _briefing("2251.01.01", RIVAL),
        {"meta": {"date": "2251.01.01"}},
    ],
    ids=["another empire", "nothing forgotten", "no history"],
)
def test_nothing_is_carried(current):
    assert carry_met_empires(_briefing("2250.01.01", RIVAL), current) is current
