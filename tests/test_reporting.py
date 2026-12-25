from __future__ import annotations

import pytest

from backend.core.chronicle import ChronicleGenerator
from backend.core.database import GameDatabase
from backend.core.reporting import _fmt_delta


@pytest.mark.parametrize(
    ("before", "after", "shown"),
    [
        (10.0, 25.5, "+10.0 → +25.5 (+15.5)"),
        (10.0, -5.0, "+10.0 → -5.0 (-15.0)"),
        (1000, 2500, "1,000 → 2,500 (+1,500)"),
        (3, 1, "3 → 1 (-2)"),
    ],
)
def test_a_change_has_one_sign(before, after, shown):
    assert _fmt_delta(before, after) == shown


def test_recap_events_are_in_the_order_they_happened(tmp_path):
    db = GameDatabase(tmp_path / "history.db")
    try:
        session_id = db.get_or_create_active_session(
            save_id="save", save_path="a.sav", empire_name="Synthetic Union"
        )
        for month in (1, 2, 3):
            db.insert_events(
                session_id=session_id,
                captured_at=month,
                game_date=f"2250.0{month}.01",
                events=[{"event_type": "war_started", "summary": f"War {month}", "data": {}}],
            )
        data = ChronicleGenerator(db)._gather_session_data(session_id, max_events=2)
    finally:
        db.close()
    assert [event["summary"] for event in data["events"]] == ["War 2", "War 3"]
