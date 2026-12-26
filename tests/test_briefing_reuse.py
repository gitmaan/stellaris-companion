"""An unchanged save is loaded from the stored briefing; anything else is read again."""

import json
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import backend.core.briefing_reuse as briefing_reuse
import backend.core.ingestion as ingestion_module
from backend.core.companion import Companion
from backend.core.database import GameDatabase
from backend.core.ingestion import IngestionManager
from backend.core.ingestion_worker import build_worker_payload
from stellaris_save_extractor import SaveExtractor


def write_save(path: Path, *, empire="Union", date="2300.01.01", gamestate="a=1") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("meta", f'version="v4.6.2"\nname="{empire}"\ndate="{date}"\n')
        archive.writestr("gamestate", gamestate)
    return path


def overwrite_keeping_stat(path: Path, **contents) -> None:
    before = path.stat()
    write_save(path, **contents)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)


class App:
    """The real coordinator, database and companion, with a counted stand-in for the worker."""

    def __init__(self, folder: Path) -> None:
        self.db_path = folder / "history.db"
        self.record = folder / "history.db.briefing-source.json"
        self.worker_runs = 0
        self.history: dict = {"wars": {"count": 0}}
        self.during_extraction = lambda: None

    def _worker(self, *, job, cancel_event, on_pid):
        self.worker_runs += 1
        save_meta = SaveExtractor(job["save_path"]).get_metadata()
        briefing = {
            "meta": {
                "empire_name": save_meta["name"],
                "date": save_meta["date"],
                "player_id": 0,
                "campaign_id": f"campaign-{save_meta['name']}",
            },
            "identity": {"empire_name": save_meta["name"], "ethics": ["xenophile"]},
            "situation": {"date": save_meta["date"], "year": 2300},
            "military": {"military_power": 12.5},
            "history": self.history,
        }
        self.during_extraction()
        payload = build_worker_payload(briefing, json.dumps(briefing), save_meta)
        return {"ok": True, "payload": {**payload, "duration_ms": 1.0, "timings": {}}}

    def launch(self, save: Path, *, retry: bool = False) -> bool:
        """Start afresh, load ``save``, and tell whether the worker had to run."""
        runs = self.worker_runs
        db = GameDatabase(self.db_path)
        companion = Companion(save_path=None, auto_precompute=False)
        manager = IngestionManager(companion=companion, db=db)
        manager.notify_save(save)
        if retry:
            assert manager.request_t2_on_demand(force_if_stalled_seconds=0)
        with (
            patch.object(ingestion_module, "run_worker_job", self._worker),
            patch.object(manager, "_wait_for_stable_save", return_value=True),
            patch.object(manager._wakeup, "wait", side_effect=[True, StopIteration]),
            pytest.raises(StopIteration),
        ):
            manager._run()
        status = manager.get_status()
        assert (status["stage"], status["last_error"]) == ("ready", None)
        self.state = {
            "briefing": companion._complete_briefing_json,
            "identity": companion.identity,
            "situation": companion.situation,
            "metadata": companion.metadata,
            **{
                name: status[name]
                for name in ("save_id", "t2_meta", "t2_game_date", "t2_last_save_hash")
            },
        }
        self.snapshots = db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        db.close()
        return self.worker_runs > runs


@pytest.fixture
def app(tmp_path, monkeypatch, empty_home):
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.delenv("STELLARIS_PLAYER_NAME", raising=False)
    monkeypatch.delenv("STELLARIS_PLAYER_COUNTRY_ID", raising=False)
    parser = tmp_path / "parser"
    parser.write_bytes(b"parser 1")
    monkeypatch.setattr(briefing_reuse, "PARSER_BINARY", parser)
    folder = tmp_path / "data"
    folder.mkdir()
    return App(folder)


@pytest.fixture
def save(tmp_path):
    return write_save(tmp_path / "autosave.sav")


def test_an_unchanged_save_is_not_extracted_again(app, save):
    assert app.launch(save)
    first = app.state
    assert not app.launch(save)
    assert app.state == first
    assert app.snapshots == 1
    assert not app.launch(save)


def test_a_retry_extracts_again(app, save):
    app.launch(save)
    assert app.launch(save, retry=True)


def test_a_save_overwritten_in_place_is_extracted(app, save):
    app.launch(save)
    write_save(save, date="2300.02.01", gamestate="a=1234")
    assert app.launch(save)
    assert app.state["t2_game_date"] == "2300.02.01"
    overwrite_keeping_stat(save, date="2300.02.01", gamestate="a=9876")
    assert app.launch(save)
    os.utime(save, ns=(0, 0))
    assert app.launch(save)
    assert not app.launch(save)


def test_a_save_replaced_during_extraction_is_not_recorded(app, save):
    app.during_extraction = lambda: overwrite_keeping_stat(save, gamestate="a=2")
    app.launch(save)
    assert not app.record.exists()
    app.during_extraction = lambda: None
    assert app.launch(save)


@pytest.mark.parametrize("name", ["STELLARIS_PLAYER_NAME", "STELLARIS_PLAYER_COUNTRY_ID"])
def test_another_player_override_extracts_again(app, save, monkeypatch, name):
    app.launch(save)
    monkeypatch.setenv(name, "7")
    assert app.launch(save)
    assert not app.launch(save)


def test_changed_game_text_extracts_again(app, save, tmp_path, monkeypatch):
    game = tmp_path / "Stellaris"
    text = game / "localisation" / "english" / "names_l_english.yml"
    text.parent.mkdir(parents=True)
    (game / "common").mkdir()
    text.write_text('l_english:\n a:0 "One"\n')
    app.launch(save)
    monkeypatch.setenv("STELLARIS_GAME_DIR", str(game))
    assert app.launch(save)
    assert not app.launch(save)
    text.write_text('l_english:\n a:0 "Another"\n')
    assert app.launch(save)


def test_an_updated_parser_or_code_extracts_again(app, save, tmp_path, monkeypatch):
    code = tmp_path / "code"
    for package in ("backend", "stellaris_companion", "stellaris_save_extractor"):
        (code / package).mkdir(parents=True)
        (code / package / "module.py").write_text("x = 1")
    catalog = code / "stellaris_companion" / "catalog.json"
    catalog.write_text("{}")
    monkeypatch.setattr(briefing_reuse, "_CODE_ROOT", code)
    app.launch(save)
    briefing_reuse.PARSER_BINARY.write_bytes(b"parser 2")
    assert app.launch(save)
    (code / "stellaris_save_extractor" / "module.py").write_text("x = 2")
    assert app.launch(save)
    catalog.write_text("[]")
    assert app.launch(save)
    assert not app.launch(save)


def test_an_app_update_extracts_again(app, save, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "stellaris-backend"))
    app.launch(save)
    assert app.launch(save), "a build that cannot be identified must not reuse anything"
    build_info = tmp_path / "build-info.json"
    build_info.write_text('{"app_version": "1.0.0"}')
    app.launch(save)
    assert not app.launch(save)
    build_info.write_text('{"app_version": "1.0.1"}')
    assert app.launch(save)


@pytest.mark.parametrize("history", [{"unread": ["wars"]}, None])
def test_an_incomplete_briefing_is_not_reused(app, save, history):
    app.history = history
    app.launch(save)
    assert app.launch(save)
    app.history = {"wars": {"count": 0}}
    assert app.launch(save)
    assert not app.launch(save)


def test_a_payload_the_stored_text_cannot_give_is_not_reused(app, save):
    worker = app._worker

    def with_number_keys(**kwargs):
        result = worker(**kwargs)
        result["payload"]["identity"] = {1: "a number as key becomes text"}
        return result

    app._worker = with_number_keys
    app.launch(save)
    assert app.launch(save)


@pytest.mark.parametrize("damage", ["", "{", "[]", "null", '{"key": 1}', "\x00\xff"])
def test_a_damaged_record_is_replaced(app, save, damage):
    app.launch(save)
    app.record.write_text(damage, "latin-1")
    assert app.launch(save)
    assert not app.launch(save)


@pytest.mark.parametrize("stored", [None, "", '{"meta": {}}', "truncated {"])
def test_a_changed_or_missing_stored_briefing_is_not_reused(app, save, stored):
    app.launch(save)
    first = app.state
    db = GameDatabase(app.db_path)
    db.execute("UPDATE sessions SET latest_briefing_json = ?", (stored,))
    db.close()
    assert app.launch(save)
    assert app.state == first


def test_a_record_that_cannot_be_written_is_harmless(app, save):
    app.record.mkdir()
    assert app.launch(save)
    assert app.launch(save)


def test_only_the_latest_campaign_is_reused(app, save, tmp_path):
    other = write_save(tmp_path / "other.sav", empire="Nova")
    app.launch(save)
    assert app.launch(other)
    assert not app.launch(other)
    assert app.state["identity"]["empire_name"] == "Nova"
    assert app.launch(save)
    assert app.state["identity"]["empire_name"] == "Union"


def test_a_trashed_campaign_is_reused_and_a_deleted_one_extracted(app, save):
    app.launch(save)
    save_id = app.state["save_id"]
    db = GameDatabase(app.db_path)
    db.trash_playthrough(save_id)
    db.close()
    assert not app.launch(save)
    db = GameDatabase(app.db_path)
    db.delete_playthrough(save_id, require_trashed=True)
    db.close()
    assert "Union" not in app.record.read_text()
    assert app.launch(save)
    assert app.snapshots == 1


def test_briefing_source_key_lets_the_game_move_the_save(app, save, tmp_path, monkeypatch):
    moved = tmp_path / "moved.sav"
    opened = []
    shared = []
    real_open_save = briefing_reuse.open_save

    def track_open_save(path):
        shared.append(path)
        return real_open_save(path)

    class MovedWhileOpen(zipfile.ZipFile):
        def __init__(self, file, *args, **kwargs):
            super().__init__(file, *args, **kwargs)
            os.replace(save, moved)
            os.replace(moved, save)
            opened.append(file)

    monkeypatch.setattr(briefing_reuse, "open_save", track_open_save)
    monkeypatch.setattr(briefing_reuse.zipfile, "ZipFile", MovedWhileOpen)

    assert briefing_reuse.briefing_source_key(save) is not None
    assert shared == [save]
    assert len(opened) == 1
    assert not isinstance(opened[0], (str, os.PathLike))
