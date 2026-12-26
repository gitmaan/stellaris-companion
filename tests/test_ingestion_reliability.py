"""Campaign and persistence regressions using real state and SQLite, without an LLM."""

import io
import json
import os
import queue
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import backend.api.server as server
import backend.core.ingestion as ingestion_module
import backend.core.ingestion_worker as ingestion_worker
import stellaris_save_extractor.base as extractor_module
from backend.core.companion import Companion
from backend.core.database import GameDatabase
from backend.core.ingestion import IngestionManager
from backend.core.ingestion_worker import file_identity
from stellaris_companion.save_loader import open_save


@pytest.fixture
def campaign_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv(server.ENV_API_TOKEN, "test-token")
    db = GameDatabase(tmp_path / "history.db")
    companion = Companion(save_path=None, auto_precompute=False)
    manager = IngestionManager(companion=companion, db=db)

    def ingest(campaign, date="2200.01.01", target=manager):
        path = tmp_path / f"{campaign}-{date}.sav"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("meta", f'name="Same Empire"\ndate="{date}"')
        meta = {"campaign_id": campaign, "player_id": 0, "empire_name": "Same Empire", "date": date}
        briefing = {"meta": meta, "identity": {"name": "Same Empire"}, "situation": {"date": date}}
        payload = {
            "meta": meta,
            "briefing_json": json.dumps(briefing),
            "game_date": date,
            "identity": briefing["identity"],
            "situation": briefing["situation"],
            "save_hash": f"{campaign}-{date}",
        }
        target.notify_save(path)
        # Run exactly one iteration of the real coordinator; no lingering daemon threads.
        with (
            patch.object(target, "_wait_for_stable_save", return_value=True),
            patch.object(target, "_run_worker_tier", return_value=payload),
            patch.object(target._wakeup, "wait", side_effect=[True, StopIteration]),
            pytest.raises(StopIteration),
        ):
            target._run()
        return target.get_health_payload()["save_id"]

    app = server.create_app()
    app.state.companion = companion
    app.state.ingestion = manager
    app.state.db = db
    with TestClient(app) as client:
        yield db, companion, manager, ingest, client
    db.close()


def test_campaign_instructions_survive_switches_autosaves_and_restart(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    headers = {"Authorization": "Bearer test-token"}
    a_id = ingest("A")
    assert client.post(
        "/api/session-advisor-custom", headers=headers, json={"custom_instructions": "A_ONLY_STYLE"}
    ).json()["persisted"]
    b_id = ingest("B")
    assert a_id != b_id
    assert companion.custom_instructions is None
    assert client.post(
        "/api/session-advisor-custom", headers=headers, json={"custom_instructions": "B_ONLY_STYLE"}
    ).json()["persisted"]
    assert ingest("B", "2201.01.01") == b_id
    assert companion.custom_instructions == "B_ONLY_STYLE"
    assert ingest("A") == a_id
    assert companion.custom_instructions == "A_ONLY_STYLE"
    assert "A_ONLY_STYLE" in companion.system_prompt
    assert "B_ONLY_STYLE" not in companion.system_prompt

    restarted = Companion(save_path=None, auto_precompute=False)
    ingest("B", target=IngestionManager(companion=restarted, db=db))
    assert restarted.custom_instructions == "B_ONLY_STYLE"
    assert "B_ONLY_STYLE" in restarted.system_prompt


def test_failed_history_write_is_visible_and_clears_after_success(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    ingest("A")
    with patch.object(
        ingestion_module, "record_snapshot_from_briefing", side_effect=OSError("disk full")
    ):
        ingest("B")
    health = manager.get_health_payload()
    assert health["precompute_ready"] is True
    assert companion.custom_instructions is None
    assert "disk full" in health["ingestion"]["last_error"]
    assert "history could not be saved" in health["ingestion"]["last_error"]
    assert not db.get_active_session_id(health["save_id"])
    ingest("B")
    assert manager.get_health_payload()["ingestion"]["last_error"] is None
    assert db.get_active_session_id(health["save_id"])


def test_instruction_edit_during_ingestion_does_not_change_previous_campaign(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    a_id = ingest("A")
    headers = {"Authorization": "Bearer test-token"}
    client.post(
        "/api/session-advisor-custom", headers=headers, json={"custom_instructions": "A_ONLY_STYLE"}
    )
    manager.notify_save(companion.save_path)
    response = client.post(
        "/api/session-advisor-custom",
        headers=headers,
        json={"custom_instructions": "WRONG_CAMPAIGN"},
    )
    assert response.status_code == 409
    assert companion.custom_instructions == "A_ONLY_STYLE"
    assert (
        db.get_session_advisor_custom(session_id=db.get_active_session_id(a_id)) == "A_ONLY_STYLE"
    )


def test_the_info_panel_is_given_the_empires_identity_by_name(campaign_state):
    """The panel showed IDs made readable: "Default" for Prosperous Unification."""
    db, companion, manager, ingest, client = campaign_state
    companion.identity = {
        "ethics": ["fanatic_egalitarian", "xenophile"],
        "authority": "machine_intelligence",
        "civics": ["machine_servitor", "a_mod_civic"],
        "origin": "default",
        "is_machine": True,
    }

    health = manager.get_health_payload()

    assert health["empire_ethics"] == ["Fanatic Egalitarian", "Xenophile"]
    assert health["empire_authority"] == "Machine Intelligence"
    # A civic neither the game nor the catalog knows stays an ID for the panel to make readable.
    assert health["empire_civics"] == ["Rogue Servitor", "a_mod_civic"]
    assert health["empire_origin"] == "Prosperous Unification"
    assert health["empire_type"] == "machine"


def test_an_empire_with_no_origin_read_has_none_for_the_panel(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    companion.identity = {"ethics": [], "civics": [], "authority": None, "origin": None}

    health = manager.get_health_payload()

    assert health["empire_ethics"] == [] and health["empire_civics"] == []
    assert "empire_authority" not in health and "empire_origin" not in health


def test_advisor_custom_instructions_reject_stale_save_id(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    headers = {"Authorization": "Bearer test-token"}
    a_id = ingest("A")
    b_id = ingest("B")
    assert a_id != b_id

    response = client.post(
        "/api/session-advisor-custom",
        headers=headers,
        json={"custom_instructions": "STALE_A_STYLE", "save_id": a_id},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CAMPAIGN_CHANGED"
    assert companion.custom_instructions is None
    assert db.get_session_advisor_custom(session_id=db.get_active_session_id(b_id)) is None

    ok_response = client.post(
        "/api/session-advisor-custom",
        headers=headers,
        json={"custom_instructions": "FRESH_B_STYLE", "save_id": b_id},
    )
    assert ok_response.status_code == 200
    assert ok_response.json()["persisted"] is True
    assert companion.custom_instructions == "FRESH_B_STYLE"


def test_resolve_current_save_id_does_not_fabricate_t0_fallback_while_loading(campaign_state):
    _, _, manager, ingest, client = campaign_state
    headers = {"Authorization": "Bearer test-token"}
    a_id = ingest("A")

    # Simulate switching to a different campaign whose Tier-0 ran but Tier-2 hasn't committed yet.
    with manager._lock:
        manager._status.save_loaded = True
        manager._status.save_id = None
        manager._status.t2_ready = False
        manager._status.t2_meta = {}
        manager._status.t0_meta = {"name": "New Empire", "date": "2200.01.01"}

    playthroughs = client.get("/api/playthroughs", headers=headers).json()
    assert playthroughs["current_save_id"] is None
    assert all(not item["is_current"] for item in playthroughs["playthroughs"])
    assert any(item["save_id"] == a_id for item in playthroughs["playthroughs"])

    custom = client.get("/api/chronicle-custom-instructions", headers=headers).json()
    assert custom["persisted"] is False


def test_resolve_save_inputs_prefers_newer_save_over_last_save_hint(tmp_path, monkeypatch):
    import argparse
    import os

    from backend.electron_main import resolve_save_inputs

    save_dir = tmp_path / "saves"
    older = save_dir / "empire_a" / "autosave_old.sav"
    newer = save_dir / "empire_b" / "autosave_new.sav"
    older.parent.mkdir(parents=True)
    newer.parent.mkdir(parents=True)
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    os.utime(older, (1_000, 1_000))
    os.utime(newer, (2_000, 2_000))

    monkeypatch.delenv("STELLARIS_SAVE_PATH", raising=False)
    monkeypatch.setenv("STELLARIS_SAVE_DIR", str(save_dir))
    monkeypatch.setenv("STELLARIS_LAST_SAVE_PATH", str(older))

    args = argparse.Namespace(save_path=None)
    resolved, watch_paths = resolve_save_inputs(args)
    assert resolved == newer.resolve()
    assert watch_paths == [save_dir.resolve()]

    # Explicit STELLARIS_SAVE_PATH still overrides newest-save lookup.
    monkeypatch.setenv("STELLARIS_SAVE_PATH", str(older))
    explicit_resolved, _ = resolve_save_inputs(args)
    assert explicit_resolved == older.resolve()

    # Switching STELLARIS_SAVE_DIR ignores a stale hint outside the newly configured folder.
    other_dir = tmp_path / "other_saves"
    other_save = other_dir / "autosave.sav"
    other_dir.mkdir()
    other_save.write_bytes(b"other")
    os.utime(other_save, (500, 500))
    monkeypatch.delenv("STELLARIS_SAVE_PATH", raising=False)
    monkeypatch.setenv("STELLARIS_SAVE_DIR", str(other_dir))
    monkeypatch.setenv("STELLARIS_LAST_SAVE_PATH", str(newer))
    switched_resolved, _ = resolve_save_inputs(args)
    assert switched_resolved == other_save.resolve()

    # With no STELLARIS_SAVE_DIR, compare platform defaults against STELLARIS_LAST_SAVE_PATH.
    monkeypatch.delenv("STELLARIS_SAVE_DIR", raising=False)
    monkeypatch.setenv("STELLARIS_LAST_SAVE_PATH", str(older))
    with patch("backend.electron_main.find_initial_save", return_value=newer):
        default_resolved, default_watch = resolve_save_inputs(args)
    assert default_resolved == newer
    assert default_watch is None

    # If the newly discovered file vanishes before stat(), fall back to the existing resume hint.
    vanished = save_dir / "empire_b" / "vanished.sav"
    monkeypatch.setenv("STELLARIS_SAVE_DIR", str(save_dir))
    monkeypatch.setenv("STELLARIS_LAST_SAVE_PATH", str(older))
    with patch(
        "stellaris_companion.save_loader.find_most_recent_save_in_directory",
        return_value=vanished,
    ):
        fallback_resolved, _ = resolve_save_inputs(args)
    assert fallback_resolved == older.resolve()


def test_trash_delete_and_unscoped_chat_guard_loading_campaigns(campaign_state):
    db, companion, manager, ingest, client = campaign_state
    headers = {"Authorization": "Bearer test-token"}
    a_id = ingest("A")

    # Simulate campaign switch in progress (save_id cleared, Tier 2 pending)
    with manager._lock:
        manager._status.save_loaded = True
        manager._status.save_id = None
        manager._status.t2_ready = False
        manager._status.t2_meta = {}
        manager._status.pending_save_path = "/tmp/loading.sav"
        manager._status.stage = "precomputing_t2"

    trash_res = client.post(f"/api/playthroughs/{a_id}/trash", headers=headers)
    assert trash_res.status_code == 409

    # Even if an unscoped /api/chat raced past health while save_id was cleared, block it.
    with patch.object(
        manager, "get_health_payload", return_value={"save_loaded": True, "precompute_ready": True}
    ):
        chat_res = client.post(
            "/api/chat",
            headers=headers,
            json={"message": "Status report?"},
        )
    assert chat_res.status_code == 503
    assert chat_res.json()["detail"]["code"] == "BRIEFING_NOT_READY"


def test_a_settled_save_loads_without_the_stability_wait(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(ingestion_module.time, "sleep", waits.append)
    manager = IngestionManager(companion=None, db=None)
    save = tmp_path / "old.sav"
    with zipfile.ZipFile(save, "w") as archive:
        archive.writestr("meta", 'name="Empire"\ndate="2200.01.01"')

    # Just written: wait until it stops changing.
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert sum(waits) >= manager._stable_window_seconds

    waits.clear()
    os.utime(save, (time.time() - 3600,) * 2)
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert waits == []

    # A copy that is still arriving can already carry the original's old time.
    save.write_bytes(save.read_bytes()[:-10])
    os.utime(save, (time.time() - 3600,) * 2)
    manager._stable_max_wait_seconds = 0.01
    waits.clear()
    assert manager._wait_for_stable_save(save, request_id=0) == "timeout"
    assert waits


def test_an_incomplete_settled_save_is_reported_without_the_quiet_time(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ingestion_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ingestion_module.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    manager = IngestionManager(companion=None, db=None)
    save = tmp_path / "old.sav"
    save.write_bytes(b"PK")
    os.utime(save, (time.time() - 3600,) * 2)
    assert manager._wait_for_stable_save(save, request_id=0) == "timeout"
    assert 9 < clock[0] < 10


def test_transient_stat_errors_on_a_settled_save_do_not_shrink_deadline_repeatedly(
    tmp_path, monkeypatch
):
    clock = [0.0]
    monkeypatch.setattr(ingestion_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ingestion_module.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    save = tmp_path / "old.sav"
    _write_save(save)
    os.utime(save, (time.time() - 3600,) * 2)

    stat_calls = [0]
    real_stat = Path.stat

    def flaky_stat(path, *args, **kwargs):
        if path == save:
            stat_calls[0] += 1
            if stat_calls[0] in (2, 4, 6, 8):
                raise PermissionError("in use")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    manager = IngestionManager(companion=None, db=None)
    real_read_meta = manager._read_meta_only
    meta_attempts = []

    def locked_at_first(path):
        meta_attempts.append(clock[0])
        if clock[0] < 4.0:
            raise OSError("locked")
        return real_read_meta(path)

    monkeypatch.setattr(manager, "_read_meta_only", locked_at_first)
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert meta_attempts[0] == 0.0
    assert len(meta_attempts) == 2
    assert meta_attempts[1] >= 4.0

    # When the save stays unreadable, the deadline still only loses one quiet window.
    clock[0] = 0.0
    stat_calls[0] = 0
    with patch.object(manager, "_read_meta_only", side_effect=OSError("locked")):
        assert manager._wait_for_stable_save(save, request_id=0) == "timeout"
    assert 9 < clock[0] < 10


def _write_save(path, date="2200.01.01"):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("meta", f'name="Empire"\ndate="{date}"')
        archive.writestr("gamestate", "".join(f"value={i}\n" for i in range(5000)))


def test_a_complete_new_save_is_read_at_once_and_a_partial_one_is_not(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(ingestion_module.time, "sleep", waits.append)
    manager = IngestionManager(companion=None, db=None)
    save = tmp_path / "new.sav"
    _write_save(save)
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert waits == []

    whole = save.read_bytes()
    for cut in [*range(0, len(whole), 97), *range(len(whole) - 80, len(whole))]:
        save.write_bytes(whole[:cut])
        assert not manager._is_complete_save(save), cut
        # A file can also get its full size before its content.
        padded = whole[:cut] + bytes(len(whole) - cut)
        save.write_bytes(padded)
        assert padded == whole or not manager._is_complete_save(save), cut
    # An older index whose entries no longer start where it says.
    save.write_bytes(b"PK\x03\x04" + bytes(150) + whole[154:])
    assert not manager._is_complete_save(save)


def test_a_locked_new_save_is_tried_again(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(ingestion_module.time, "sleep", waits.append)
    manager = IngestionManager(companion=None, db=None)
    save = tmp_path / "new.sav"
    _write_save(save)
    archive = zipfile.ZipFile(save)
    with patch.object(
        ingestion_module.zipfile, "ZipFile", side_effect=[PermissionError("in use"), archive]
    ):
        assert manager._wait_for_stable_save(save, request_id=0) is True
    assert 0 < sum(waits) < manager._stable_window_seconds


@pytest.fixture
def run_new_save(campaign_state, tmp_path, monkeypatch):
    """Load a save written just now, with the given worker results."""
    _, _, manager, _, _ = campaign_state
    save = tmp_path / "new.sav"
    _write_save(save)
    waits = []
    monkeypatch.setattr(ingestion_module.time, "sleep", waits.append)

    def result(date):
        meta = {"campaign_id": "A", "player_id": 0, "empire_name": "Empire", "date": date}
        payload = {
            "meta": meta,
            "briefing_json": json.dumps({"meta": meta}),
            "game_date": date,
            "save_hash": date,
        }
        return {"ok": True, "payload": payload}

    def run(*steps):
        waits_before_read = []

        def worker(**_kwargs):
            waits_before_read.append(sum(waits))
            return steps[len(waits_before_read) - 1](save, result)

        manager.notify_save(save)
        with (
            patch.object(ingestion_module, "run_worker_job", side_effect=worker),
            patch.object(
                manager._wakeup, "wait", side_effect=[True] * (len(steps) + 2) + [StopIteration]
            ),
            pytest.raises(StopIteration),
        ):
            manager._run()
        assert len(waits_before_read) == len(steps)
        return manager.get_health_payload(), waits_before_read

    return run


def test_a_save_that_changes_while_it_is_loaded_is_read_again(run_new_save):
    def changes(save, result):
        _write_save(save, "2201.01.01")
        os.utime(save, (time.time() + 1,) * 2)
        read = result("2200.01.01")
        read["payload"]["loaded_identity"] = file_identity(save.stat())
        return read

    health, waits = run_new_save(changes, lambda _save, result: result("2201.01.01"))
    assert health["ingestion"]["t2_game_date"] == "2201.01.01"
    assert health["snapshot_count"] == 1
    assert waits[0] == 0 < waits[1]


def test_a_read_is_kept_when_the_game_overwrites_the_save_after_it_was_loaded(run_new_save):
    def overwritten_later(save, result):
        read = result("2200.01.01")
        read["payload"]["loaded_identity"] = file_identity(save.stat())
        save.write_bytes(b"the next save, half written")
        return read

    health, _ = run_new_save(overwritten_later)
    assert health["ingestion"]["t2_game_date"] == "2200.01.01"
    assert health["snapshot_count"] == 1


def test_the_worker_reports_which_version_of_the_save_it_loaded(tmp_path):
    save = tmp_path / "new.sav"
    _write_save(save)
    results = queue.Queue()
    ingestion_worker._process_main(
        {"tier": "t2", "save_path": str(save), "requested_at": 0.0}, results
    )
    result = results.get_nowait()
    assert result["ok"], result
    assert result["payload"]["loaded_identity"] == file_identity(save.stat())


def test_an_early_read_that_fails_is_repeated_after_the_full_wait(run_new_save):
    def fails(_save, _result):
        return {"ok": False, "error": "Bad CRC-32"}

    health, waits = run_new_save(fails, lambda _save, result: result("2200.01.01"))
    assert health["ingestion"]["stage"] == "ready"
    assert health["ingestion"]["last_error"] is None
    assert waits[0] == 0 and waits[1] >= 2.3

    # A save that stays damaged is reported, and not read forever.
    health, _ = run_new_save(fails, fails)
    assert health["ingestion"]["stage"] == "error"
    assert health["ingestion"]["last_error"] == "t2 failed: Bad CRC-32"


def test_a_repeated_retry_still_reads_the_save(run_new_save, campaign_state):
    manager = campaign_state[2]

    def press_retry(save):
        manager._last_requested_save_path = save
        assert manager.request_t2_on_demand()

    with (
        patch.object(manager, "notify_save", side_effect=press_retry),
        patch.object(ingestion_module, "load_stored_briefing") as stored,
    ):
        health, _ = run_new_save(
            lambda _save, _result: {"ok": False, "error": "Bad CRC-32"},
            lambda _save, result: result("2200.01.01"),
        )
    assert health["ingestion"]["stage"] == "ready"
    stored.assert_not_called()


def test_an_early_header_read_that_fails_is_repeated(run_new_save, campaign_state):
    manager = campaign_state[2]
    read = manager._read_meta_only
    results = [PermissionError("in use")]

    def fails_once(path):
        if results:
            raise results.pop()
        return read(path)

    with patch.object(manager, "_read_meta_only", side_effect=fails_once):
        health, _ = run_new_save(lambda _save, result: result("2200.01.01"))
    assert health["ingestion"]["stage"] == "ready"
    assert health["ingestion"]["last_error"] is None


def _zip_layout(layout):
    """A complete save, written the way different zip writers do it."""

    class Pipe(io.BytesIO):
        """Cannot seek, so sizes follow the data in a descriptor."""

        def seekable(self):
            return False

        def tell(self):
            raise OSError

        def seek(self, *_args):
            raise OSError

    out = Pipe() if layout == "data descriptors" else io.BytesIO()
    names = ["meta", "gamestate"]
    if layout == "gamestate first":
        names.reverse()
    if layout == "more entries":
        names = ["folder/", "empty", *names, "last"]
    method = zipfile.ZIP_STORED if layout == "stored" else zipfile.ZIP_DEFLATED
    limit = 100 if layout == "zip64 index" else zipfile.ZIP64_LIMIT
    with (
        patch.object(zipfile, "ZIP64_LIMIT", limit),
        zipfile.ZipFile(out, "w", method) as archive,
    ):
        for name in names:
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.compress_type = method
            if layout == "extra fields":
                info.extra = b"\x99\x99\x08\x00" + b"PK\x01\x02PK\x05\x06"
            data = (
                b"".join(b"%d=%d\n" % (i, i * i) for i in range(99))
                if name in "meta gamestate"
                else b""
            )
            with archive.open(info, "w", force_zip64=layout.startswith("zip64")) as entry:
                entry.write(data)
    return out.getvalue()


@pytest.mark.parametrize(
    "layout",
    [
        "stored",
        "deflated",
        "gamestate first",
        "data descriptors",
        "zip64 sizes",
        "zip64 index",
        "extra fields",
        "more entries",
    ],
)
def test_every_zip_layout_is_read_early_only_when_complete(tmp_path, layout):
    save = tmp_path / "new.sav"
    whole = _zip_layout(layout)
    assert (b"PK\x06\x06" in whole) == (layout == "zip64 index")
    save.write_bytes(whole)
    assert IngestionManager._is_complete_save(save)
    # The last bytes of a zip64 index repeat what comes before them.
    end = len(whole) - (22 if layout == "zip64 index" else 0)
    for cut in [*range(0, end, 23), *range(end - 100, end)]:
        for partial in (whole[:cut], whole[:cut] + bytes(len(whole) - cut)):
            save.write_bytes(partial)
            assert partial == whole or not IngestionManager._is_complete_save(save), cut


def test_the_game_can_change_a_save_while_it_is_open(tmp_path):
    save = tmp_path / "pr\u00f3ba.sav"
    moved = tmp_path / "moved.sav"
    save.write_bytes(b"a\r\n\x1ab")
    with open_save(save) as held:
        os.replace(save, moved)
        assert held.read() == b"a\r\n\x1ab"
        moved.write_bytes(b"new")
        os.remove(moved)
    assert not moved.exists()
    with pytest.raises(FileNotFoundError):
        open_save(save)


def test_every_early_read_lets_the_game_move_the_save(tmp_path, monkeypatch):
    save = tmp_path / "new.sav"
    _write_save(save)
    opened = []

    class MovedWhileOpen(zipfile.ZipFile):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            os.replace(save, tmp_path / "moved.sav")
            os.replace(tmp_path / "moved.sav", save)
            opened.append(self)

    monkeypatch.setattr(ingestion_module.zipfile, "ZipFile", MovedWhileOpen)
    manager = IngestionManager(companion=None, db=None)
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert len(opened) == 1
    assert manager._read_meta_only(save)["date"] == "2200.01.01"
    assert len(opened) == 2
    assert "value=1" in extractor_module.SaveExtractorBase(str(save)).gamestate
    assert len(opened) == 4


@pytest.mark.skipif(os.name != "nt", reason="only Windows locks files for other readers")
def test_a_save_locked_by_another_program_is_read_once_it_is_free(tmp_path, monkeypatch):
    import _winapi

    save = tmp_path / "new.sav"
    _write_save(save)
    lock = _winapi.CreateFile(str(save), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            _winapi.CloseHandle(lock)

    with pytest.raises(PermissionError):
        open_save(save)
    monkeypatch.setattr(ingestion_module.time, "sleep", sleep)
    manager = IngestionManager(companion=None, db=None)
    assert manager._wait_for_stable_save(save, request_id=0) is True
    assert len(waits) == 3


def test_the_backend_tells_the_desktop_app_about_a_new_save(tmp_path):
    saves = tmp_path / "saves"
    saves.mkdir()
    env = {
        **os.environ,
        "STELLARIS_API_TOKEN": "test-token",
        "STELLARIS_DB_PATH": str(tmp_path / "history.db"),
        "STELLARIS_SAVE_DIR": str(saves),
        "STELLARIS_LOG_DIR": str(tmp_path / "logs"),
    }
    env.pop("STELLARIS_SAVE_PATH", None)
    env.pop("STELLARIS_LAST_SAVE_PATH", None)
    backend = subprocess.Popen(
        [sys.executable, "-m", "backend.electron_main", "--port", "0"],
        cwd=Path(__file__).parent.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    lines = queue.Queue()
    reader = threading.Thread(target=lambda: [lines.put(line) for line in backend.stdout])
    reader.start()

    def wait_for(prefix):
        while True:
            line = lines.get(timeout=60)
            if line.startswith(prefix):
                return line[len(prefix) :]

    try:
        port = json.loads(wait_for("STELLARIS_BACKEND_READY "))["port"]
        _write_save(saves / "new.sav")
        wait_for("STELLARIS_SAVE_DETECTED")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/health", headers={"Authorization": "Bearer test-token"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            # The save is known by the time the app asks.
            assert json.load(response)["ingestion"]["stage"] != "idle"
    finally:
        backend.kill()
        backend.wait()
        reader.join()
        backend.stdout.close()


class _HeldReads:
    """The real coordinator thread with save workers that finish only when told to."""

    def __init__(self, manager, db, companion, monkeypatch, folder):
        self.manager, self.db, self.companion = manager, db, companion
        self.folder = folder
        self.started, self.cancelled = [], []
        self.results = {}
        self.changed = threading.Condition()
        monkeypatch.setattr(ingestion_module, "run_worker_job", self._run_worker_job)
        monkeypatch.setattr(manager, "_wait_for_stable_save", lambda *args, **kwargs: True)

    def _run_worker_job(self, *, job, cancel_event, on_pid):
        name = os.path.basename(job["save_path"])
        with self.changed:
            self.started.append(name)
            self.changed.notify_all()
            while name not in self.results and not cancel_event.is_set():
                self.changed.wait(0.01)
            if cancel_event.is_set():
                self.cancelled.append(name)
                return {"ok": False, "error": "cancelled"}
            return self.results.pop(name)

    def save(self, date, folder="empire_1", name=None, notify=True):
        path = self.folder / folder / (name or f"autosave_{date}.sav")
        path.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("meta", f'name="Same Empire"\ndate="{date}"')
        if notify:
            self.manager.notify_save(path)
        return path

    def finish(self, path, date, result=None):
        meta = {
            "campaign_id": path.parent.name,
            "player_id": 0,
            "empire_name": "Same Empire",
            "date": date,
        }
        payload = {
            "meta": meta,
            "briefing_json": json.dumps({"meta": meta}),
            "game_date": date,
            "save_hash": f"{path.parent.name}-{date}",
        }
        with self.changed:
            self.results[path.name] = result or {"ok": True, "payload": payload}
            self.changed.notify_all()

    def wait_until(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, (self.started, self.manager.get_status())
            time.sleep(0.005)

    def wait_for_read(self, path, count=1):
        self.wait_until(lambda: self.started.count(path.name) == count)

    def wait_until_shown(self, path, date):
        def shown():
            status = self.manager.get_status()
            return status["t2_ready"] and status["t2_game_date"] == date

        self.wait_until(shown)
        assert self.manager.get_status()["current_save_path"] == str(path)
        assert self.manager.get_status()["current_save_mtime"] == path.stat().st_mtime
        assert self.companion.save_path == path

    def recorded_dates(self):
        rows = self.db.execute("SELECT game_date FROM snapshots ORDER BY id").fetchall()
        return [row[0] for row in rows]


@pytest.fixture
def held_reads(campaign_state, monkeypatch, tmp_path):
    db, companion, manager, _, _ = campaign_state
    reads = _HeldReads(manager, db, companion, monkeypatch, tmp_path)
    manager.start()
    yield reads
    manager.stop()


def test_autosaves_faster_than_a_read_do_not_cancel_it(held_reads):
    manager = held_reads.manager
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    held_reads.save("2350.02.01")
    newest = held_reads.save("2350.03.01")

    status = manager.get_status()
    assert status["stage"] == "precomputing_t2"
    assert status["pending_save_path"] == str(first)

    held_reads.finish(first, "2350.01.01")
    held_reads.wait_for_read(newest)
    # The finished save stays in use while the newest one is read.
    held_reads.wait_until_shown(first, "2350.01.01")
    assert manager.get_status()["pending_save_path"] == str(newest)

    held_reads.finish(newest, "2350.03.01")
    held_reads.wait_until_shown(newest, "2350.03.01")
    assert held_reads.started == [first.name, newest.name]
    assert held_reads.cancelled == []
    assert held_reads.recorded_dates() == ["2350.01.01", "2350.03.01"]
    assert manager.get_status()["pending_save_path"] is None


def test_an_autosave_that_arrives_while_a_read_is_stored_does_not_drop_it(held_reads, monkeypatch):
    record = ingestion_module.record_snapshot_from_briefing
    newer = []

    def record_during_autosave(**kwargs):
        if not newer:
            newer.append(held_reads.save("2350.02.01"))
        return record(**kwargs)

    monkeypatch.setattr(ingestion_module, "record_snapshot_from_briefing", record_during_autosave)
    first = held_reads.save("2350.01.01")
    held_reads.finish(first, "2350.01.01")
    held_reads.wait_until(lambda: len(held_reads.started) == 2)
    held_reads.wait_until_shown(first, "2350.01.01")
    held_reads.finish(newer[0], "2350.02.01")
    held_reads.wait_until_shown(newer[0], "2350.02.01")
    assert held_reads.recorded_dates() == ["2350.01.01", "2350.02.01"]


def test_an_autosave_waits_without_its_file_being_opened(held_reads, monkeypatch):
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    # The game may still be writing or replacing it, and on Windows an open file blocks that.
    unfinished = first.with_name("autosave_2350.02.01.sav")
    unfinished.write_bytes(b"PK")
    opened = []
    real_open = io.open
    with monkeypatch.context() as patched:
        patched.setattr(io, "open", lambda f, *a, **k: opened.append(f) or real_open(f, *a, **k))
        held_reads.manager.notify_save(unfinished)
    assert [name for name in opened if Path(str(name)).suffix == ".sav"] == []
    assert held_reads.manager._waiting_save_path == unfinished
    held_reads.finish(first, "2350.01.01")
    held_reads.wait_until_shown(first, "2350.01.01")
    assert held_reads.cancelled == []


@pytest.mark.parametrize(
    "new_save",
    [
        {"date": "2350.06.01", "folder": "empire_2"},
        {"date": "2350.01.01"},
        {"date": "2350.05.01"},
        {"date": "2350.06.01", "name": "another empire.sav"},
        {"date": "2350.06.01", "name": "autosave.sav"},
    ],
    ids=["other campaign", "earlier date", "same file", "manual save", "no date in name"],
)
def test_other_saves_still_cancel_the_running_read(held_reads, new_save):
    first = held_reads.save("2350.05.01")
    held_reads.wait_for_read(first)
    held_reads.save("2350.05.15")  # A waiting save must not come back afterwards.
    other = held_reads.save(**new_save)
    held_reads.wait_for_read(other, count=2 if other == first else 1)
    assert held_reads.cancelled == [first.name]
    held_reads.finish(other, new_save["date"])
    held_reads.wait_until_shown(other, new_save["date"])
    held_reads.wait_until(lambda: held_reads.manager._current_read is None)
    assert held_reads.recorded_dates() == [new_save["date"]]
    assert "autosave_2350.05.15.sav" not in held_reads.started


def test_ironman_saves_faster_than_a_read_do_not_cancel_it(held_reads):
    first = held_reads.save("2350.01.01", name="ironman.sav")
    held_reads.wait_for_read(first)
    for month in (2, 3, 4):
        held_reads.save(f"2350.0{month}.01", name="ironman.sav")
    assert held_reads.cancelled == []
    held_reads.finish(first, "2350.01.01")
    held_reads.wait_for_read(first, count=2)
    held_reads.finish(first, "2350.04.01")
    held_reads.wait_until(lambda: held_reads.recorded_dates() == ["2350.01.01", "2350.04.01"])


def test_an_old_save_restored_by_cloud_sync_does_not_replace_a_newer_one(held_reads):
    manager = held_reads.manager
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    newest = held_reads.save("2350.09.01")

    restored = first.with_name("autosave_2350.05.01.sav")
    shutil.copy(first, restored)
    os.utime(restored, (time.time() - 3600, time.time() - 3600))
    assert manager.is_stale_copy(restored)
    manager.notify_save(restored)
    assert manager._waiting_save_path == newest

    # The game writes an earlier date too, after an earlier save was loaded.
    rewound = first.with_name("autosave_2350.04.01.sav")
    shutil.copy(first, rewound)
    os.utime(rewound)
    assert not manager.is_stale_copy(rewound)
    held_reads.finish(first, "2350.01.01")
    held_reads.wait_for_read(newest)
    held_reads.finish(newest, "2350.09.01")
    held_reads.wait_until_shown(newest, "2350.09.01")


def test_a_failed_read_does_not_hold_up_the_waiting_save(held_reads):
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    newer = held_reads.save("2350.02.01")
    first.unlink()
    held_reads.finish(first, "", {"ok": False, "error": "worker exited without result"})
    held_reads.wait_for_read(newer)
    held_reads.finish(newer, "2350.02.01")
    held_reads.wait_until_shown(newer, "2350.02.01")
    assert held_reads.manager.get_status()["last_error"] is None


def test_a_waiting_save_that_is_deleted_leaves_the_finished_one_without_an_error(held_reads):
    manager = held_reads.manager
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    held_reads.save("2350.02.01").unlink()
    held_reads.finish(first, "2350.01.01")
    held_reads.wait_until(lambda: manager.get_status()["stage"] == "ready")
    held_reads.wait_until(lambda: manager._current_read is None)
    held_reads.wait_until_shown(first, "2350.01.01")
    status = manager.get_status()
    assert (status["stage"], status["last_error"], status["pending_save_path"]) == (
        "ready",
        None,
        None,
    )
    # A retry reads the save that is there, not the deleted one.
    assert manager.request_t2_on_demand() is True
    held_reads.wait_for_read(first, count=2)


def test_a_hung_read_is_cancelled_only_when_a_save_waits_too_long(held_reads):
    held_reads.manager._read_limit_seconds = 0.2
    hung = held_reads.save("2350.01.01")
    held_reads.wait_for_read(hung)
    waiting = held_reads.save("2350.02.01")
    held_reads.wait_for_read(waiting)
    assert held_reads.cancelled == [hung.name]

    # Past the limit (0.4 s now) with nothing waiting: it goes on until a save arrives.
    time.sleep(0.6)
    assert held_reads.cancelled == [hung.name]
    newest = held_reads.save("2350.03.01")
    held_reads.wait_for_read(newest)
    assert held_reads.cancelled == [hung.name, waiting.name]
    assert held_reads.manager._current_read.limit == 0.8


def test_the_read_limit_grows_until_a_slow_read_fits(held_reads, monkeypatch):
    """Each read takes longer than the limit at first, and a save is always waiting."""
    manager = held_reads.manager
    monkeypatch.setattr(ingestion_module, "_MIN_READ_LIMIT_SECONDS", 0.05)
    manager._read_limit_seconds = 0.05
    read_seconds = 0.3

    def slow_read(*, job, cancel_event, on_pid):
        name = os.path.basename(job["save_path"])
        held_reads.started.append(name)
        date = name.removeprefix("autosave_").removesuffix(".sav")
        month = int(date[5:7]) + 1
        held_reads.save(f"2350.{month:02}.01")
        if cancel_event.wait(read_seconds):
            held_reads.cancelled.append(name)
            return {"ok": False, "error": "cancelled"}
        held_reads.finish(Path(job["save_path"]), date)
        return held_reads.results.pop(name)

    monkeypatch.setattr(ingestion_module, "run_worker_job", slow_read)
    held_reads.save("2350.01.01")
    held_reads.wait_until(lambda: manager.get_status()["t2_ready"])
    manager.stop()
    assert held_reads.cancelled
    assert manager._read_limit_seconds > read_seconds


def test_retrying_a_stalled_read_goes_to_the_waiting_save(held_reads):
    manager = held_reads.manager
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    waiting = held_reads.save("2350.02.01")
    assert manager.request_t2_on_demand() is False
    with manager._lock:
        manager._status.updated_at -= 60
    assert manager.request_t2_on_demand() is True
    held_reads.wait_for_read(waiting)
    assert held_reads.cancelled == [first.name]
    held_reads.finish(waiting, "2350.02.01")
    held_reads.wait_until_shown(waiting, "2350.02.01")
    assert held_reads.started == [first.name, waiting.name]


def test_stopping_does_not_start_the_waiting_save(held_reads):
    first = held_reads.save("2350.01.01")
    held_reads.wait_for_read(first)
    held_reads.save("2350.02.01")
    held_reads.manager.stop()
    assert not held_reads.manager._thread.is_alive()
    assert held_reads.started == held_reads.cancelled == [first.name]
    assert held_reads.recorded_dates() == []


class _OrderedLock:
    """An RLock that notes when the briefing lock is taken inside the manager's lock."""

    def __init__(self, held, inner=None):
        self.lock, self.held, self.inner = threading.RLock(), held, inner
        self.wrong_order = False

    def __enter__(self):
        depth = self.held.__dict__
        if self.inner is not None and depth.get(self.inner) and not depth.get(self):
            self.wrong_order = True
        self.lock.acquire()
        depth[self] = depth.get(self, 0) + 1
        return self

    def __exit__(self, *exc):
        self.held.__dict__[self] -= 1
        self.lock.release()


class _RandomCampaigns:
    """Seeded save events against the real coordinator, with short, failing and hung reads."""

    def __init__(self, seed, folder, monkeypatch):
        self.random = random.Random(seed)
        self.folder = folder
        self.db = GameDatabase(folder / "history.db")
        self.companion = Companion(save_path=None, auto_precompute=False)
        self.manager = IngestionManager(companion=self.companion, db=self.db)
        held = threading.local()
        self.manager._lock = _OrderedLock(held)
        self.companion._briefing_lock = _OrderedLock(held, inner=self.manager._lock)
        self.manager._read_limit_seconds = 0.03
        monkeypatch.setattr(ingestion_module, "_MIN_READ_LIMIT_SECONDS", 0.03)
        monkeypatch.setattr(ingestion_module, "run_worker_job", self._read)
        monkeypatch.setattr(
            self.manager,
            "_wait_for_stable_save",
            lambda path, request_id: True if path.exists() else "missing",
        )
        apply = self.companion.apply_precomputed_briefing

        def record_shown(**kwargs):
            self.shown.append(int(kwargs["save_hash"]))
            if self.shown[-1] < self.requested:
                self.outdated.append((self.shown[-1], self.requested))
            apply(**kwargs)

        record = ingestion_module.record_snapshot_from_briefing

        def record_slowly(**kwargs):
            time.sleep(self.outcomes[int(kwargs["save_hash"])][1])
            return record(**kwargs)

        monkeypatch.setattr(ingestion_module, "record_snapshot_from_briefing", record_slowly)
        monkeypatch.setattr(self.companion, "apply_precomputed_briefing", record_shown)
        self.serial = 0
        self.outcomes = {}
        self.shown, self.outdated = [], []
        self.requested = 0  # The last save that did not wait, so nothing older may follow.
        self.running = 0
        self.waited = 0
        self.campaign, self.month = 1, 100
        self.newest = None

    def _read(self, *, job, cancel_event, on_pid):
        self.running += 1
        try:
            path = Path(job["save_path"])
            try:
                with zipfile.ZipFile(path) as archive:
                    date, serial = archive.read("serial").decode().split()
            except OSError as error:
                return {"ok": False, "error": str(error)}
            outcome, seconds = self.outcomes[int(serial)]
            if cancel_event.wait(20 if outcome == "hang" else seconds):
                return {"ok": False, "error": "cancelled"}
            if outcome != "ok":
                return {"ok": False, "error": outcome}
            meta = {"campaign_id": path.parent.name, "player_id": 0, "date": date}
            meta["empire_name"] = "Same Empire"
            payload = {
                "meta": meta,
                "briefing_json": json.dumps({"meta": meta}),
                "game_date": date,
                "save_hash": serial,
            }
            return {"ok": True, "payload": payload}
        finally:
            self.running -= 1

    def write(self, month, outcome="ok"):
        """Write the autosave of ``month`` and report it, as the watcher does."""
        self.serial += 1
        self.outcomes[self.serial] = (outcome, self.random.uniform(0, 0.015))
        date = f"{2300 + month // 12}.{month % 12 + 1:02}.01"
        path = self.folder / f"empire_{self.campaign}" / f"autosave_{date}.sav"
        path.parent.mkdir(exist_ok=True)
        # As the game does it, so a read sees one version of the file.
        unfinished = path.with_suffix(".tmp")
        with zipfile.ZipFile(unfinished, "w") as archive:
            archive.writestr("meta", f'name="Same Empire"\ndate="{date}"')
            archive.writestr("serial", f"{date} {self.serial}")
        self._change_file(lambda: os.replace(unfinished, path))
        self.month, self.newest = month, path
        self.manager.notify_save(path)
        with self.manager._lock:
            if self.manager._waiting_save_path == path:
                self.waited += 1
            else:
                self.requested = self.serial

    @staticmethod
    def _change_file(change):
        for _ in range(500):
            try:
                return change()
            except PermissionError:  # Windows, while the stand-in worker has it open.
                time.sleep(0.01)
        return change()

    def step(self):
        action = self.random.choices(
            ["new", "overwrite", "rewind", "switch", "delete", "retry"], [60, 8, 6, 6, 10, 10]
        )[0]
        outcome = self.random.choices(["ok", "broken save", "hang"], [85, 10, 5])[0]
        if action == "new":
            self.write(self.month + 1, outcome)
        elif action == "overwrite":
            self.write(self.month, outcome)
        elif action == "rewind":
            self.write(self.month - self.random.randint(1, 5), outcome)
        elif action == "switch":
            self.campaign = 3 - self.campaign
            self.write(self.month, outcome)
        elif action == "delete" and self.newest is not None:
            self._change_file(lambda: self.newest.unlink(missing_ok=True))
        elif action == "retry":
            self.manager.request_t2_on_demand(
                force_if_stalled_seconds=self.random.choice([None, 0.0, 30.0])
            )
        time.sleep(self.random.choice([0, 0, 0.002, 0.01, 0.02]))

    def wait_until(self, condition):
        deadline = time.monotonic() + 20
        while not condition():
            assert time.monotonic() < deadline, (self.shown[-5:], self.manager.get_status())
            time.sleep(0.002)


@pytest.mark.parametrize("seed", range(8))
def test_random_save_events_always_end_on_the_newest_save(seed, tmp_path, monkeypatch):
    game = _RandomCampaigns(seed, tmp_path, monkeypatch)
    manager, companion = game.manager, game.companion
    done = threading.Event()
    failures = []

    def ask_for_status():
        try:
            while not done.wait(0.001):
                manager.get_health_payload()
                with companion._briefing_lock:  # The order in which the API takes the locks.
                    status = manager.get_status()
                    if status["t2_ready"]:
                        assert companion.save_path == Path(status["current_save_path"])
        except BaseException as error:
            failures.append(error)

    api = threading.Thread(target=ask_for_status, daemon=True)
    api.start()
    manager.start()
    try:
        for _ in range(4):
            for _ in range(20):
                game.step()
            # Whatever came before, also a hung read, the last save is the one shown.
            game.write(game.month + 1)
            game.wait_until(lambda: game.shown and game.shown[-1] == game.serial)
            game.wait_until(lambda: manager._current_read is None)
            status = manager.get_status()
            assert (status["stage"], status["last_error"]) == ("ready", None)
            assert (status["pending_save_path"], manager._waiting_save_path) == (None, None)
            assert status["current_save_path"] == str(game.newest)

        for _ in range(game.random.randint(1, 8)):
            game.step()
        manager.stop()
        assert not manager._thread.is_alive()
        assert game.running == 0
    finally:
        manager.stop()
        done.set()
        api.join(timeout=10)
        game.db.close()

    assert not api.is_alive()
    assert failures == []
    assert game.shown == sorted(game.shown)  # Never an older save after a newer one.
    assert game.outdated == []
    assert not companion._briefing_lock.wrong_order
    assert game.waited > 0
