"""Campaign and persistence regressions using real state and SQLite, without an LLM."""

import io
import json
import os
import queue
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
