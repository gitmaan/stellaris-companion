"""Tests for Rust parser streaming/contains_kv, history event retry, MCP boundaries,
custom game_phase thresholds, neutral vs hostile chokepoints, and wheel packaging."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from backend.core.database import GameDatabase
from backend.core.history import record_snapshot_from_briefing
from backend.mcp.context import McpContextError, StellarisMcpContext
from stellaris_companion.rust_bridge import RustSession
from stellaris_companion.rust_bridge import session as rust_session
from stellaris_save_extractor import SaveExtractor
from stellaris_save_extractor.briefing import _compute_game_phase


def _make_sav(path: Path, gamestate: str, meta: str = 'name="Test"\ndate="2260.01.01"\n') -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta", meta)
        zf.writestr("gamestate", gamestate)
    return path


def _briefing(
    *,
    date: str,
    colonies: int = 1,
    military_power: int = 500,
    wars: list[dict] | None = None,
) -> dict:
    return {
        "meta": {
            "empire_name": "United Earth",
            "date": date,
            "version": "4.4.6",
            "campaign_id": "camp-integrity",
            "player_id": 0,
        },
        "identity": {"empire_name": "United Earth", "ethics": ["ethic_egalitarian"]},
        "military": {"military_power": military_power, "military_fleets": 1},
        "economy": {"net_monthly": {"energy": 20.0, "alloys": 10.0}},
        "territory": {"colonies": {"total_count": colonies}},
        "technology": {"completed_count": 5},
        "diplomacy": {"relations": []},
        "history": {
            "wars": {
                "count": len(wars or []),
                "by_id": {str(w["id"]): str(w["name"]) for w in (wars or [])},
                "names": [str(w["name"]) for w in (wars or [])],
            }
        },
    }


def test_rust_session_stream_escapes_keys_and_contains_kv_repeated_arrays(tmp_path: Path) -> None:
    gamestate = (
        'name="United Earth"\n'
        'date="2260.01.01"\n'
        "custom_section={\n"
        '\t"alpha\\"quote\\\\slash"={\n'
        "\t\tvalue=42\n"
        "\t}\n"
        "\titem_repeat={\n"
        '\t\tmodifier="mod_one"\n'
        '\t\tmodifier="mod_two"\n'
        "\t}\n"
        "}\n"
    )
    sav = _make_sav(tmp_path / "special_keys.sav", gamestate)
    with RustSession(sav) as sess:
        streamed_single = list(sess.iter_section("custom_section", batch_size=1))
        streamed_batched = list(sess.iter_section("custom_section", batch_size=2))
        assert [k for k, _ in streamed_single] == [k for k, _ in streamed_batched]
        assert any('"' in k for k, _ in streamed_single)

        kv_res = sess.contains_kv(
            [
                ("modifier", "mod_two"),
                ("modifier", "mod_missing"),
            ]
        )
        assert kv_res["matches"]["modifier=mod_two"] is True
        assert kv_res["matches"]["modifier=mod_missing"] is False

        extracted = sess.extract_sections(["custom_section"])
        assert "custom_section" in extracted
        assert extracted["custom_section"]["item_repeat"]["modifier"] == ["mod_one", "mod_two"]


def test_history_events_pending_retries_on_deduped_and_next_ingest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = GameDatabase(tmp_path / "retry.db")
    try:
        assert db.get_schema_version() >= 14
        save_path = tmp_path / "autosave.sav"

        # Baseline snapshot 1
        ins1, snap1, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="hash-1",
            briefing=_briefing(date="2200.01.01", colonies=1),
        )
        assert ins1 and snap1 is not None and sid is not None

        # Inject transient failure during snapshot 2 event recording
        orig = db.record_events_for_new_snapshot
        calls = {"count": 0}

        def flaky_record(**kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("transient event failure")
            return orig(**kwargs)

        monkeypatch.setattr(db, "record_events_for_new_snapshot", flaky_record)

        war_briefing = _briefing(
            date="2205.01.01",
            colonies=2,
            wars=[{"id": "1", "name": "War of Independence", "our_side": "attacker"}],
        )
        ins2, snap2, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="hash-2",
            briefing=war_briefing,
        )
        assert ins2 and snap2 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 1
        assert db.get_recent_events(session_id=sid, limit=20) == []

        # Re-ingesting the same save (deduplicated) retries and recovers snapshot 2's events
        ins2_dup, snap2_dup, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="hash-2",
            briefing=war_briefing,
        )
        assert ins2_dup is False and snap2_dup is None
        assert db.get_snapshot_row(snap2)["events_pending"] == 0
        recovered = db.get_recent_events(session_id=sid, limit=20)
        event_types = {e["event_type"] for e in recovered}
        assert "colony_count_change" in event_types
        assert "war_started" in event_types

        # Another ingest does not duplicate already-recovered events
        before_count = len(recovered)
        record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="hash-2",
            briefing=war_briefing,
        )
        assert len(db.get_recent_events(session_id=sid, limit=20)) == before_count
    finally:
        db.close()


def test_history_events_pending_clears_superseded_snapshot_on_rewind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = GameDatabase(tmp_path / "rewind.db")
    try:
        save_path = tmp_path / "autosave.sav"
        _, _, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(date="2200.01.01", colonies=1),
        )
        orig = db.record_events_for_new_snapshot
        fail_once = {"flag": True}

        def fail_first(**kwargs):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("boom")
            return orig(**kwargs)

        monkeypatch.setattr(db, "record_events_for_new_snapshot", fail_first)

        # Snapshot 2 at 2210 fails event recording
        _, snap2, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h2",
            briefing=_briefing(date="2210.01.01", colonies=3),
        )
        assert snap2 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 1

        # Rewind to 2205 supersedes snapshot 2 -> pending flag cleared, no events from 2210
        _, snap3, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h3",
            briefing=_briefing(date="2205.01.01", colonies=2),
        )
        assert snap3 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 0
        events = db.get_recent_events(session_id=sid, limit=20)
        assert all(e["game_date"] != "2210.01.01" for e in events)
        assert any(e["game_date"] == "2205.01.01" for e in events)
    finally:
        db.close()


def test_mcp_recent_events_notable_prefilter_and_latest_session_truncation(tmp_path: Path) -> None:
    db = GameDatabase(tmp_path / "mcp_events.db")
    try:
        save_path = tmp_path / "autosave.sav"
        _, snap1, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(date="2200.01.01"),
        )
        assert sid is not None and snap1 is not None

        # Insert 2 older notable events followed by 8 routine events
        db.insert_events(
            session_id=sid,
            captured_at=100,
            game_date="2201.01.01",
            events=[
                {
                    "event_type": "war_started",
                    "summary": "War 1",
                    "data": {"to_snapshot_id": snap1},
                },
                {
                    "event_type": "war_ended",
                    "summary": "War 1 Ended",
                    "data": {"to_snapshot_id": snap1},
                },
            ],
        )
        routine = [
            {
                "event_type": "leader_hired",
                "summary": f"Leader {i}",
                "data": {"to_snapshot_id": snap1},
            }
            for i in range(8)
        ]
        db.insert_events(
            session_id=sid,
            captured_at=200,
            game_date="2202.01.01",
            events=routine,
        )

        ctx = StellarisMcpContext(db=db)
        notable = ctx.get_recent_events(limit=5, notable_only=True)
        assert [e["event_type"] for e in notable["events"]] == ["War Ended", "War Started"]

        source = ctx.get_chronicle_source_material(scope="latest_session", max_events=3)
        assert source["truncated"] is True
        assert len(source["events"]) == 3
        assert source["source_boundary"]["snapshot_id"] == snap1
        assert source["event_range"]["end_snapshot_id"] == snap1
    finally:
        db.close()


def test_mcp_create_chapter_pins_source_boundary_and_rejects_rewound_snapshot(
    tmp_path: Path,
) -> None:
    db = GameDatabase(tmp_path / "mcp_boundary.db")
    try:
        save_path = tmp_path / "autosave.sav"
        _, snap1, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(date="2200.01.01", colonies=1),
        )
        _, snap2, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h2",
            briefing=_briefing(date="2220.01.01", colonies=2),
        )
        assert snap1 is not None and snap2 is not None and sid is not None

        ctx = StellarisMcpContext(db=db)
        source = ctx.get_chronicle_source_material(scope="current_era")
        assert source["source_boundary"] == {
            "snapshot_id": snap2,
            "game_date": "2220.01.01",
            "events_pending": False,
        }

        # A concurrent autosave arrives while the external model is drafting the chapter
        _, snap3, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h3",
            briefing=_briefing(date="2230.01.01", colonies=3),
        )
        assert snap3 is not None

        # Even if caller omits end_snapshot_id/end_date, chapter stays pinned to snap2!
        created = ctx.create_chronicle_chapter(
            campaign_ref=source["campaign_ref"],
            expected_revision=source["chronicle_revision"],
            title="The First Frontier",
            narrative="Our first colonies took root across nearby stars.",
        )
        assert created["chapter"]["end_date"] == "2220.01.01"
        assert created["source_boundary"] == {"snapshot_id": snap2, "game_date": "2220.01.01"}
        cached_row = db.get_chronicle_by_save_id(db.get_save_id_for_session(sid), language="en")
        chapters_data = json.loads(cached_row["chapters_json"])
        assert chapters_data["chapters"][0]["end_snapshot_id"] == snap2
        assert chapters_data["current_era_start_snapshot_id"] == snap2

        # Next source read includes snap3's events instead of having swallowed them
        next_source = ctx.get_chronicle_source_material(scope="current_era")
        assert any(e["game_date"] == "2230.01.01" for e in next_source["events"])

        # Passing end_date that mismatches end_snapshot_id (either future or earlier) fails
        with pytest.raises(McpContextError, match="does not match end_snapshot_id"):
            ctx.create_chronicle_chapter(
                campaign_ref=next_source["campaign_ref"],
                expected_revision=next_source["chronicle_revision"],
                title="Bad Date",
                narrative="Invalid date beyond snapshot.",
                end_snapshot_id=snap2,
                end_date="2235.01.01",
            )
        with pytest.raises(McpContextError, match="does not match end_snapshot_id"):
            ctx.create_chronicle_chapter(
                campaign_ref=next_source["campaign_ref"],
                expected_revision=next_source["chronicle_revision"],
                title="Earlier Date",
                narrative="Invalid earlier date hiding events.",
                end_snapshot_id=snap3,
                end_date="2225.01.01",
            )

        # Rewind supersedes snap3 -> attempting to commit against snap3 fails
        _, snap4, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h4",
            briefing=_briefing(date="2225.01.01", colonies=2),
        )
        assert snap4 is not None
        with pytest.raises(McpContextError, match="rewound|live campaign timeline"):
            ctx.create_chronicle_chapter(
                campaign_ref=next_source["campaign_ref"],
                expected_revision=next_source["chronicle_revision"],
                title="Rewound Chapter",
                narrative="Should be rejected.",
                end_snapshot_id=snap3,
            )

        # Rewind also blocks date-only writes based on the pre-rewind source read
        with pytest.raises(McpContextError, match="rewound|changed"):
            ctx.create_chronicle_chapter(
                campaign_ref=next_source["campaign_ref"],
                expected_revision=next_source["chronicle_revision"],
                title="Pre-rewind Date Write",
                narrative="Should be rejected until fresh source read.",
                end_date="2225.01.01",
            )

        # After a fresh source read, passing end_date without end_snapshot_id pins
        # end_snapshot_id to snapshot <= end_date even if a newer autosave arrives
        _, snap5, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h5",
            briefing=_briefing(date="2235.01.01", colonies=4),
        )
        assert snap5 is not None
        fresh_source = ctx.get_chronicle_source_material(scope="current_era")
        created_by_date = ctx.create_chronicle_chapter(
            campaign_ref=fresh_source["campaign_ref"],
            expected_revision=fresh_source["chronicle_revision"],
            title="The Quiet Consolidation",
            narrative="Borders held steady through 2225.",
            end_date="2225.01.01",
        )
        assert created_by_date["chapter"]["number"] == 2
        updated_cache = json.loads(
            db.get_chronicle_by_save_id(db.get_save_id_for_session(sid), language="en")[
                "chapters_json"
            ]
        )
        assert updated_cache["chapters"][1]["end_snapshot_id"] == snap4
        assert updated_cache["current_era_start_snapshot_id"] == snap4
    finally:
        db.close()


def test_custom_galaxy_game_phase_thresholds(tmp_path: Path) -> None:
    assert _compute_game_phase(2225) == "early"
    assert _compute_game_phase(2230) == "mid_early"
    assert _compute_game_phase(2300) == "mid_late"
    assert _compute_game_phase(2350) == "late"
    assert _compute_game_phase(2400) == "endgame"

    # Custom early midgame/endgame settings: mid=2250, end=2300
    assert _compute_game_phase(2210, mid_game_year=2250, end_game_year=2300) == "early"
    assert _compute_game_phase(2220, mid_game_year=2250, end_game_year=2300) == "mid_early"
    assert _compute_game_phase(2260, mid_game_year=2250, end_game_year=2300) == "mid_late"
    assert _compute_game_phase(2280, mid_game_year=2250, end_game_year=2300) == "late"
    assert _compute_game_phase(2300, mid_game_year=2250, end_game_year=2300) == "endgame"

    gamestate = (
        'name="Fast Galaxy"\n'
        'date="2260.01.01"\n'
        "galaxy={\n"
        '\tname="fast-uuid"\n'
        "\tmid_game_start=50\n"
        "\tend_game_start=100\n"
        "}\n"
    )
    sav = _make_sav(tmp_path / "fast_galaxy.sav", gamestate)
    with rust_session(sav):
        ext = SaveExtractor(sav)
        sit = ext._build_situation_from_data(
            meta={"date": "2260.01.01"},
            wars={"count": 0, "player_at_war": False, "wars": []},
            diplomacy={"relation_count": 0, "allies": [], "rivals": []},
            resources={"net_monthly": {}},
            crisis={"crisis_active": False},
            fallen={"total_count": 0},
        )
        assert sit["game_phase"] == "mid_late"
        assert sit["mid_game_year"] == 2250
        assert sit["end_game_year"] == 2300


def test_geography_separates_contacted_neutral_from_hostile_chokepoints(tmp_path: Path) -> None:
    gamestate = (
        'name="United Earth"\n'
        'date="2240.01.01"\n'
        'player={\n\t{\n\t\tname="Tester"\n\t\tcountry=0\n\t}\n}\n'
        "country={\n"
        "\t0={\n"
        '\t\tname={ key="United Earth" literal=yes }\n'
        "\t\tfleets_manager={ owned_fleets={ { fleet=100 } } }\n"
        "\t\trelations_manager={\n"
        "\t\t\trelation={ owner=0 country=1 communications=yes alliance=yes }\n"
        "\t\t\trelation={ owner=0 country=2 communications=yes }\n"
        "\t\t\trelation={ owner=0 country=3 communications=yes is_rival=yes }\n"
        "\t\t\trelation={ owner=0 country=4 contact=yes }\n"
        "\t\t\trelation={ owner=0 country=5 communications=yes }\n"
        "\t\t}\n"
        "\t}\n"
        '\t1={ name={ key="Allied League" literal=yes } fleets_manager={ owned_fleets={ { fleet=101 } } } }\n'
        '\t2={ name={ key="Peaceful Traders" literal=yes } fleets_manager={ owned_fleets={ { fleet=102 } } } }\n'
        '\t3={ name={ key="Rival Dominion" literal=yes } fleets_manager={ owned_fleets={ { fleet=103 } } } }\n'
        '\t4={ name={ key="Hidden Empire" literal=yes } fleets_manager={ owned_fleets={ { fleet=104 } } } }\n'
        '\t5={ name={ key="War Foe" literal=yes } fleets_manager={ owned_fleets={ { fleet=105 } } } }\n'
        "}\n"
        "ships={\n"
        "\t1000={ fleet=100 }\n"
        "\t1001={ fleet=101 }\n"
        "\t1002={ fleet=102 }\n"
        "\t1003={ fleet=103 }\n"
        "\t1004={ fleet=104 }\n"
        "\t1005={ fleet=105 }\n"
        "}\n"
        "starbase_mgr={\n"
        "\tstarbases={\n"
        "\t\t10={ owner=0 system=10 station=1000 }\n"
        "\t\t11={ owner=1 system=11 station=1001 }\n"
        "\t\t12={ owner=2 system=12 station=1002 }\n"
        "\t\t13={ owner=3 system=13 station=1003 }\n"
        "\t\t14={ owner=4 system=14 station=1004 }\n"
        "\t\t15={ owner=5 system=15 station=1005 }\n"
        "\t}\n"
        "}\n"
        "galactic_object={\n"
        '\t10={ name={ key="Sol" literal=yes } starbases={ 10 } coordinate={ x=0 y=0 } '
        "hyperlane={ { to=11 } { to=12 } { to=13 } { to=14 } { to=15 } } }\n"
        '\t11={ name={ key="AllySys" literal=yes } starbases={ 11 } coordinate={ x=10 y=0 } hyperlane={ { to=10 } } }\n'
        '\t12={ name={ key="NeutralSys" literal=yes } starbases={ 12 } coordinate={ x=0 y=10 } hyperlane={ { to=10 } } }\n'
        '\t13={ name={ key="RivalSys" literal=yes } starbases={ 13 } coordinate={ x=-10 y=0 } hyperlane={ { to=10 } } }\n'
        '\t14={ name={ key="MysterySys" literal=yes } starbases={ 14 } coordinate={ x=0 y=-10 } hyperlane={ { to=10 } } }\n'
        '\t15={ name={ key="WarSys" literal=yes } starbases={ 15 } coordinate={ x=-10 y=-10 } hyperlane={ { to=10 } } }\n'
        "}\n"
        "agreements={}\n"
        "war={\n"
        "\t1={ attackers={ { country=0 } } defenders={ { country=5 } } }\n"
        "}\n"
    )
    sav = _make_sav(tmp_path / "geo_roles.sav", gamestate)
    with rust_session(sav):
        ext = SaveExtractor(sav)
        geo = ext.get_strategic_geography()

    by_id = {n["empire_id"]: n for n in geo["border_neighbors"]}
    assert by_id[1]["relationship"] == "friendly"
    assert by_id[2]["relationship"] == "neutral"
    assert by_id[3]["relationship"] == "hostile"
    assert by_id[4]["relationship"] == "uncontacted"
    assert by_id[5]["relationship"] == "hostile"
    assert by_id[4]["empire_name"] == "Unknown Empire"

    [choke] = geo["chokepoints"]
    assert choke["allied_neighbors"] == ["Allied League"]
    assert choke["neutral_neighbors"] == ["Peaceful Traders"]
    assert set(choke["hostile_neighbors"]) == {"Rival Dominion", "War Foe"}
    assert set(choke["enemy_neighbors"]) == {"Rival Dominion", "War Foe", "Unknown Empire"}
    assert "Peaceful Traders" not in choke["enemy_neighbors"]
    assert "Hidden Empire" not in json.dumps(geo)


def test_pyproject_packages_patches_data() -> None:
    tomllib = pytest.importorskip("tomllib")
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    cfg = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    find_cfg = cfg["tool"]["setuptools"]["packages"]["find"]
    assert "patches*" in find_cfg["include"]
    assert "patches.audits*" in find_cfg["exclude"]
    pkg_data = cfg["tool"]["setuptools"]["package-data"]
    assert "*.md" in pkg_data["patches"]
    assert "*.json" in pkg_data["patches"]
    assert "*.md" in pkg_data["patches.snapshots"]


def test_schema_v13_to_v14_migration_preserves_existing_snapshots(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "upgrade_v14.db"
    db = GameDatabase(db_path)
    try:
        assert db.get_schema_version() == 14
        _, snap1, _ = record_snapshot_from_briefing(
            db=db,
            save_path=tmp_path / "autosave.sav",
            save_hash="h1",
            briefing=_briefing(date="2200.01.01"),
        )
        assert snap1 is not None
    finally:
        db.close()

    # Downgrade DB to v13 by removing events_pending column & index
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP INDEX IF EXISTS idx_snapshots_session_events_pending;")
        conn.execute("ALTER TABLE snapshots DROP COLUMN events_pending;")
        conn.execute("UPDATE schema_version SET version = 13;")
        conn.execute("PRAGMA user_version = 13;")
        conn.commit()
    finally:
        conn.close()

    upgraded = GameDatabase(db_path)
    try:
        assert upgraded.get_schema_version() == 14
        row = upgraded.get_snapshot_row(snap1)
        assert row is not None
        assert row["events_pending"] == 0
    finally:
        upgraded.close()


def test_history_events_pending_blocks_dependent_snapshot_and_bounds_deterministic_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.history import MAX_EVENT_RETRY_ATTEMPTS

    db = GameDatabase(tmp_path / "order_and_cap.db")
    try:
        save_path = tmp_path / "autosave.sav"
        # Snapshot 1: active war
        _, _, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(
                date="2200.01.01",
                wars=[{"id": "7", "name": "Frontier Clash"}],
            ),
        )
        assert sid is not None

        orig = db.record_events_for_new_snapshot
        fail_remaining = {"n": 2}

        def fail_twice(**kwargs):
            if fail_remaining["n"] > 0:
                fail_remaining["n"] -= 1
                raise RuntimeError("transient db error")
            return orig(**kwargs)

        monkeypatch.setattr(db, "record_events_for_new_snapshot", fail_twice)

        # Snapshot 2: wars unread (requires carry_unread_history), fails attempt #1
        b2 = _briefing(date="2205.01.01", wars=[])
        b2["history"] = {"unread": ["wars"]}
        _, snap2, _ = record_snapshot_from_briefing(
            db=db, save_path=save_path, save_hash="h2", briefing=b2
        )
        assert snap2 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 1

        # Snapshot 3: war ended; snap2 fails attempt #2, so snap3 MUST defer rather than drop war_ended
        b3 = _briefing(date="2210.01.01", wars=[])
        _, snap3, _ = record_snapshot_from_briefing(
            db=db, save_path=save_path, save_hash="h3", briefing=b3
        )
        assert snap3 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 2
        assert db.get_snapshot_row(snap3)["events_pending"] == 1

        # Next ingest recovers snap2 (carrying unread war state) AND snap3 (emitting war_ended!)
        record_snapshot_from_briefing(db=db, save_path=save_path, save_hash="h3", briefing=b3)
        assert db.get_snapshot_row(snap2)["events_pending"] == 0
        assert db.get_snapshot_row(snap3)["events_pending"] == 0
        types = {e["event_type"] for e in db.get_recent_events(session_id=sid, limit=20)}
        assert "war_ended" in types

        # Deterministic failure caps retries at MAX_EVENT_RETRY_ATTEMPTS
        calls = {"count": 0}

        def always_fail(**kwargs):
            calls["count"] += 1
            raise RuntimeError("permanent bug")

        monkeypatch.setattr(db, "record_events_for_new_snapshot", always_fail)
        _, snap4, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h4",
            briefing=_briefing(date="2215.01.01", colonies=5),
        )
        assert snap4 is not None
        for _ in range(MAX_EVENT_RETRY_ATTEMPTS + 3):
            record_snapshot_from_briefing(
                db=db,
                save_path=save_path,
                save_hash="h4",
                briefing=_briefing(date="2215.01.01", colonies=5),
            )
        assert calls["count"] == MAX_EVENT_RETRY_ATTEMPTS
        assert db.get_snapshot_row(snap4)["events_pending"] == MAX_EVENT_RETRY_ATTEMPTS
    finally:
        db.close()


def test_history_events_pending_recovers_after_session_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = GameDatabase(tmp_path / "ended_session.db")
    try:
        save_path = tmp_path / "autosave.sav"
        _, _, sid1 = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(date="2200.01.01", colonies=1),
        )
        assert sid1 is not None

        orig = db.record_events_for_new_snapshot
        fail_once = {"flag": True}

        def flaky(**kwargs):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("transient")
            return orig(**kwargs)

        monkeypatch.setattr(db, "record_events_for_new_snapshot", flaky)
        _, snap2, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h2",
            briefing=_briefing(date="2205.01.01", colonies=3),
        )
        assert snap2 is not None
        assert db.get_snapshot_row(snap2)["events_pending"] == 1

        # End session 1, then ingest under a brand-new session for the same campaign
        db.end_session(session_id=sid1)
        _, snap3, sid2 = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h3",
            briefing=_briefing(date="2210.01.01", colonies=4),
        )
        assert snap3 is not None and sid2 != sid1
        assert db.get_snapshot_row(snap2)["events_pending"] == 0
        old_session_events = db.get_recent_events(session_id=sid1, limit=20)
        assert any(e["event_type"] == "colony_count_change" for e in old_session_events)
    finally:
        db.close()


def test_mcp_overlapping_drafts_pending_events_rewind_and_date_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = GameDatabase(tmp_path / "mcp_hardening.db")
    try:
        save_path = tmp_path / "autosave.sav"
        _, snap1, sid = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h1",
            briefing=_briefing(date="2200.01.01", colonies=1),
        )
        _, snap2, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h2",
            briefing=_briefing(date="2210.01.01", colonies=2),
        )
        assert snap1 is not None and snap2 is not None and sid is not None
        save_id = db.get_save_id_for_session(sid)

        # Undated snapshot is NOT valid on the live dated timeline
        undated_id = db.insert_snapshot(
            session_id=sid,
            game_date=None,
            save_hash="undated",
            military_power=100,
            colony_count=1,
            wars_count=0,
            energy_net=0.0,
            alloys_net=0.0,
            full_briefing_json=None,
            event_state_json="{}",
        )
        assert db.get_live_snapshot_by_id(save_id=save_id, snapshot_id=undated_id) is None

        ctx = StellarisMcpContext(db=db)
        # Read draft 1 at snap2, then autosave snap3 arrives, then read draft 2 at snap3
        draft1 = ctx.get_chronicle_source_material(scope="current_era")
        _, snap3, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h3",
            briefing=_briefing(date="2220.01.01", colonies=3),
        )
        assert snap3 is not None
        _draft2 = ctx.get_chronicle_source_material(scope="current_era")

        # Draft 1 passes its own explicit end_snapshot_id=snap2 -> saves against snap2, not snap3!
        saved_era = ctx.save_chronicle_current_era(
            campaign_ref=draft1["campaign_ref"],
            expected_revision=draft1["chronicle_revision"],
            narrative="Early frontier era.",
            end_snapshot_id=draft1["source_boundary"]["snapshot_id"],
        )
        assert saved_era["source_boundary"]["snapshot_id"] == snap2
        cached = json.loads(db.get_chronicle_by_save_id(save_id, language="en")["chapters_json"])
        assert cached["current_era_cache"]["last_snapshot_id"] == snap2

        # Future end_date beyond latest live snapshot is rejected
        fresh = ctx.get_chronicle_source_material(scope="current_era")
        with pytest.raises(McpContextError, match="exceeds the latest live snapshot"):
            ctx.create_chronicle_chapter(
                campaign_ref=fresh["campaign_ref"],
                expected_revision=fresh["chronicle_revision"],
                title="Far Future",
                narrative="Time travel.",
                end_date="2999.01.01",
            )

        # Pending events on a snapshot block saving until recovered, and newly recovered events
        # invalidate the earlier source read watermark
        orig = db.record_events_for_new_snapshot
        fail_once = {"flag": True}

        def fail_once_fn(**kwargs):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("transient")
            return orig(**kwargs)

        monkeypatch.setattr(db, "record_events_for_new_snapshot", fail_once_fn)
        b4 = _briefing(date="2225.01.01", colonies=4)
        _, snap4, _ = record_snapshot_from_briefing(
            db=db, save_path=save_path, save_hash="h4", briefing=b4
        )
        assert snap4 is not None
        pending_src = ctx.get_chronicle_source_material(scope="current_era")
        assert pending_src["source_boundary"]["events_pending"] is True

        # Saving while still pending fails
        with pytest.raises(McpContextError, match="still recovering"):
            ctx.create_chronicle_chapter(
                campaign_ref=pending_src["campaign_ref"],
                expected_revision=pending_src["chronicle_revision"],
                title="Incomplete",
                narrative="Missing events.",
                end_snapshot_id=snap4,
            )

        # Recover snap4's events -> trying to save the pre-recovery draft fails on watermark mismatch
        record_snapshot_from_briefing(db=db, save_path=save_path, save_hash="h4", briefing=b4)
        with pytest.raises(McpContextError, match="New history events were recovered"):
            ctx.create_chronicle_chapter(
                campaign_ref=pending_src["campaign_ref"],
                expected_revision=pending_src["chronicle_revision"],
                title="Stale Draft",
                narrative="Prepared before recovery.",
                end_snapshot_id=snap4,
            )

        # Finalize chapter through snap4 (2225), then rewind to 2215 -> default chapter rejected!
        post_recovery = ctx.get_chronicle_source_material(scope="current_era")
        ctx.create_chronicle_chapter(
            campaign_ref=post_recovery["campaign_ref"],
            expected_revision=post_recovery["chronicle_revision"],
            title="Chapter One",
            narrative="Up through 2225.",
            end_snapshot_id=snap4,
        )
        _, snap5, _ = record_snapshot_from_briefing(
            db=db,
            save_path=save_path,
            save_hash="h5",
            briefing=_briefing(date="2215.01.01", colonies=2),
        )
        assert snap5 is not None
        rewound_src = ctx.get_chronicle_source_material(scope="current_era")
        with pytest.raises(McpContextError, match="no longer on the live"):
            ctx.create_chronicle_chapter(
                campaign_ref=rewound_src["campaign_ref"],
                expected_revision=rewound_src["chronicle_revision"],
                title="Backwards Chapter",
                narrative="Should never be created.",
            )
    finally:
        db.close()


def test_geography_war_overrides_subject_and_detects_incoming_rival(tmp_path: Path) -> None:
    gamestate = (
        'name="United Earth"\n'
        'date="2250.01.01"\n'
        'player={\n\t{\n\t\tname="Tester"\n\t\tcountry=0\n\t}\n}\n'
        "country={\n"
        "\t0={\n"
        '\t\tname={ key="United Earth" literal=yes }\n'
        "\t\tfleets_manager={ owned_fleets={ { fleet=100 } } }\n"
        "\t\trelations_manager={\n"
        "\t\t\trelation={ owner=0 country=1 communications=yes }\n"
        "\t\t\trelation={ owner=0 country=2 communications=yes }\n"
        "\t\t}\n"
        "\t}\n"
        "\t1={\n"
        '\t\tname={ key="Rebellious Vassal" literal=yes }\n'
        "\t\tfleets_manager={ owned_fleets={ { fleet=101 } } }\n"
        "\t}\n"
        "\t2={\n"
        '\t\tname={ key="One-Sided Rival" literal=yes }\n'
        "\t\tfleets_manager={ owned_fleets={ { fleet=102 } } }\n"
        "\t\trelations_manager={ relation={ owner=2 country=0 is_rival=yes } }\n"
        "\t}\n"
        "}\n"
        "ships={ 1000={ fleet=100 } 1001={ fleet=101 } 1002={ fleet=102 } }\n"
        "starbase_mgr={ starbases={ "
        "10={ owner=0 system=10 station=1000 } "
        "11={ owner=1 system=11 station=1001 } "
        "12={ owner=2 system=12 station=1002 } "
        "} }\n"
        "galactic_object={\n"
        '\t10={ name={ key="Sol" literal=yes } starbases={ 10 } coordinate={ x=0 y=0 } hyperlane={ { to=11 } { to=12 } } }\n'
        '\t11={ name={ key="VassalSys" literal=yes } starbases={ 11 } coordinate={ x=10 y=0 } hyperlane={ { to=10 } } }\n'
        '\t12={ name={ key="RivalSys" literal=yes } starbases={ 12 } coordinate={ x=-10 y=0 } hyperlane={ { to=10 } } }\n'
        "}\n"
        "agreements={ agreements={ 1={ owner=0 target=1 } } }\n"
        "war={ 1={ attackers={ { country=1 } } defenders={ { country=0 } } } }\n"
    )
    sav = _make_sav(tmp_path / "rebel_and_rival.sav", gamestate)
    with rust_session(sav):
        ext = SaveExtractor(sav)
        geo = ext.get_strategic_geography()

    by_id = {n["empire_id"]: n for n in geo["border_neighbors"]}
    assert by_id[1]["relationship"] == "hostile"
    assert by_id[1]["is_friendly"] is False
    assert by_id[2]["relationship"] == "hostile"
    [choke] = geo["chokepoints"]
    assert set(choke["hostile_neighbors"]) == {"Rebellious Vassal", "One-Sided Rival"}


def test_custom_galaxy_phase_not_poisoned_before_session_starts(tmp_path: Path) -> None:
    gamestate = (
        'name="Fast Galaxy"\n'
        'date="2260.01.01"\n'
        "galaxy={\n"
        '\tname="fast-uuid"\n'
        "\tmid_game_start=50\n"
        "\tend_game_start=100\n"
        "}\n"
    )
    sav = _make_sav(tmp_path / "no_poison.sav", gamestate)
    ext = SaveExtractor(sav)
    # Read with no active session: falls back to default (2300, 2400) without caching
    assert ext._get_galaxy_phase_years() == (2300, 2400)

    # Opening a session afterwards reads the real custom thresholds cleanly
    with rust_session(sav):
        assert ext._get_galaxy_phase_years() == (2250, 2300)
        ext.release_gamestate()
        assert ext._get_galaxy_phase_years() == (2250, 2300)
