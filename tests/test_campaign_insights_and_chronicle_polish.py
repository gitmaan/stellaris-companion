"""Tests for campaign telemetry, deterministic catch-up, chapter source events, and Chronicle polish."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from backend.api.server import create_app
from backend.core.chronicle import ChronicleGenerator
from backend.core.chronicle_store import cached_chronicle_response
from backend.core.database import GameDatabase
from backend.core.history import extract_snapshot_metrics, record_snapshot_from_briefing
from backend.core.utils import compute_save_hash_from_briefing


def _make_briefing(
    *,
    date: str,
    empire_name: str = "United Nations of Earth",
    campaign_id: str = "camp-uuid-pr5",
    player_id: int = 0,
    military_power: int = 1000,
    colony_count: int = 2,
    total_population: int = 40,
    energy: float = 25.0,
    alloys: float = 18.0,
    trade: float = 30.0,
    research_total: float = 95.5,
    tech_power: int = 300,
    economy_power: int = 500,
    war_count: int = 0,
) -> dict:
    return {
        "meta": {
            "date": date,
            "empire_name": empire_name,
            "campaign_id": campaign_id,
            "player_id": player_id,
            "version": "4.5.2",
        },
        "identity": {
            "empire_name": empire_name,
            "authority": "auth_democratic",
            "ethics": ["ethic_egalitarian", "ethic_xenophile"],
            "civics": ["civic_beacon_of_liberty"],
        },
        "situation": {"war_count": war_count},
        "military": {"military_power": military_power},
        "economy": {
            "economy_power": economy_power,
            "tech_power": tech_power,
            "net_monthly": {"energy": energy, "alloys": alloys, "trade": trade},
            "key_resources": {"research_total": research_total},
        },
        "territory": {
            "colonies": {
                "total_count": colony_count,
                "total_population": total_population,
            }
        },
    }


def test_schema_v14_to_v15_upgrade_preserves_existing_snapshots_and_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "upgrade_v14.db"
    db = GameDatabase(db_path)
    try:
        sid = db.create_session(save_id="save-legacy", empire_name="Legacy Empire")
        snap_id = db.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="hash-1",
            military_power=500,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=12.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        assert db.get_schema_version() == 16
    finally:
        db.close()

    # Downgrade schema version back to 14 and drop the v15 columns to simulate an existing v14 DB.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP INDEX idx_snapshots_timeline;")
        for col in ("tech_power", "economy_power", "total_pops", "research_total", "trade_net"):
            conn.execute(f"ALTER TABLE snapshots DROP COLUMN {col};")
        # Also test idempotency by re-adding one column before migration runs.
        conn.execute("ALTER TABLE snapshots ADD COLUMN tech_power INTEGER;")
        conn.execute("ALTER TABLE sessions DROP COLUMN previous_session_snapshot_id;")
        conn.execute("UPDATE schema_version SET version = 14;")
        conn.execute("PRAGMA user_version = 14;")
        conn.commit()
    finally:
        conn.close()

    upgraded = GameDatabase(db_path)
    try:
        assert upgraded.get_schema_version() == 16
        cols = {row["name"] for row in upgraded.execute("PRAGMA table_info(snapshots);").fetchall()}
        assert {"tech_power", "economy_power", "total_pops", "research_total", "trade_net"} <= cols
        assert "events_pending" in cols
        session_cols = {
            row["name"] for row in upgraded.execute("PRAGMA table_info(sessions);").fetchall()
        }
        assert "previous_session_snapshot_id" in session_cols
        row = upgraded.get_snapshot_row(snap_id)
        assert row is not None
        assert row["military_power"] == 500
        assert row["tech_power"] is None
        assert row["total_pops"] is None
    finally:
        upgraded.close()


@pytest.mark.parametrize("analyzed", [False, True])
@pytest.mark.parametrize("read", ["get_campaign_timeline", "get_campaign_catchup"])
def test_campaign_insights_read_snapshots_from_covering_index_only(
    tmp_path: Path, read: str, analyzed: bool
):
    db = GameDatabase(tmp_path / "covering.db")
    try:
        for campaign in range(3):
            for _ in range(4):
                sid = db.create_session(save_id=f"save-{campaign}", empire_name="Empire")
                for i in range(10):
                    db.insert_snapshot(
                        session_id=sid,
                        game_date=f"22{i:02d}.01.01",
                        save_hash=f"{sid}-{i}",
                        military_power=i,
                        colony_count=1,
                        wars_count=0,
                        energy_net=1.0,
                        alloys_net=1.0,
                        full_briefing_json=None,
                        event_state_json=json.dumps({"filler": "x" * 5000}),
                    )
        if analyzed:
            db.execute("ANALYZE;")

        # Explain the statements the method really runs, so a new column in either
        # query fails here until the index carries it too.
        statements: list[str] = []
        db._conn.set_trace_callback(statements.append)
        getattr(db, read)(save_id="save-1")
        db._conn.set_trace_callback(None)
        history_reads = [sql for sql in statements if "sn.military_power" in sql]
        assert len(history_reads) == 1
        plan = [
            row["detail"] for row in db.execute(f"EXPLAIN QUERY PLAN {history_reads[0]}").fetchall()
        ]
        assert any(
            "SEARCH sn USING COVERING INDEX idx_snapshots_timeline" in step for step in plan
        ), plan
    finally:
        db.close()


def test_schema_v15_to_v16_adds_timeline_index_without_changing_insights(tmp_path: Path):
    db_path = tmp_path / "upgrade_v15.db"
    db = GameDatabase(db_path)
    try:
        # Mixed history: a row from before the telemetry columns, a rewind to an
        # earlier date and an undated row.
        sid = db.create_session(save_id="save-mixed", empire_name="Mixed Empire")
        for i, (date, tech_power) in enumerate(
            [
                ("2200.01.01", None),
                ("2210.01.01", 100),
                ("2220.01.01", 200),
                ("2205.01.01", 50),
                ("2206.01.01", 60),
                (None, 70),
            ]
        ):
            db.insert_snapshot(
                session_id=sid,
                game_date=date,
                save_hash=f"hash-{i}",
                military_power=i,
                colony_count=1,
                wars_count=0,
                energy_net=1.5,
                alloys_net=None,
                full_briefing_json=None,
                event_state_json="{}",
                tech_power=tech_power,
            )
        db.execute("DROP INDEX idx_snapshots_timeline;")
        db._set_schema_version(15)
        timeline = db.get_campaign_timeline(save_id="save-mixed")
        catchup = db.get_campaign_catchup(save_id="save-mixed")
    finally:
        db.close()

    assert [p["tech_power"] for p in timeline["points"]] == [None, 50, 60]

    upgraded = GameDatabase(db_path)
    try:
        assert upgraded.get_schema_version() == 16
        assert upgraded.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_snapshots_timeline';"
        ).fetchone()
        assert upgraded.get_campaign_timeline(save_id="save-mixed") == timeline
        assert upgraded.get_campaign_catchup(save_id="save-mixed") == catchup
    finally:
        upgraded.close()


def test_extract_snapshot_metrics_reads_telemetry_and_fallbacks(tmp_path: Path):
    briefing = _make_briefing(
        date="2235.06.01",
        military_power=4200,
        colony_count=5,
        total_population=138,
        energy=64.5,
        alloys=51.0,
        trade=88.25,
        research_total=312.5,
        tech_power=900,
        economy_power=1450,
        war_count=1,
    )
    metrics = extract_snapshot_metrics(briefing)
    assert metrics["military_power"] == 4200
    assert metrics["colony_count"] == 5
    assert metrics["wars_count"] == 1
    assert metrics["tech_power"] == 900
    assert metrics["economy_power"] == 1450
    assert metrics["total_pops"] == 138
    assert metrics["research_total"] == pytest.approx(312.5)
    assert metrics["trade_net"] == pytest.approx(88.25)

    # Fallback paths when colonies.total_population / key_resources.research_total are absent
    fallback_briefing = {
        "meta": {
            "date": "2240.01.01",
            "empire_name": "Fallback",
            "campaign_id": "fb",
            "player_id": 0,
        },
        "military": {
            "military_power": 900,
            "wars": {"wars": [{"name": "War A"}, {"name": "War B"}]},
        },
        "economy": {
            "pop_statistics": {"total_pops": 77},
            "resources": {"summary": {"research_total": 144.0}},
            "net_monthly": {"energy": -5.0, "alloys": 20.0, "trade": 15.0},
        },
        "territory": {"colonies": {"total_count": 3}},
    }
    fb_metrics = extract_snapshot_metrics(fallback_briefing)
    assert fb_metrics["total_pops"] == 77
    assert fb_metrics["research_total"] == pytest.approx(144.0)
    assert fb_metrics["wars_count"] == 2

    # Persisted through record_snapshot_from_briefing into DB
    db = GameDatabase(tmp_path / "metrics.db")
    try:
        inserted, snap_id, _ = record_snapshot_from_briefing(
            db=db,
            save_path=tmp_path / "autosave.sav",
            save_hash="hash-v14",
            briefing=briefing,
        )
        assert inserted is True
        assert snap_id is not None
        row = db.get_snapshot_row(snap_id)
        assert row is not None
        assert row["tech_power"] == 900
        assert row["economy_power"] == 1450
        assert row["total_pops"] == 138
        assert row["research_total"] == pytest.approx(312.5)
        assert row["trade_net"] == pytest.approx(88.25)
        assert row["wars_count"] == 1
    finally:
        db.close()


def test_campaign_timeline_excludes_rolled_back_branch_and_downsamples(tmp_path: Path):
    db = GameDatabase(tmp_path / "timeline.db")
    try:
        sid = db.create_session(save_id="save-tl", empire_name="Timeline Empire")
        s1 = db.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="h1",
            military_power=300,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=12.0,
            tech_power=100,
            economy_power=200,
            total_pops=30,
            research_total=45.0,
            trade_net=15.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        # Superseded future branch (2225) that gets rolled back when player reloads 2210
        s2_abandoned = db.insert_snapshot(
            session_id=sid,
            game_date="2225.01.01",
            save_hash="h2",
            military_power=99999,
            colony_count=12,
            wars_count=3,
            energy_net=-99.0,
            alloys_net=400.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid,
            captured_at=1002,
            game_date="2225.01.01",
            events=[
                {
                    "event_type": "war_started",
                    "summary": "Abandoned branch war",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s2_abandoned},
                }
            ],
        )
        # Rewound save at 2210, followed by 2210 same-date overwrite, then 2220
        s3 = db.insert_snapshot(
            session_id=sid,
            game_date="2210.01.01",
            save_hash="h3",
            military_power=1200,
            colony_count=3,
            wars_count=1,
            energy_net=20.0,
            alloys_net=25.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s3_dup = db.insert_snapshot(
            session_id=sid,
            game_date="2210.01.01",
            save_hash="h3b",
            military_power=1350,
            colony_count=3,
            wars_count=1,
            energy_net=22.0,
            alloys_net=26.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid,
            captured_at=1004,
            game_date="2210.01.01",
            events=[
                {
                    "event_type": "federation_joined",
                    "summary": "Joined Galactic Compact",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s3_dup},
                }
            ],
        )
        s4 = db.insert_snapshot(
            session_id=sid,
            game_date="2220.01.01",
            save_hash="h4",
            military_power=2600,
            colony_count=5,
            wars_count=0,
            energy_net=45.0,
            alloys_net=40.0,
            full_briefing_json=None,
            event_state_json=None,
        )

        tl = db.get_campaign_timeline(save_id="save-tl")
        dates = [pt["game_date"] for pt in tl["points"]]
        assert dates == ["2200.01.01", "2210.01.01", "2220.01.01"]
        # Same-date duplicate collapses to latest snapshot
        assert tl["points"][1]["snapshot_id"] == s3_dup
        assert tl["points"][1]["military_power"] == 1350
        # Abandoned branch snapshot and milestone are excluded
        assert all(pt["snapshot_id"] != s2_abandoned for pt in tl["points"])
        assert [m["summary"] for m in tl["milestones"]] == ["Joined Galactic Compact"]
        assert tl["points"][-1]["snapshot_id"] == s4
        assert s3 != s3_dup

        # Downsampling preserves first and last points
        for yr in range(2221, 2245):
            db.insert_snapshot(
                session_id=sid,
                game_date=f"{yr}.01.01",
                save_hash=f"h-{yr}",
                military_power=2600 + (yr - 2220) * 100,
                colony_count=5,
                wars_count=0,
                energy_net=45.0,
                alloys_net=40.0,
                full_briefing_json=None,
                event_state_json=None,
            )
        sampled = db.get_campaign_timeline(save_id="save-tl", max_points=6)
        assert sampled["point_count"] == 6
        assert sampled["downsampled"] is True
        assert sampled["points"][0]["game_date"] == "2200.01.01"
        assert sampled["points"][-1]["game_date"] == "2244.01.01"
    finally:
        db.close()


def test_campaign_catchup_handles_returning_same_date_and_progressing_sessions(tmp_path: Path):
    db = GameDatabase(tmp_path / "catchup.db")
    try:
        sid1 = db.create_session(save_id="save-cu", empire_name="Sol Republic")
        s1 = db.insert_snapshot(
            session_id=sid1,
            game_date="2200.01.01",
            save_hash="c1",
            military_power=400,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=12.0,
            total_pops=32,
            research_total=40.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        # Single snapshot case
        first_cu = db.get_campaign_catchup(save_id="save-cu")
        assert first_cu["has_history"] is False
        assert first_cu["comparison_basis"] == "single_snapshot"

        s2 = db.insert_snapshot(
            session_id=sid1,
            game_date="2215.01.01",
            save_hash="c2",
            military_power=1800,
            colony_count=4,
            wars_count=1,
            energy_net=35.0,
            alloys_net=28.0,
            total_pops=88,
            research_total=155.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid1,
            captured_at=2000,
            game_date="2212.06.01",
            events=[
                {
                    "event_type": "war_started",
                    "summary": "War declared against Krall Hegemony",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
                }
            ],
        )
        db.end_session(session_id=sid1)

        # Player reopens campaign next week on the exact same save date (2215.01.01)
        sid2 = db.create_session(save_id="save-cu", empire_name="Sol Republic")
        db.insert_snapshot(
            session_id=sid2,
            game_date="2215.01.01",
            save_hash="c2-reopen",
            military_power=1800,
            colony_count=4,
            wars_count=1,
            energy_net=35.0,
            alloys_net=28.0,
            total_pops=88,
            research_total=155.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        reopen_cu = db.get_campaign_catchup(save_id="save-cu")
        assert reopen_cu["has_history"] is True
        assert reopen_cu["comparison_basis"] == "previous_session"
        assert reopen_cu["from_date"] == "2200.01.01"
        assert reopen_cu["to_date"] == "2215.01.01"
        assert reopen_cu["years_elapsed"] == pytest.approx(15.0)
        assert reopen_cu["deltas"]["military_power"] == 1400
        assert reopen_cu["deltas"]["total_pops"] == 56
        assert [e["summary"] for e in reopen_cu["recent_events"]] == [
            "War declared against Krall Hegemony"
        ]

        # Player advances in session 2 -> compares since end of session 1
        s4 = db.insert_snapshot(
            session_id=sid2,
            game_date="2221.01.01",
            save_hash="c4",
            military_power=2500,
            colony_count=5,
            wars_count=0,
            energy_net=52.0,
            alloys_net=44.0,
            total_pops=110,
            research_total=210.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid2,
            captured_at=3000,
            game_date="2220.03.01",
            events=[
                {
                    "event_type": "war_ended",
                    "summary": "Victory over Krall Hegemony",
                    "data": {"from_snapshot_id": s2, "to_snapshot_id": s4},
                }
            ],
        )
        progressed_cu = db.get_campaign_catchup(save_id="save-cu")
        assert progressed_cu["comparison_basis"] == "since_previous_session"
        assert progressed_cu["from_date"] == "2215.01.01"
        assert progressed_cu["to_date"] == "2221.01.01"
        assert progressed_cu["deltas"]["military_power"] == 700
        assert progressed_cu["deltas"]["wars_count"] == -1
        assert [e["summary"] for e in progressed_cu["recent_events"]] == [
            "Victory over Krall Hegemony"
        ]
    finally:
        db.close()


def test_chapter_source_events_and_api_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("STELLARIS_API_TOKEN", "test-token")
    db = GameDatabase(tmp_path / "api.db")
    try:
        sid = db.create_session(save_id="save-api", empire_name="Aurelian Concord")
        s1 = db.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="a1",
            military_power=300,
            colony_count=1,
            wars_count=0,
            energy_net=15.0,
            alloys_net=12.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s2 = db.insert_snapshot(
            session_id=sid,
            game_date="2212.01.01",
            save_hash="a2",
            military_power=1100,
            colony_count=3,
            wars_count=0,
            energy_net=28.0,
            alloys_net=25.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid,
            captured_at=1010,
            game_date="2208.05.01",
            events=[
                {
                    "event_type": "first_contact",
                    "summary": "First contact with Vhel Confederacy",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
                }
            ],
        )

        chapters_data = {
            "format_version": 1,
            "chapters": [
                {
                    "number": 1,
                    "title": "First Steps",
                    "start_date": "2200.01.01",
                    "end_date": "2212.01.01",
                    "start_snapshot_id": s1,
                    "end_snapshot_id": s2,
                    "narrative": "The Aurelian Concord ventured into the stars.",
                    "summary": "Early exploration and first contact.",
                    "is_finalized": True,
                    "source_bundle": {
                        "version": 1,
                        "source_event_count": 2,
                        "partial_coverage": True,
                        "events": [
                            {
                                "id": 99,
                                "game_date": "2208.05.01",
                                "event_type": "first_contact",
                                "summary": "Bundled event summary",
                            }
                        ],
                    },
                },
                {
                    "number": 2,
                    "title": "Legacy Chapter",
                    "start_date": "2200.01.01",
                    "end_date": "2212.01.01",
                    "start_snapshot_id": s1,
                    "end_snapshot_id": s2,
                    "narrative": "Legacy chapter without source_bundle.",
                    "summary": "",
                    "is_finalized": True,
                },
            ],
            "current_era_start_date": "2212.01.01",
            "current_era_start_snapshot_id": s2,
        }
        db.upsert_chronicle_by_save_id(
            save_id="save-api",
            session_id=sid,
            chronicle_text="chronicle",
            chapters_json=json.dumps(chapters_data),
            event_count=1,
            snapshot_count=2,
            language="en",
        )

        # Bulk cached chronicle MUST still keep source_bundle out of the payload
        cached = db.get_cached_chronicle_for_save("save-api", language="en")
        bulk = cached_chronicle_response(cached)
        assert "source_bundle" not in bulk["chapters"][0]

        app = create_app()
        app.state.db = db
        client = TestClient(app)
        headers = {"Authorization": "Bearer test-token"}

        # Chapter 1 reads from stored source_bundle
        r1 = client.get(
            "/api/playthroughs/save-api/chronicle/chapters/1/events?language=en",
            headers=headers,
        )
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["source"] == "recorded_bundle"
        assert body1["total_event_count"] == 2
        assert body1["partial_coverage"] is True
        assert [e["summary"] for e in body1["events"]] == ["Bundled event summary"]

        # Chapter 2 falls back to live-timeline history range
        r2 = client.get(
            "/api/playthroughs/save-api/chronicle/chapters/2/events?language=en",
            headers=headers,
        )
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["source"] == "history_range"
        assert [e["summary"] for e in body2["events"]] == ["First contact with Vhel Confederacy"]

        # Timeline & catch-up endpoints
        tl_res = client.get("/api/playthroughs/save-api/timeline", headers=headers)
        assert tl_res.status_code == 200
        assert tl_res.json()["point_count"] == 2

        cu_res = client.get("/api/playthroughs/save-api/catchup?language=en", headers=headers)
        assert cu_res.status_code == 200
        cu_body = cu_res.json()
        assert cu_body["deltas"]["military_power"] == 800
        # Chapter 2 had empty summary -> excerpt is populated from narrative
        assert cu_body["latest_chapter"]["number"] == 2
        assert "Legacy chapter" in cu_body["latest_chapter"]["excerpt"]

        # Unknown save / chapter return 404
        assert client.get("/api/playthroughs/missing/timeline", headers=headers).status_code == 404
        assert client.get("/api/playthroughs/missing/catchup", headers=headers).status_code == 404
        assert (
            client.get(
                "/api/playthroughs/save-api/chronicle/chapters/99/events", headers=headers
            ).status_code
            == 404
        )
    finally:
        db.close()


def test_chronicler_role_adapts_to_authority_and_civics_without_royal_hardcode():
    gen = ChronicleGenerator(db=MagicMock())

    # Include both extractor-emitted (unprefixed) and raw-save (prefixed) representations.
    cases = [
        (
            {
                "is_machine": True,
                "authority": "machine_intelligence",
                "civics": ["machine_terminator"],
            },
            "XT-489",
            "Central Archive Subprocess",
        ),
        (
            {
                "is_machine": True,
                "authority": "machine_intelligence",
                "civics": ["machine_servitor"],
            },
            "Earth Custodianship",
            "Custodian Archive",
        ),
        (
            {
                "is_machine": True,
                "authority": "machine_intelligence",
                "civics": ["machine_assimilator"],
            },
            "Borg Grid",
            "Assimilation Ledger",
        ),
        (
            {"is_machine": True, "authority": "machine_intelligence"},
            "Nexus Core",
            "Archival Subprocess",
        ),
        (
            {"is_hive_mind": True, "authority": "hive_mind", "civics": ["hive_devouring_swarm"]},
            "Voracious Brood",
            "hunger",
        ),
        (
            {"is_hive_mind": True, "authority": "hive_mind"},
            "Mind of Tzynn",
            "Collective Memory",
        ),
        (
            {"authority": "corporate"},
            "Chinorr Combine",
            "Chief Corporate Historian",
        ),
        (
            {"authority": "auth_corporate"},
            "MegaCorp Prefixed",
            "Chief Corporate Historian",
        ),
        (
            {"authority": "oligarchic", "civics": ["fanatic_purifiers"]},
            "Prikki-Ti",
            "High Archivist",
        ),
        (
            {"authority": "democratic"},
            "United Nations of Earth",
            "Chief Archivist",
        ),
        (
            {"authority": "oligarchic"},
            "Commonwealth",
            "State Historian",
        ),
        (
            {"authority": "dictatorial"},
            "Iron Directorate",
            "State Chronicler",
        ),
        (
            {"authority": "imperial"},
            "Star Empire",
            "Imperial Chronicler",
        ),
        (
            {},
            "Mystery Realm",
            "Chief Historian",
        ),
    ]

    for identity, name, expected_phrase in cases:
        role = gen._get_chronicler_role(identity, name)
        assert expected_phrase in role
        assert name in role
        assert "Royal Chronicler" not in role

    # Verify legacy & recap prompts use the dynamic role with extractor-shaped identities
    recap_prompt = gen._build_recap_prompt(
        {
            "briefing": {"identity": {"empire_name": "Chinorr Combine", "authority": "corporate"}},
            "events": [],
        }
    )
    assert "Chief Corporate Historian of Chinorr Combine" in recap_prompt
    assert "Royal Chronicler" not in recap_prompt

    legacy_prompt = gen._build_chronicler_prompt(
        {
            "briefing": {
                "identity": {
                    "empire_name": "XT-489",
                    "is_machine": True,
                    "authority": "machine_intelligence",
                    "civics": ["machine_terminator"],
                }
            },
            "events": [],
            "first_date": "2200.01.01",
            "last_date": "2250.01.01",
        }
    )
    assert "Central Archive Subprocess of XT-489" in legacy_prompt
    assert "Royal Chronicler" not in legacy_prompt


def test_era_ending_min_era_length_prevents_micro_chapters_but_allows_climaxes():
    mock_db = MagicMock()
    mock_db.get_snapshot_range_for_save.return_value = {
        "first_game_date": "2200.01.01",
        "last_game_date": "2260.01.01",
        "first_snapshot_id": 1,
        "last_snapshot_id": 200,
        "snapshot_count": 200,
    }
    gen = ChronicleGenerator(db=mock_db)

    chapters_data = {
        "chapters": [
            {
                "number": 1,
                "end_date": "2240.12.30",
                "end_snapshot_id": 100,
            }
        ]
    }

    # 2240.12.30 -> 2245.01.01 is only 4 years and 1 day: blocked by calendar 5-year guard!
    mock_db.get_events_in_snapshot_range.return_value = [
        {"event_type": "war_ended", "game_date": "2245.01.01", "summary": "Short border skirmish"}
    ]
    should, trigger = gen._should_finalize_chapter(
        save_id="test",
        chapters_data=chapters_data,
        current_date="2248.01.01",
        current_snapshot_id=150,
    )
    assert should is False
    assert trigger is None

    # Full 5 calendar years later (2245.12.30) DOES trigger after cooldown
    mock_db.get_events_in_snapshot_range.return_value = [
        {"event_type": "war_ended", "game_date": "2245.12.30", "summary": "Major conflict ended"}
    ]
    should, trigger = gen._should_finalize_chapter(
        save_id="test",
        chapters_data=chapters_data,
        current_date="2248.01.01",
        current_snapshot_id=160,
    )
    assert should is True
    assert trigger == "war_ended"

    # Galaxy-defining climaxes (crisis_defeated / war_in_heaven_started) override the min era length
    for climax in ("crisis_defeated", "war_in_heaven_started"):
        mock_db.get_events_in_snapshot_range.return_value = [
            {"event_type": climax, "game_date": "2241.06.01", "summary": f"{climax} event"}
        ]
        should, trigger = gen._should_finalize_chapter(
            save_id="test",
            chapters_data=chapters_data,
            current_date="2244.01.01",
            current_snapshot_id=140,
        )
        assert should is True
        assert trigger == climax


def test_catchup_persists_restart_checkpoint_across_reopen_without_end_session(tmp_path: Path):
    db_path = tmp_path / "restart_catchup.db"
    db1 = GameDatabase(db_path)
    try:
        sid = db1.get_or_create_active_session(save_id="save-restart", empire_name="Restart Union")
        db1.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="r1",
            military_power=300,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=12.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db1.insert_snapshot(
            session_id=sid,
            game_date="2250.01.01",
            save_hash="r2",
            military_power=5000,
            colony_count=8,
            wars_count=0,
            energy_net=80.0,
            alloys_net=90.0,
            full_briefing_json=None,
            event_state_json=None,
        )
    finally:
        db1.close()

    # Normal desktop restart reopens persisted DB and reuses the open session
    db2 = GameDatabase(db_path)
    try:
        sid2 = db2.get_or_create_active_session(save_id="save-restart", empire_name="Restart Union")
        db2.insert_snapshot(
            session_id=sid2,
            game_date="2251.01.01",
            save_hash="r3",
            military_power=5400,
            colony_count=9,
            wars_count=1,
            energy_net=75.0,
            alloys_net=95.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        cu = db2.get_campaign_catchup(save_id="save-restart")
        assert cu["comparison_basis"] == "since_previous_session"
        assert cu["from_date"] == "2250.01.01"
        assert cu["to_date"] == "2251.01.01"
        assert cu["deltas"]["military_power"] == 400
        assert cu["deltas"]["colony_count"] == 1
    finally:
        db2.close()


def test_catchup_and_timeline_hardening_rewinds_malformed_json_and_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("STELLARIS_API_TOKEN", "tok")
    db = GameDatabase(tmp_path / "hardening.db")
    try:
        sid1 = db.create_session(save_id="save-rw", empire_name="Branch Empire")
        s_peace = db.insert_snapshot(
            session_id=sid1,
            game_date="2210.01.01",
            save_hash="hash-peace",
            military_power=1000,
            colony_count=2,
            wars_count=0,
            energy_net=20.0,
            alloys_net=15.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s_war = db.insert_snapshot(
            session_id=sid1,
            game_date="2210.01.01",
            save_hash="hash-war",
            military_power=1000,
            colony_count=2,
            wars_count=1,
            energy_net=20.0,
            alloys_net=15.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid1,
            captured_at=1001,
            game_date="2210.01.01",
            events=[
                {
                    "event_type": "war_started",
                    "summary": "Abandoned same-day war",
                    "data": {"from_snapshot_id": s_peace, "to_snapshot_id": s_war},
                }
            ],
        )
        s_future = db.insert_snapshot(
            session_id=sid1,
            game_date="2230.01.01",
            save_hash="hash-2230-old",
            military_power=9000,
            colony_count=10,
            wars_count=2,
            energy_net=50.0,
            alloys_net=60.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        # Insert an event whose data_json is corrupted, relying on typed to_snapshot_id
        db.execute(
            """
            INSERT INTO events (session_id, captured_at, game_date, event_type, summary, data_json, to_snapshot_id)
            VALUES (?, 1005, '2230.01.01', 'war_started', 'Corrupt-JSON abandoned war', '{not-json', ?);
            """,
            (sid1, s_future),
        )
        # Chronicle written on the abandoned 2230 branch + malformed non-dict current_era_cache
        abandoned_chapters = {
            "format_version": 1,
            "chapters": [
                {
                    "number": 1,
                    "title": "Abandoned Future",
                    "start_date": "2210.01.01",
                    "end_date": "2230.01.01",
                    "start_snapshot_id": s_peace,
                    "end_snapshot_id": s_future,
                    "narrative": "Never happened on the reloaded branch.",
                    "summary": "Abandoned summary.",
                }
            ],
            "current_era_start_snapshot_id": s_future,
            "current_era_cache": ["not-a-dict"],
        }
        db.upsert_chronicle_by_save_id(
            save_id="save-rw",
            session_id=sid1,
            chronicle_text="old",
            chapters_json=json.dumps(abandoned_chapters),
            event_count=2,
            snapshot_count=3,
            language="en",
        )
        db.end_session(session_id=sid1)

        # Reload peaceful 2210 save in session 2, then advance to 2230 on new branch
        sid2 = db.create_session(save_id="save-rw", empire_name="Branch Empire")
        db.insert_snapshot(
            session_id=sid2,
            game_date="2210.01.01",
            save_hash="hash-peace",
            military_power=1000,
            colony_count=2,
            wars_count=0,
            energy_net=20.0,
            alloys_net=15.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        # Also verify unpadded vs padded same-day deduplication (2230.1.1 vs 2230.01.01)
        db.insert_snapshot(
            session_id=sid2,
            game_date="2230.1.1",
            save_hash="hash-2230-new-a",
            military_power=4000,
            colony_count=5,
            wars_count=0,
            energy_net=40.0,
            alloys_net=35.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_snapshot(
            session_id=sid2,
            game_date="2230.01.01",
            save_hash="hash-2230-new-b",
            military_power=4200,
            colony_count=5,
            wars_count=0,
            energy_net=42.0,
            alloys_net=36.0,
            full_briefing_json=None,
            event_state_json=None,
        )

        tl = db.get_campaign_timeline(save_id="save-rw")
        # Only 2 unique calendar dates: 2210 and 2230 (2230.1.1 collapsed into 2230.01.01)
        assert len(tl["points"]) == 2
        assert tl["points"][-1]["military_power"] == 4200
        # Neither the same-day abandoned war nor the corrupt-JSON 2230 war appears!
        assert tl["milestones"] == []

        cu = db.get_campaign_catchup(save_id="save-rw")
        # Even though the new branch reached 2230, abandoned-snapshot chapter & non-dict era are omitted!
        assert cu["latest_chapter"] is None
        assert cu["current_era_excerpt"] is None
        assert cu["recent_events"] == []

        # Trashed campaigns remain readable on timeline/catchup (parity with /chronicle)
        db.trash_playthrough("save-rw")
        app = create_app()
        app.state.db = db
        client = TestClient(app)
        headers = {"Authorization": "Bearer tok"}
        assert client.get("/api/playthroughs/save-rw/timeline", headers=headers).status_code == 200
        assert client.get("/api/playthroughs/save-rw/catchup", headers=headers).status_code == 200

        # Undated newest capture surfaces its current telemetry instead of an older dated row
        db.restore_playthrough("save-rw")
        db.insert_snapshot(
            session_id=sid2,
            game_date=None,
            save_hash="hash-undated",
            military_power=4200,
            colony_count=5,
            wars_count=7,
            energy_net=42.0,
            alloys_net=36.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        cu_undated = db.get_campaign_catchup(save_id="save-rw")
        assert cu_undated["latest_snapshot_undated"] is True
        assert cu_undated["current"]["wars_count"] == 7
    finally:
        db.close()


def test_milestone_importance_ranking_and_chapter_events_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("STELLARIS_API_TOKEN", "tok")
    db = GameDatabase(tmp_path / "ranking.db")
    try:
        sid = db.create_session(save_id="save-rk", empire_name="Ranked Empire")
        s1 = db.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="k1",
            military_power=500,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=10.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s2 = db.insert_snapshot(
            session_id=sid,
            game_date="2350.01.01",
            save_hash="k2",
            military_power=80000,
            colony_count=18,
            wars_count=0,
            energy_net=500.0,
            alloys_net=400.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        # Insert 45 tier-3 milestones + 1 tier-1 crisis_defeated milestone + 260 routine events
        batch = [
            {
                "event_type": "ascension_perk_selected",
                "summary": f"Perk {i}",
                "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
            }
            for i in range(45)
        ]
        batch.append(
            {
                "event_type": "crisis_defeated",
                "summary": "Prethoryn Scourge defeated!",
                "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
            }
        )
        for i in range(260):
            batch.append(
                {
                    "event_type": "tech_completed",
                    "summary": f"Routine tech {i}",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
                }
            )
        db.insert_events(session_id=sid, captured_at=5000, game_date="2300.01.01", events=batch)

        tl = db.get_campaign_timeline(save_id="save-rk")
        assert tl["total_milestones"] == 46
        assert tl["milestones_truncated"] is True
        assert len(tl["milestones"]) == 40
        assert any(m["event_type"] == "crisis_defeated" for m in tl["milestones"])

        # Chapter 1: unnumbered legacy chapter (positional #1) with >250 events must retain crisis_defeated
        # Chapter 2: malformed source_event_count object must not raise TypeError
        chapters_data = {
            "format_version": 1,
            "chapters": [
                {
                    "title": "Unnumbered Legacy Era",
                    "start_date": "2200.01.01",
                    "end_date": "2350.01.01",
                    "start_snapshot_id": s1,
                    "end_snapshot_id": s2,
                    "narrative": "Legacy prose.",
                },
                {
                    "number": 2,
                    "title": "Malformed Count",
                    "start_date": "2200.01.01",
                    "end_date": "2350.01.01",
                    "narrative": "Prose.",
                    "source_bundle": {
                        "source_event_count": {"bad": 1},
                        "events": [
                            {
                                "id": 1,
                                "game_date": "2300.01.01",
                                "event_type": "war_ended",
                                "summary": "Peace treaty signed",
                            }
                        ],
                    },
                },
            ],
        }
        db.upsert_chronicle_by_save_id(
            save_id="save-rk",
            session_id=sid,
            chronicle_text="chron",
            chapters_json=json.dumps(chapters_data),
            event_count=306,
            snapshot_count=2,
            language="en",
        )

        app = create_app()
        app.state.db = db
        client = TestClient(app)
        headers = {"Authorization": "Bearer tok"}

        r1 = client.get("/api/playthroughs/save-rk/chronicle/chapters/1/events", headers=headers)
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["source"] == "history_range"
        assert b1["partial_coverage"] is True
        assert len(b1["events"]) == 250
        assert any(e["event_type"] == "crisis_defeated" for e in b1["events"])

        # Mismatched expected_chapter_id returns 409 CHRONICLE_CONFLICT
        conflict = client.get(
            "/api/playthroughs/save-rk/chronicle/chapters/1/events?expected_chapter_id=chapter_wrong",
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "CHRONICLE_CONFLICT"

        # Malformed source_event_count object falls back cleanly
        r2 = client.get("/api/playthroughs/save-rk/chronicle/chapters/2/events", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["total_event_count"] == 1
    finally:
        db.close()


def test_same_date_telemetry_hash_change_and_pre_v14_backfill(tmp_path: Path):
    b1 = _make_briefing(date="2220.01.01", total_population=10)
    b2 = _make_briefing(date="2220.01.01", total_population=25)
    assert compute_save_hash_from_briefing(b1) != compute_save_hash_from_briefing(b2)

    db = GameDatabase(tmp_path / "backfill.db")
    try:
        sid = db.create_session(save_id="save-bf", empire_name="Backfill")
        snap_id = db.insert_snapshot(
            session_id=sid,
            game_date="2220.01.01",
            save_hash="legacy-hash-1",
            military_power=1000,
            colony_count=2,
            wars_count=None,
            energy_net=25.0,
            alloys_net=18.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        inserted, new_id = db.insert_snapshot_if_new(
            session_id=sid,
            game_date="2220.01.01",
            save_hash="new-hash-1",
            legacy_save_hash="legacy-hash-1",
            military_power=1000,
            colony_count=2,
            wars_count=1,
            energy_net=25.0,
            alloys_net=18.0,
            tech_power=300,
            economy_power=500,
            total_pops=40,
            research_total=95.5,
            trade_net=30.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        assert inserted is False
        assert new_id is None
        row = db.get_snapshot_row(snap_id)
        assert row is not None
        assert row["total_pops"] == 40
        assert row["tech_power"] == 300
        assert row["wars_count"] == 1
    finally:
        db.close()


def test_count_pending_chapters_matches_same_day_multi_snapshot_finalizations(tmp_path: Path):
    db = GameDatabase(tmp_path / "pending.db")
    try:
        sid = db.create_session(save_id="save-pend", empire_name="Pending Empire")
        s1 = db.insert_snapshot(
            session_id=sid,
            game_date="2200.01.01",
            save_hash="p1",
            military_power=100,
            colony_count=1,
            wars_count=0,
            energy_net=10.0,
            alloys_net=10.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s2 = db.insert_snapshot(
            session_id=sid,
            game_date="2210.01.01",
            save_hash="p2",
            military_power=500,
            colony_count=2,
            wars_count=0,
            energy_net=10.0,
            alloys_net=10.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s3 = db.insert_snapshot(
            session_id=sid,
            game_date="2210.01.01",
            save_hash="p3",
            military_power=600,
            colony_count=2,
            wars_count=0,
            energy_net=10.0,
            alloys_net=10.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        s4 = db.insert_snapshot(
            session_id=sid,
            game_date="2215.01.01",
            save_hash="p4",
            military_power=700,
            colony_count=3,
            wars_count=0,
            energy_net=10.0,
            alloys_net=10.0,
            full_briefing_json=None,
            event_state_json=None,
        )
        db.insert_events(
            session_id=sid,
            captured_at=100,
            game_date="2210.01.01",
            events=[
                {
                    "event_type": "war_ended",
                    "summary": "War ended",
                    "data": {"from_snapshot_id": s1, "to_snapshot_id": s2},
                },
                {
                    "event_type": "crisis_defeated",
                    "summary": "Crisis defeated",
                    "data": {"from_snapshot_id": s2, "to_snapshot_id": s3},
                },
            ],
        )
        gen = ChronicleGenerator(db=db)
        pending = gen._count_pending_chapters(
            save_id="save-pend",
            chapters_data={"chapters": []},
            current_date="2215.01.01",
            current_snapshot_id=s4,
        )
        assert pending == 2
    finally:
        db.close()
