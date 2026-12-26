"""The desktop app tells the player what is wrong with the history file from these markers."""

from __future__ import annotations

import sqlite3

import pytest

from backend import electron_main
from backend.core.database import GameDatabase
from backend.electron_main import _history_failure_marker


def test_a_file_that_is_not_a_database_is_reported_as_damaged(tmp_path):
    path = tmp_path / "history.db"
    path.write_bytes(b"not a database" * 400)
    with pytest.raises(sqlite3.DatabaseError) as error:
        GameDatabase(path)
    assert _history_failure_marker(error.value) == "HISTORY_DB_DAMAGED"


def test_a_history_with_damaged_pages_is_reported_as_damaged(tmp_path):
    path = tmp_path / "history.db"
    GameDatabase(path).close()
    data = bytearray(path.read_bytes())
    data[4096:] = b"\xff" * (len(data) - 4096)
    path.write_bytes(data)
    with pytest.raises(sqlite3.DatabaseError) as error:
        GameDatabase(path)
    assert _history_failure_marker(error.value) == "HISTORY_DB_DAMAGED"


def test_a_busy_history_is_tried_again_rather_than_called_damaged():
    assert (
        _history_failure_marker(sqlite3.OperationalError("database is locked")) == "HISTORY_DB_BUSY"
    )


def test_the_cause_of_a_failed_upgrade_is_found():
    def upgrade() -> None:
        try:
            raise sqlite3.DatabaseError("database disk image is malformed")
        except sqlite3.DatabaseError as error:
            raise RuntimeError("Could not create safety backup") from error

    with pytest.raises(RuntimeError) as error:
        upgrade()
    assert _history_failure_marker(error.value) == "HISTORY_DB_DAMAGED"
    assert _history_failure_marker(RuntimeError("Disk is full")) == "HISTORY_DB_UPGRADE_FAILED"


def test_a_log_folder_that_cannot_be_used_does_not_stop_the_backend(tmp_path, monkeypatch, capsys):
    blocked = tmp_path / "logs"
    blocked.write_text("a file where the folder should be")
    monkeypatch.setenv("STELLARIS_LOG_DIR", str(blocked))
    electron_main.configure_logging()
    assert "Log file unavailable" in capsys.readouterr().err
