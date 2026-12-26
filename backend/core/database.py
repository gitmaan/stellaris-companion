"""
SQLite database utilities for Stellaris Companion history (Phase 3).

Milestone 0: schema + migrations + safe initialization.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.core.chronicle_store import (
    ChronicleConflict,
    assemble_chronicle,
    chronicle_revision,
    events_between_dates,
    game_date_key,
    load_chapters_data,
    source_events,
)
from backend.core.event_display import event_display
from backend.core.events import (
    carry_met_empires,
    carry_unread_history,
    compute_events,
    drop_reading_changes,
)
from backend.core.json_utils import json_dumps
from backend.core.language import normalize_language

DEFAULT_DB_FILENAME = "stellaris_history.db"
ENV_DB_PATH = "STELLARIS_DB_PATH"
PRE_CAMPAIGN_HISTORY_SCHEMA_VERSION = 10

# Use the latest campaign turn for the chat date. An event-only chat
# falls back to the date of its latest historical question.
_ADVISOR_CONVERSATION_SELECT = """
SELECT c.*, COUNT(t.id) AS turn_count,
    COALESCE(
        (SELECT game_date FROM advisor_turns
         WHERE conversation_id = c.id
           AND json_extract(response_json, '$.chronicle_event') IS NULL
           AND game_date IS NOT NULL
         ORDER BY rowid DESC LIMIT 1),
        (SELECT game_date FROM advisor_turns
         WHERE conversation_id = c.id
           AND game_date IS NOT NULL
         ORDER BY rowid DESC LIMIT 1)
    ) AS last_game_date
FROM advisor_conversations c LEFT JOIN advisor_turns t ON t.conversation_id = c.id
"""

_TELEMETRY_METRIC_FIELDS = (
    "military_power",
    "colony_count",
    "wars_count",
    "energy_net",
    "alloys_net",
    "tech_power",
    "economy_power",
    "total_pops",
    "research_total",
    "trade_net",
)

_TIMELINE_MILESTONE_TIERS: dict[str, int] = {
    # Tier 1: galaxy-defining crises & endgame upheavals
    "crisis_defeated": 1,
    "crisis_started": 1,
    "war_in_heaven_started": 1,
    "fallen_empire_awakened": 1,
    "great_khan_spawned": 1,
    "great_khan_died": 1,
    # Tier 2: major wars, federations & exploration milestones
    "war_ended": 2,
    "war_started": 2,
    "federation_joined": 2,
    "federation_left": 2,
    "lgate_opened": 2,
    "precursor_homeworld_discovered": 2,
    # Tier 3: megastructures, ascension & galactic council
    "megastructure_construction_completed": 3,
    "megastructure_gained": 3,
    "megastructure_restored": 3,
    "ascension_perk_selected": 3,
    "galactic_community_council_joined": 3,
    "galactic_community_council_left": 3,
}

_TIMELINE_MILESTONE_EVENT_TYPES = frozenset(_TIMELINE_MILESTONE_TIERS.keys())

_CATCHUP_NOTABLE_EVENT_TYPES = _TIMELINE_MILESTONE_EVENT_TYPES | frozenset(
    {
        "alliance_formed",
        "alliance_ended",
        "crisis_level_increased",
        "megastructure_ruined",
        "ruler_changed",
        "first_contact",
        "galactic_community_joined",
        "galactic_community_left",
        "tradition_tree_completed",
        "subject_gained",
        "subject_lost",
        "became_subject",
        "freed_from_subject",
        "new_border_contact",
        "colony_count_change",
        "military_power_change",
    }
)

_CATCHUP_SESSION_GAP_SECONDS = 30 * 60
_CATCHUP_EVENTS_MAX = 12
_CHAPTER_SOURCE_EVENTS_MAX = 250


def _select_ranked_milestones(
    milestones: list[dict[str, Any]], max_items: int = 40
) -> tuple[list[dict[str, Any]], bool]:
    """Keep the highest-importance milestones up to `max_items`, preserving chronological order."""
    if len(milestones) <= max_items:
        return list(milestones), False
    indexed = list(enumerate(milestones))
    by_tier: dict[int, list[tuple[int, dict[str, Any]]]] = {1: [], 2: [], 3: []}
    for idx, item in indexed:
        tier = _TIMELINE_MILESTONE_TIERS.get(str(item.get("event_type") or ""), 3)
        by_tier.setdefault(tier, []).append((idx, item))

    selected: list[tuple[int, dict[str, Any]]] = []
    remaining = max_items
    for tier in sorted(by_tier.keys()):
        bucket = by_tier[tier]
        if not bucket or remaining <= 0:
            continue
        if len(bucket) <= remaining:
            selected.extend(bucket)
            remaining -= len(bucket)
        else:
            selected.extend(_downsample_preserving_endpoints(bucket, remaining))
            remaining = 0
            break
    selected.sort(key=lambda pair: pair[0])
    return [item for _, item in selected], True


def _select_catchup_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the most important events, the latest first among equals, in their given order."""

    def rank(index: int) -> tuple[int, int]:
        tier = _TIMELINE_MILESTONE_TIERS.get(str(events[index].get("event_type") or ""), 4)
        return tier, -index

    chosen = sorted(range(len(events)), key=rank)[:_CATCHUP_EVENTS_MAX]
    return [events[index] for index in sorted(chosen)]


def _select_chapter_events_prioritized(
    events: list[dict[str, Any]], max_items: int = _CHAPTER_SOURCE_EVENTS_MAX
) -> list[dict[str, Any]]:
    """Select up to `max_items` events, prioritizing notable events before routine ones."""
    if len(events) <= max_items:
        return list(events)
    notable_indices = [
        idx for idx, ev in enumerate(events) if ev.get("event_type") in _CATCHUP_NOTABLE_EVENT_TYPES
    ]
    if len(notable_indices) >= max_items:
        chosen = _downsample_preserving_endpoints(notable_indices, max_items)
        return [events[i] for i in chosen]
    notable_set = set(notable_indices)
    routine_indices = [idx for idx in range(len(events)) if idx not in notable_set]
    remaining = max_items - len(notable_indices)
    chosen_routine = _downsample_preserving_endpoints(routine_indices, remaining)
    combined = sorted([*notable_indices, *chosen_routine])
    return [events[i] for i in combined]


def _live_timeline_rows(
    rows: Iterable[Any],
) -> tuple[list[dict[str, Any]], set[int], set[int]]:
    """Return live dated rows, live snapshot IDs, and superseded dated snapshot IDs.

    In addition to dropping strictly later dates on rewind, when a reload rewinds back
    to an earlier date that already has same-date captures on the abandoned branch,
    same-date captures after a matching `save_hash` (or mismatched same-date branch
    captures) are also superseded so abandoned same-day events cannot leak.
    """
    all_rows = [dict(row) for row in rows]
    path: list[tuple[dict[str, Any], tuple[int, int, int]]] = []
    for row in all_rows:
        key = game_date_key(row.get("game_date"))
        if key is None:
            continue
        popped_later = False
        while path and path[-1][1] > key:
            path.pop()
            popped_later = True
        if popped_later and path and path[-1][1] == key:
            row_hash = row.get("save_hash")
            same_day_start = len(path) - 1
            while same_day_start > 0 and path[same_day_start - 1][1] == key:
                same_day_start -= 1
            if row_hash:
                match_idx: int | None = None
                for idx in range(same_day_start, len(path)):
                    if path[idx][0].get("save_hash") == row_hash:
                        match_idx = idx
                        break
                if match_idx is not None:
                    del path[match_idx + 1 :]
                else:
                    del path[same_day_start:]
            else:
                del path[same_day_start:]
        path.append((row, key))

    live_rows = [item[0] for item in path]
    live_ids = {int(row["id"]) for row in live_rows}
    superseded = {
        int(row["id"])
        for row in all_rows
        if int(row["id"]) not in live_ids and game_date_key(row.get("game_date")) is not None
    }
    return live_rows, live_ids, superseded


def _downsample_preserving_endpoints(items: list[Any], max_items: int) -> list[Any]:
    """Return at most `max_items` items evenly spaced, always keeping first and last."""
    n = len(items)
    if n <= max_items:
        return list(items)
    if max_items <= 2:
        return [items[0], items[-1]]
    indices: list[int] = []
    seen: set[int] = set()
    for i in range(max_items):
        idx = round(i * (n - 1) / (max_items - 1))
        if idx not in seen:
            seen.add(idx)
            indices.append(idx)
    if indices[-1] != n - 1:
        indices[-1] = n - 1
    return [items[idx] for idx in indices]


def _game_years_elapsed(from_date: str | None, to_date: str | None) -> float | None:
    start = game_date_key(from_date)
    end = game_date_key(to_date)
    if start is None or end is None:
        return None
    years = (end[0] - start[0]) + (end[1] - start[1]) / 12.0 + (end[2] - start[2]) / 365.0
    return max(0.0, round(years, 1))


def _excerpt_text(text: Any, max_chars: int = 240) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


class PlaythroughNotTrashedError(RuntimeError):
    """Raised when permanent deletion is requested for a non-trashed campaign."""


# Default DB retention (no user-facing knobs).
# Keep the earliest full briefing (baseline). The latest briefing is stored on the session row
# (see `sessions.latest_briefing_json`) to avoid writing a large JSON blob per snapshot.
DEFAULT_KEEP_FULL_BRIEFINGS_RECENT = 0


@dataclass(frozen=True)
class DatabaseConfig:
    path: Path


def _live_timeline(rows: Iterable[Any]) -> list[tuple[int, tuple[int, int, int]]]:
    """Return dated captures still on the played timeline, in capture order.

    Loading an older save starts a new branch: every capture dated after it is
    superseded. Dates along the returned path never decrease.
    """
    path: list[tuple[int, tuple[int, int, int]]] = []
    for row in rows:
        key = game_date_key(row["game_date"])
        if key is None:
            continue
        while path and path[-1][1] > key:
            path.pop()
        path.append((int(row["id"]), key))
    return path


def _event_snapshot_ids(event: dict[str, Any]) -> set[int]:
    ids: set[int] = set()
    # Always honor the typed SQLite column even if data_json is malformed.
    if event.get("to_snapshot_id") is not None:
        with contextlib.suppress(TypeError, ValueError):
            ids.add(int(event["to_snapshot_id"]))
    try:
        data = json.loads(event.get("data_json") or "{}")
    except (TypeError, ValueError):
        return ids
    if not isinstance(data, dict):
        return ids
    for key in ("from_snapshot_id", "to_snapshot_id"):
        with contextlib.suppress(KeyError, TypeError, ValueError):
            ids.add(int(data[key]))
    return ids


def _on_live_timeline(event: dict[str, Any], superseded: set[int]) -> bool:
    return not (superseded and _event_snapshot_ids(event) & superseded)


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve the DB path from explicit arg or environment default."""
    if db_path is None:
        env = os.environ.get(ENV_DB_PATH)
        if env:
            return Path(env).expanduser()
        return Path(DEFAULT_DB_FILENAME)
    return Path(db_path).expanduser()


class GameDatabase:
    """SQLite wrapper for game history storage (sessions/snapshots/events)."""

    def __init__(self, db_path: str | Path | None = None):
        self.path = resolve_db_path(db_path)
        if self.path != Path(":memory:"):
            self.path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            isolation_level=None,  # autocommit; we manage explicit transactions
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self.init_schema()
        # Capture the highest snapshot ID already present when this DB handle opens
        # so the first new snapshot recorded after a normal app restart establishes
        # a catch-up session checkpoint without breaking open-session reuse.
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM snapshots;"
            ).fetchone()
            self._startup_max_snapshot_id = int(row["max_id"]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executemany(sql, rows)

    @contextlib.contextmanager
    def transaction(
        self,
        *,
        immediate: bool = False,
        commit_lock: Any | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> Iterable[GameDatabase]:
        """Hold the connection lock for one explicit atomic transaction.

        ``BEGIN IMMEDIATE`` is useful for read-modify-write operations that must
        compare a revision and persist a replacement without another writer
        slipping in between those steps.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;" if immediate else "BEGIN;")
            try:
                yield self
                lock_ctx = commit_lock if commit_lock is not None else nullcontext()
                with lock_ctx:
                    if before_commit is not None:
                        before_commit()
                    self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT version FROM schema_version LIMIT 1;").fetchone()
            return int(row["version"]) if row else 0

    def _set_schema_version(self, version: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM schema_version;")
            self._conn.execute(
                "INSERT INTO schema_version (version, updated_at) VALUES (?, strftime('%s','now'));",
                (int(version),),
            )
            self._conn.execute(f"PRAGMA user_version = {int(version)};")

    def init_schema(self) -> None:
        """Create schema and apply migrations (idempotent)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute("""
                    CREATE TABLE IF NOT EXISTS schema_version (
                        version INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    """)
                # Ensure schema_version has a row (version 0) before migrations.
                row = self._conn.execute("SELECT version FROM schema_version LIMIT 1;").fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO schema_version (version, updated_at) VALUES (0, strftime('%s','now'));"
                    )
                    self._conn.execute("PRAGMA user_version = 0;")
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

        self.apply_migrations()

    def apply_migrations(self) -> None:
        migrations: dict[int, list[str]] = {
            1: [
                # Sessions: coarse-grained play sessions for an empire/save.
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    save_id TEXT NOT NULL,
                    save_path TEXT,
                    empire_name TEXT,
                    started_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    ended_at INTEGER,
                    last_game_date TEXT,
                    last_updated_at INTEGER
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_sessions_save_id ON sessions(save_id);",
                "CREATE INDEX IF NOT EXISTS idx_sessions_started_at ON sessions(started_at);",
                # Snapshots: one row per autosave (or load event).
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    captured_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    game_date TEXT,
                    save_hash TEXT,

                    -- Timeline metrics (minimal; expand in later milestones)
                    military_power INTEGER,
                    colony_count INTEGER,
                    wars_count INTEGER,
                    energy_net REAL,
                    alloys_net REAL,

                    full_briefing_json TEXT,

                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_snapshots_session_captured ON snapshots(session_id, captured_at);",
                "CREATE INDEX IF NOT EXISTS idx_snapshots_session_game_date ON snapshots(session_id, game_date);",
                "CREATE INDEX IF NOT EXISTS idx_snapshots_session_save_hash ON snapshots(session_id, save_hash);",
                # Events: derived deltas for readable history and reports.
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    captured_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    game_date TEXT,
                    event_type TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    data_json TEXT,

                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_events_session_captured ON events(session_id, captured_at);",
                "CREATE INDEX IF NOT EXISTS idx_events_session_type ON events(session_id, event_type);",
            ],
            2: [
                # Store the latest full briefing JSON on the session row (one per session),
                # so we don't write a large blob per snapshot.
                "ALTER TABLE sessions ADD COLUMN latest_briefing_json TEXT;",
                # Store a compact per-snapshot state used for event generation/reporting, even if
                # full_briefing_json is not retained.
                "ALTER TABLE snapshots ADD COLUMN event_state_json TEXT;",
            ],
            3: [
                # Chronicle cache table for LLM-generated narratives
                """
                CREATE TABLE IF NOT EXISTS cached_chronicles (
                    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
                    session_id TEXT NOT NULL,
                    chronicle_text TEXT NOT NULL,
                    chapters_json TEXT,
                    event_count INTEGER NOT NULL,
                    snapshot_count INTEGER NOT NULL,
                    generated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(session_id),
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_cached_chronicles_session ON cached_chronicles(session_id);",
            ],
            4: [
                # Add save_id for cross-session chronicle continuity
                "ALTER TABLE cached_chronicles ADD COLUMN save_id TEXT;",
                "CREATE INDEX IF NOT EXISTS idx_cached_chronicles_save ON cached_chronicles(save_id);",
            ],
            5: [
                # Per-playthrough advisor customization (player-provided prompt layer).
                "ALTER TABLE sessions ADD COLUMN advisor_custom_instructions TEXT;",
            ],
            6: [
                # Per-playthrough chronicle narrator customization (player-provided prompt layer).
                "ALTER TABLE cached_chronicles ADD COLUMN chronicle_custom_instructions TEXT;",
            ],
            7: [
                # Save-scoped compact advisor memory for cross-restart continuity.
                """
                CREATE TABLE IF NOT EXISTS advisor_memory (
                    save_id TEXT PRIMARY KEY,
                    summary_text TEXT,
                    last_game_date TEXT,
                    updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_advisor_memory_updated ON advisor_memory(updated_at);",
            ],
            8: [
                # Language-scope chronicle caches so changing UI language does not
                # reuse prose generated in a different language.
                """
                CREATE TABLE cached_chronicles_new (
                    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
                    session_id TEXT NOT NULL DEFAULT '',
                    save_id TEXT,
                    language TEXT NOT NULL DEFAULT 'en',
                    chronicle_text TEXT NOT NULL,
                    chapters_json TEXT,
                    event_count INTEGER NOT NULL,
                    snapshot_count INTEGER NOT NULL,
                    generated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    chronicle_custom_instructions TEXT
                );
                """,
                """
                INSERT INTO cached_chronicles_new
                    (id, session_id, save_id, language, chronicle_text, chapters_json,
                     event_count, snapshot_count, generated_at, chronicle_custom_instructions)
                SELECT
                    id, session_id, save_id, 'en', chronicle_text, chapters_json,
                    event_count, snapshot_count, generated_at, chronicle_custom_instructions
                FROM cached_chronicles;
                """,
                "DROP TABLE cached_chronicles;",
                "ALTER TABLE cached_chronicles_new RENAME TO cached_chronicles;",
                "CREATE INDEX IF NOT EXISTS idx_cached_chronicles_session ON cached_chronicles(session_id);",
                "CREATE INDEX IF NOT EXISTS idx_cached_chronicles_save ON cached_chronicles(save_id);",
                "CREATE INDEX IF NOT EXISTS idx_cached_chronicles_save_language ON cached_chronicles(save_id, language);",
            ],
            9: [
                # Language-scope advisor memory so prior generated advice does not
                # leak into prompts for another output language.
                """
                CREATE TABLE advisor_memory_new (
                    save_id TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'en',
                    summary_text TEXT,
                    last_game_date TEXT,
                    updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    PRIMARY KEY (save_id, language)
                );
                """,
                """
                INSERT INTO advisor_memory_new
                    (save_id, language, summary_text, last_game_date, updated_at)
                SELECT save_id, 'en', summary_text, last_game_date, updated_at
                FROM advisor_memory;
                """,
                "DROP TABLE advisor_memory;",
                "ALTER TABLE advisor_memory_new RENAME TO advisor_memory;",
                "CREATE INDEX IF NOT EXISTS idx_advisor_memory_updated ON advisor_memory(updated_at);",
            ],
            10: [
                # Additive playthrough management state. Existing Chronicle/history rows are
                # deliberately left untouched so upgrading cannot rewrite user prose.
                """
                CREATE TABLE IF NOT EXISTS playthrough_metadata (
                    save_id TEXT PRIMARY KEY,
                    display_label TEXT,
                    trashed_at INTEGER,
                    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_playthrough_metadata_trashed ON playthrough_metadata(trashed_at);",
                # Reversible backups for explicit Chronicle resets. Trash/restore never touches
                # Chronicle rows and therefore does not need a content backup.
                """
                CREATE TABLE IF NOT EXISTS chronicle_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    save_id TEXT NOT NULL,
                    language TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_chronicle_revisions_save_language ON chronicle_revisions(save_id, language, created_at DESC);",
            ],
            11: [
                # Completed Advisor exchanges are an archive, separate from bounded prompt memory.
                """
                CREATE TABLE IF NOT EXISTS advisor_conversations (
                    id TEXT PRIMARY KEY,
                    save_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_advisor_conversations_save ON advisor_conversations(save_id, updated_at DESC);",
                """
                CREATE TABLE IF NOT EXISTS advisor_turns (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL REFERENCES advisor_conversations(id) ON DELETE CASCADE,
                    save_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    language TEXT NOT NULL,
                    game_date TEXT,
                    source_hash TEXT,
                    snapshot_id INTEGER,
                    created_at REAL NOT NULL,
                    response_json TEXT NOT NULL,
                    UNIQUE(save_id, request_id)
                );
                """,
                "CREATE INDEX IF NOT EXISTS idx_advisor_turns_conversation ON advisor_turns(conversation_id, created_at);",
            ],
            12: [
                # Narrative ancestry is separate from empire-scoped snapshots, events and chats.
                """CREATE TABLE IF NOT EXISTS campaign_sources (
                    save_id TEXT PRIMARY KEY,
                    galaxy_id TEXT NOT NULL,
                    player_id INTEGER NOT NULL,
                    empire_name TEXT NOT NULL
                );""",
                "CREATE INDEX IF NOT EXISTS idx_campaign_sources_galaxy ON campaign_sources(galaxy_id);",
                """CREATE TABLE IF NOT EXISTS story_continuations (
                    save_id TEXT PRIMARY KEY,
                    predecessor_save_id TEXT,
                    anchor_snapshot_id INTEGER NOT NULL,
                    decision TEXT NOT NULL CHECK(decision IN ('continue', 'separate')),
                    revision TEXT NOT NULL,
                    history_json TEXT NOT NULL DEFAULT '[]'
                );""",
            ],
            13: [
                # Indexed event snapshot linkage, advisor turn timeline index, and
                # separate Chronicle auto-sync cooldown state (so no-op sync checks
                # never rotate revision_id).
                "ALTER TABLE events ADD COLUMN to_snapshot_id INTEGER;",
                """
                UPDATE events
                SET to_snapshot_id = CASE
                    WHEN data_json IS NOT NULL AND json_valid(data_json)
                    THEN CAST(json_extract(data_json, '$.to_snapshot_id') AS INTEGER)
                END
                WHERE to_snapshot_id IS NULL
                  AND data_json IS NOT NULL
                  AND json_valid(data_json);
                """,
                "CREATE INDEX IF NOT EXISTS idx_events_session_to_snapshot ON events(session_id, to_snapshot_id);",
                "CREATE INDEX IF NOT EXISTS idx_advisor_turns_save_created ON advisor_turns(save_id, created_at);",
                """
                CREATE TABLE IF NOT EXISTS chronicle_sync_state (
                    save_id TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'en',
                    pending_chapters INTEGER NOT NULL DEFAULT 0,
                    interval_seconds INTEGER NOT NULL DEFAULT 300,
                    next_allowed_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (save_id, language)
                );
                """,
            ],
            14: [
                # Mark snapshots whose diff-event recording failed inside a savepoint so
                # subsequent ingests can replay event detection without duplicating snapshots.
                "ALTER TABLE snapshots ADD COLUMN events_pending INTEGER NOT NULL DEFAULT 0;",
                "CREATE INDEX IF NOT EXISTS idx_snapshots_session_events_pending ON snapshots(session_id, events_pending, id);",
            ],
            15: [
                # Additive empire telemetry columns on snapshots for timeline charts
                # and deterministic session catch-up summaries, plus a persisted
                # restart checkpoint on sessions so Catch-Up survives app restarts.
                "ALTER TABLE snapshots ADD COLUMN tech_power INTEGER;",
                "ALTER TABLE snapshots ADD COLUMN economy_power INTEGER;",
                "ALTER TABLE snapshots ADD COLUMN total_pops INTEGER;",
                "ALTER TABLE snapshots ADD COLUMN research_total REAL;",
                "ALTER TABLE snapshots ADD COLUMN trade_net REAL;",
                "ALTER TABLE sessions ADD COLUMN previous_session_snapshot_id INTEGER;",
            ],
            16: [
                # Covering index for Campaign Insights. The telemetry columns are stored
                # after the large JSON columns, so reading them from the table loads every
                # snapshot's JSON.
                """
                CREATE INDEX IF NOT EXISTS idx_snapshots_timeline ON snapshots(
                    session_id, id, captured_at, game_date, save_hash,
                    military_power, colony_count, wars_count, energy_net, alloys_net,
                    tech_power, economy_power, total_pops, research_total, trade_net
                );
                """,
            ],
        }

        current = self.get_schema_version()
        target = max(migrations.keys(), default=0)
        if current >= target:
            return

        if 0 < current < PRE_CAMPAIGN_HISTORY_SCHEMA_VERSION <= target:
            self._create_pre_migration_backup(PRE_CAMPAIGN_HISTORY_SCHEMA_VERSION)

        for next_version in range(current + 1, target + 1):
            statements = migrations.get(next_version)
            if not statements:
                continue
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE;")
                try:
                    # Re-check schema_version inside the write lock so concurrent
                    # processes (e.g. Electron backend + MCP server) cannot race DDL.
                    live_row = self._conn.execute(
                        "SELECT version FROM schema_version LIMIT 1;"
                    ).fetchone()
                    live_version = int(live_row["version"]) if live_row else 0
                    if live_version >= next_version:
                        self._conn.execute("COMMIT;")
                        continue

                    existing_event_cols: set[str] | None = None
                    if next_version == 13:
                        existing_event_cols = {
                            str(row["name"])
                            for row in self._conn.execute("PRAGMA table_info(events);").fetchall()
                        }
                    existing_snapshot_cols: set[str] | None = None
                    existing_session_cols: set[str] | None = None
                    if next_version in (14, 15):
                        existing_snapshot_cols = {
                            str(row["name"])
                            for row in self._conn.execute(
                                "PRAGMA table_info(snapshots);"
                            ).fetchall()
                        }
                        existing_session_cols = {
                            str(row["name"])
                            for row in self._conn.execute("PRAGMA table_info(sessions);").fetchall()
                        }

                    for stmt in statements:
                        if (
                            next_version == 13
                            and existing_event_cols is not None
                            and "ADD COLUMN to_snapshot_id" in stmt
                            and "to_snapshot_id" in existing_event_cols
                        ):
                            continue
                        if next_version in (14, 15) and "ADD COLUMN " in stmt:
                            col_name = stmt.split("ADD COLUMN ", 1)[1].split()[0].strip()
                            if (
                                "ALTER TABLE snapshots " in stmt
                                and existing_snapshot_cols is not None
                                and col_name in existing_snapshot_cols
                            ):
                                continue
                            if (
                                "ALTER TABLE sessions " in stmt
                                and existing_session_cols is not None
                                and col_name in existing_session_cols
                            ):
                                continue
                        self._conn.execute(stmt)
                    if next_version == 12:
                        from backend.core.story_continuity import backfill_campaign_sources

                        backfill_campaign_sources(self)
                    self._set_schema_version(next_version)
                    self._conn.execute("COMMIT;")
                except Exception:
                    self._conn.execute("ROLLBACK;")
                    raise

    def _create_pre_migration_backup(self, target_version: int) -> Path | None:
        """Create and verify a WAL-safe backup before campaign-history migration.

        A failed safety backup must stop the migration. Continuing would make the
        nominally additive upgrade harder to recover from if the host is already
        experiencing a full disk, permissions issue, or SQLite corruption.
        """
        if self.path == Path(":memory:"):
            return None
        backup_path = self.path.with_name(f"{self.path.name}.pre-v{int(target_version)}.backup")
        if backup_path.exists():
            try:
                existing_conn = sqlite3.connect(str(backup_path))
                try:
                    integrity = existing_conn.execute("PRAGMA integrity_check;").fetchone()
                    ver_row = existing_conn.execute(
                        "SELECT version FROM schema_version LIMIT 1;"
                    ).fetchone()
                    if (
                        integrity is not None
                        and str(integrity[0]).lower() == "ok"
                        and ver_row is not None
                        and 0 < int(ver_row[0]) < int(target_version)
                    ):
                        return backup_path
                finally:
                    existing_conn.close()
            except Exception:
                pass

        pending_path = backup_path.with_name(f".{backup_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            backup_conn = sqlite3.connect(str(pending_path))
            try:
                with self._lock:
                    self._conn.backup(backup_conn)
                integrity = backup_conn.execute("PRAGMA integrity_check;").fetchone()
                if integrity is None or str(integrity[0]).lower() != "ok":
                    detail = str(integrity[0]) if integrity else "no integrity result"
                    raise sqlite3.DatabaseError(f"backup integrity check failed: {detail}")
                ver_row = backup_conn.execute(
                    "SELECT version FROM schema_version LIMIT 1;"
                ).fetchone()
                backed_up_version = int(ver_row[0]) if ver_row is not None else 0
            finally:
                backup_conn.close()
            if backed_up_version >= int(target_version):
                # Another process completed the migration first; never overwrite an existing pre-upgrade backup.
                with contextlib.suppress(OSError):
                    pending_path.unlink()
                return backup_path if backup_path.exists() else None
            os.replace(pending_path, backup_path)
            return backup_path
        except Exception as exc:
            with contextlib.suppress(OSError):
                pending_path.unlink()
            raise RuntimeError(
                "Could not create and verify the campaign-history safety backup. "
                "The database upgrade was stopped before changing existing campaign data. "
                "Check available disk space and app-data folder permissions, then reopen the app."
            ) from exc

    # --- Phase 3 Milestone 1: sessions + snapshot writes ---

    def get_active_session_id(self, save_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id
                FROM sessions
                WHERE save_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC
                LIMIT 1;
                """,
                (save_id,),
            ).fetchone()
            return str(row["id"]) if row else None

    def create_session(
        self,
        *,
        save_id: str,
        save_path: str | None = None,
        empire_name: str | None = None,
        last_game_date: str | None = None,
    ) -> str:
        session_id = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (id, save_id, save_path, empire_name, last_game_date, last_updated_at)
                VALUES (?, ?, ?, ?, ?, strftime('%s','now'));
                """,
                (session_id, save_id, save_path, empire_name, last_game_date),
            )
        return session_id

    def get_or_create_active_session(
        self,
        *,
        save_id: str,
        save_path: str | None = None,
        empire_name: str | None = None,
        last_game_date: str | None = None,
    ) -> str:
        existing = self.get_active_session_id(save_id)
        if existing:
            self.update_session(
                session_id=existing,
                save_path=save_path,
                empire_name=empire_name,
                last_game_date=last_game_date,
            )
            return existing
        return self.create_session(
            save_id=save_id,
            save_path=save_path,
            empire_name=empire_name,
            last_game_date=last_game_date,
        )

    def update_session(
        self,
        *,
        session_id: str,
        save_path: str | None = None,
        empire_name: str | None = None,
        last_game_date: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions
                SET
                    save_path = COALESCE(?, save_path),
                    empire_name = COALESCE(?, empire_name),
                    last_game_date = COALESCE(?, last_game_date),
                    last_updated_at = strftime('%s','now')
                WHERE id = ?;
                """,
                (save_path, empire_name, last_game_date, session_id),
            )

    def update_session_latest_briefing(
        self,
        *,
        session_id: str,
        latest_briefing_json: str,
        last_game_date: str | None = None,
    ) -> None:
        """Persist the latest full briefing JSON for a session (single row overwrite).

        This is used as the primary persistence mechanism for precomputed ask mode
        across restarts, without storing a large blob on every snapshot row.
        """
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions
                SET
                    latest_briefing_json = ?,
                    last_game_date = COALESCE(?, last_game_date),
                    last_updated_at = strftime('%s','now')
                WHERE id = ?;
                """,
                (latest_briefing_json, last_game_date, session_id),
            )

    def get_session_advisor_custom(self, *, session_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT advisor_custom_instructions
                FROM sessions
                WHERE id = ?
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return None
            value = row["advisor_custom_instructions"]
            return str(value) if isinstance(value, str) and value.strip() else None

    def update_session_advisor_custom(self, *, session_id: str, text: str | None) -> None:
        value = (text or "").strip()
        value = value[:300]
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions
                SET
                    advisor_custom_instructions = ?,
                    last_updated_at = strftime('%s','now')
                WHERE id = ?;
                """,
                (value if value else None, session_id),
            )

    def backfill_session_latest_briefing_from_snapshots(self, *, session_id: str) -> bool:
        """Populate sessions.latest_briefing_json from the newest snapshot full briefing (best-effort).

        This is used when upgrading older DBs that stored full_briefing_json on snapshot rows.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT full_briefing_json, game_date
                FROM snapshots
                WHERE session_id = ?
                  AND full_briefing_json IS NOT NULL
                  AND full_briefing_json != ''
                ORDER BY captured_at DESC, id DESC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return False
            latest_json = row["full_briefing_json"]
            if not latest_json:
                return False
            self._conn.execute(
                """
                UPDATE sessions
                SET
                    latest_briefing_json = ?,
                    last_game_date = COALESCE(?, last_game_date),
                    last_updated_at = strftime('%s','now')
                WHERE id = ?;
                """,
                (str(latest_json), row["game_date"], session_id),
            )
            return True

    def backfill_latest_briefings_all_sessions(self, *, limit_sessions: int = 500) -> int:
        """Backfill sessions.latest_briefing_json for many sessions (best-effort)."""
        lim = max(1, min(int(limit_sessions), 5000))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id
                FROM sessions
                WHERE latest_briefing_json IS NULL OR latest_briefing_json = ''
                ORDER BY COALESCE(last_updated_at, started_at) DESC
                LIMIT ?;
                """,
                (lim,),
            ).fetchall()
        updated = 0
        for r in rows:
            sid = str(r["id"])
            try:
                if self.backfill_session_latest_briefing_from_snapshots(session_id=sid):
                    updated += 1
            except Exception:
                continue
        return updated

    def get_latest_session_briefing_json(self, *, session_id: str) -> str | None:
        """Return the latest full briefing JSON stored on the session row."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT latest_briefing_json
                FROM sessions
                WHERE id = ?
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return None
            value = row["latest_briefing_json"]
            return str(value) if value else None

    def get_latest_session_briefing_json_any(self) -> str | None:
        """Return the latest full briefing JSON across all sessions (best-effort)."""
        with self._lock:
            row = self._conn.execute("""
                SELECT latest_briefing_json
                FROM sessions
                WHERE latest_briefing_json IS NOT NULL AND latest_briefing_json != ''
                ORDER BY COALESCE(last_updated_at, started_at) DESC
                LIMIT 1;
                """).fetchone()
            if not row:
                return None
            value = row["latest_briefing_json"]
            return str(value) if value else None

    def get_latest_snapshot_identity(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, captured_at, game_date, save_hash
                FROM snapshots
                WHERE session_id = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_snapshot_full_briefing_json(self, *, session_id: str) -> str | None:
        """Return the most recent snapshot JSON for a session (newest-first)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT full_briefing_json
                FROM snapshots
                WHERE session_id = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return None
            value = row["full_briefing_json"]
            return str(value) if value else None

    def get_latest_snapshot_full_briefing_json_any(self) -> str | None:
        """Return the most recent snapshot JSON across all sessions."""
        with self._lock:
            row = self._conn.execute("""
                SELECT full_briefing_json
                FROM snapshots
                WHERE full_briefing_json IS NOT NULL AND full_briefing_json != ''
                ORDER BY captured_at DESC, id DESC
                LIMIT 1;
                """).fetchone()
            if not row:
                return None
            value = row["full_briefing_json"]
            return str(value) if value else None

    def insert_snapshot(
        self,
        *,
        session_id: str,
        game_date: str | None,
        save_hash: str | None,
        military_power: int | None,
        colony_count: int | None,
        wars_count: int | None,
        energy_net: float | None,
        alloys_net: float | None,
        full_briefing_json: str | None,
        event_state_json: str | None,
        tech_power: int | None = None,
        economy_power: int | None = None,
        total_pops: int | None = None,
        research_total: float | None = None,
        trade_net: float | None = None,
    ) -> int:
        with self._lock:
            prev_row = self._conn.execute(
                "SELECT id FROM snapshots WHERE session_id = ? ORDER BY id DESC LIMIT 1;",
                (session_id,),
            ).fetchone()
            prev_latest_id = int(prev_row["id"]) if prev_row else None
            cur = self._conn.execute(
                """
                INSERT INTO snapshots (
                    session_id,
                    game_date,
                    save_hash,
                    military_power,
                    colony_count,
                    wars_count,
                    energy_net,
                    alloys_net,
                    tech_power,
                    economy_power,
                    total_pops,
                    research_total,
                    trade_net,
                    full_briefing_json,
                    event_state_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    session_id,
                    game_date,
                    save_hash,
                    military_power,
                    colony_count,
                    wars_count,
                    energy_net,
                    alloys_net,
                    tech_power,
                    economy_power,
                    total_pops,
                    research_total,
                    trade_net,
                    full_briefing_json,
                    event_state_json,
                ),
            )
            new_id = int(cur.lastrowid)
            if (
                prev_latest_id is not None
                and self._startup_max_snapshot_id > 0
                and prev_latest_id <= self._startup_max_snapshot_id
            ):
                self._conn.execute(
                    "UPDATE sessions SET previous_session_snapshot_id = ? WHERE id = ?;",
                    (prev_latest_id, session_id),
                )
            return new_id

    def _backfill_snapshot_telemetry(
        self,
        *,
        snapshot_id: int,
        wars_count: int | None,
        tech_power: int | None,
        economy_power: int | None,
        total_pops: int | None,
        research_total: float | None,
        trade_net: float | None,
    ) -> None:
        if all(
            v is None
            for v in (
                wars_count,
                tech_power,
                economy_power,
                total_pops,
                research_total,
                trade_net,
            )
        ):
            return
        with self._lock:
            self._conn.execute(
                """
                UPDATE snapshots
                SET
                    wars_count = COALESCE(wars_count, ?),
                    tech_power = COALESCE(tech_power, ?),
                    economy_power = COALESCE(economy_power, ?),
                    total_pops = COALESCE(total_pops, ?),
                    research_total = COALESCE(research_total, ?),
                    trade_net = COALESCE(trade_net, ?)
                WHERE id = ?;
                """,
                (
                    wars_count,
                    tech_power,
                    economy_power,
                    total_pops,
                    research_total,
                    trade_net,
                    int(snapshot_id),
                ),
            )

    def _refresh_reading_after_update(
        self,
        *,
        snapshot_id: int,
        event_state_json: str,
        save_hash: str | None,
        **metrics: float | None,
    ) -> bool:
        """Correct the latest snapshot when an updated app reads its save again.

        A second snapshot for the same date would show every corrected number as a
        change in the campaign: as events, and in "Since you last played". Returns
        False when they are two saves: the same version read both, or something
        happened between them that no reading correction explains.
        """
        row = self.get_snapshot_row(snapshot_id) or {}
        try:
            stored = json.loads(row.get("event_state_json") or "{}")
            state = json.loads(event_state_json)
        except ValueError:
            return False
        if not isinstance(stored, dict) or not isinstance(state, dict):
            return False
        if not stored or stored.get("reading_version") == state.get("reading_version"):
            return False

        stored, state = carry_unread_history(stored, state)
        state = carry_met_empires(stored, state)
        changes = compute_events(
            prev=stored, curr=state, from_snapshot_id=snapshot_id, to_snapshot_id=snapshot_id
        )
        if drop_reading_changes(changes):
            return False
        if "chronicle_context" in stored:
            state["chronicle_context"] = stored["chronicle_context"]
        # A value the save no longer yields keeps its earlier reading.
        columns = {name: value for name, value in metrics.items() if value is not None}
        columns |= {"save_hash": save_hash, "event_state_json": json_dumps(state)}
        with self._lock:
            self._conn.execute(
                f"UPDATE snapshots SET {', '.join(f'{name} = ?' for name in columns)} WHERE id = ?;",
                (*columns.values(), snapshot_id),
            )
        return True

    def insert_snapshot_if_new(
        self,
        *,
        session_id: str,
        game_date: str | None,
        save_hash: str | None,
        legacy_save_hash: str | None = None,
        military_power: int | None,
        colony_count: int | None,
        wars_count: int | None,
        energy_net: float | None,
        alloys_net: float | None,
        full_briefing_json: str | None,
        event_state_json: str | None,
        tech_power: int | None = None,
        economy_power: int | None = None,
        total_pops: int | None = None,
        research_total: float | None = None,
        trade_net: float | None = None,
    ) -> tuple[bool, int | None]:
        latest = self.get_latest_snapshot_identity(session_id)
        if latest:
            latest_hash = latest.get("save_hash")
            latest_date = latest.get("game_date")
            if save_hash and (
                latest_hash == save_hash
                or (
                    legacy_save_hash
                    and latest_hash == legacy_save_hash
                    and (not game_date or latest_date == game_date)
                )
            ):
                # Reprocessing a matching pre-v14 row backfills newly tracked NULL
                # telemetry columns without creating a duplicate historical snapshot.
                self._backfill_snapshot_telemetry(
                    snapshot_id=int(latest["id"]),
                    wars_count=wars_count,
                    tech_power=tech_power,
                    economy_power=economy_power,
                    total_pops=total_pops,
                    research_total=research_total,
                    trade_net=trade_net,
                )
                # Keep session recency metadata moving forward even when
                # dedupe drops a duplicate snapshot row.
                if game_date:
                    self.update_session(session_id=session_id, last_game_date=game_date)
                return False, None
            if (save_hash is None) and game_date and latest_date == game_date:
                self._backfill_snapshot_telemetry(
                    snapshot_id=int(latest["id"]),
                    wars_count=wars_count,
                    tech_power=tech_power,
                    economy_power=economy_power,
                    total_pops=total_pops,
                    research_total=research_total,
                    trade_net=trade_net,
                )
                self.update_session(session_id=session_id, last_game_date=game_date)
                return False, None
            if (
                event_state_json
                and game_date_key(game_date) is not None
                and game_date_key(latest_date) == game_date_key(game_date)
                and self._refresh_reading_after_update(
                    snapshot_id=int(latest["id"]),
                    event_state_json=event_state_json,
                    save_hash=save_hash,
                    military_power=military_power,
                    colony_count=colony_count,
                    wars_count=wars_count,
                    energy_net=energy_net,
                    alloys_net=alloys_net,
                    tech_power=tech_power,
                    economy_power=economy_power,
                    total_pops=total_pops,
                    research_total=research_total,
                    trade_net=trade_net,
                )
            ):
                self.update_session(session_id=session_id, last_game_date=game_date)
                return False, None

        # Retain the small Chronicle context at every dated snapshot. Full briefings
        # remain baseline-only; legacy rows without this context are not backfilled.
        if full_briefing_json:
            from backend.core.chronicle_store import compact_chronicle_context

            try:
                state = json.loads(event_state_json or "{}")
                briefing = json.loads(full_briefing_json)
                if isinstance(state, dict) and isinstance(briefing, dict):
                    state["chronicle_context"] = compact_chronicle_context(briefing)
                    event_state_json = json_dumps(state)
            except (ValueError, TypeError):
                pass

        # Only keep a full per-snapshot briefing for the baseline snapshot (first one in session).
        baseline_full = full_briefing_json if latest is None else None

        snapshot_id = self.insert_snapshot(
            session_id=session_id,
            game_date=game_date,
            save_hash=save_hash,
            military_power=military_power,
            colony_count=colony_count,
            wars_count=wars_count,
            energy_net=energy_net,
            alloys_net=alloys_net,
            tech_power=tech_power,
            economy_power=economy_power,
            total_pops=total_pops,
            research_total=research_total,
            trade_net=trade_net,
            full_briefing_json=baseline_full,
            event_state_json=event_state_json,
        )
        self.update_session(session_id=session_id, last_game_date=game_date)
        return True, snapshot_id

    def enforce_full_briefing_retention(
        self,
        *,
        session_id: str,
        keep_recent: int = DEFAULT_KEEP_FULL_BRIEFINGS_RECENT,
        keep_first: bool = True,
    ) -> int:
        """Keep disk bounded by clearing full briefing JSON on older snapshots.

        This preserves lightweight metric rows and derived events, but removes large
        per-snapshot JSON blobs except for:
          - the earliest snapshot (baseline), if keep_first=True
          - the most recent `keep_recent` snapshots
        """
        keep_n = max(0, min(int(keep_recent), 500))

        ids_to_keep: set[int] = set()
        with self._lock:
            if keep_first:
                first = self._conn.execute(
                    """
                    SELECT id
                    FROM snapshots
                    WHERE session_id = ?
                      AND full_briefing_json IS NOT NULL
                      AND full_briefing_json != ''
                    ORDER BY captured_at ASC, id ASC
                    LIMIT 1;
                    """,
                    (session_id,),
                ).fetchone()
                if first:
                    ids_to_keep.add(int(first["id"]))

            if keep_n > 0:
                rows = self._conn.execute(
                    """
                    SELECT id
                    FROM snapshots
                    WHERE session_id = ?
                      AND full_briefing_json IS NOT NULL
                      AND full_briefing_json != ''
                    ORDER BY captured_at DESC, id DESC
                    LIMIT ?;
                    """,
                    (session_id, keep_n),
                ).fetchall()
                ids_to_keep.update(int(r["id"]) for r in rows)

            if not ids_to_keep:
                cur = self._conn.execute(
                    """
                    UPDATE snapshots
                    SET full_briefing_json = NULL
                    WHERE session_id = ?
                      AND full_briefing_json IS NOT NULL
                      AND full_briefing_json != '';
                    """,
                    (session_id,),
                )
                return int(cur.rowcount or 0)

            placeholders = ",".join(["?"] * len(ids_to_keep))
            params: list[Any] = [session_id, *sorted(ids_to_keep)]
            cur = self._conn.execute(
                f"""
                UPDATE snapshots
                SET full_briefing_json = NULL
                WHERE session_id = ?
                  AND full_briefing_json IS NOT NULL
                  AND full_briefing_json != ''
                  AND id NOT IN ({placeholders});
                """,
                tuple(params),
            )
            return int(cur.rowcount or 0)

    def enforce_full_briefing_retention_all_sessions(
        self,
        *,
        keep_recent: int = DEFAULT_KEEP_FULL_BRIEFINGS_RECENT,
        keep_first: bool = True,
        limit_sessions: int = 500,
    ) -> int:
        """Best-effort maintenance: apply full-briefing retention to many sessions.

        This helps older DBs that accumulated per-snapshot full JSON before retention rules
        were tightened.
        """
        lim = max(1, min(int(limit_sessions), 5000))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id
                FROM sessions
                ORDER BY COALESCE(last_updated_at, started_at) DESC
                LIMIT ?;
                """,
                (lim,),
            ).fetchall()
        total_cleared = 0
        for r in rows:
            sid = str(r["id"])
            try:
                total_cleared += self.enforce_full_briefing_retention(
                    session_id=sid,
                    keep_recent=keep_recent,
                    keep_first=keep_first,
                )
            except Exception:
                continue
        return total_cleared

    def maybe_checkpoint_wal(self, *, threshold_bytes: int = 64 * 1024 * 1024) -> bool:
        """Checkpoint+truncate WAL when it grows too large (best-effort)."""
        if self.path == Path(":memory:"):
            return False
        try:
            wal_path = Path(str(self.path) + "-wal")
            if not wal_path.exists():
                return False
            if wal_path.stat().st_size < int(threshold_bytes):
                return False
        except Exception:
            return False

        try:
            with self._lock:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            return True
        except Exception:
            return False

    def get_db_stats(self) -> dict[str, Any]:
        """Return small DB stats for status reporting."""
        if self.path == Path(":memory:"):
            return {"path": ":memory:", "bytes": 0}
        try:
            db_path = self.path
            sizes: dict[str, int] = {}
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(db_path) + suffix)
                try:
                    st = os.stat(p)
                except FileNotFoundError:
                    continue
                sizes[suffix or "db"] = int(st.st_size)
                total += int(st.st_size)
            return {"path": str(db_path), "bytes": total, "files": sizes}
        except Exception:
            return {"path": str(self.path), "bytes": None}

    def end_session(self, *, session_id: str, ended_at: int | None = None) -> None:
        """Mark a session as ended."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE sessions
                SET
                    ended_at = COALESCE(?, strftime('%s','now')),
                    last_updated_at = strftime('%s','now')
                WHERE id = ? AND ended_at IS NULL;
                """,
                (ended_at, session_id),
            )

    def end_active_sessions_for_save(
        self, *, save_id: str, ended_at: int | None = None
    ) -> list[str]:
        """End any active sessions for a given save_id (should normally be 0 or 1)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id
                FROM sessions
                WHERE save_id = ? AND ended_at IS NULL
                ORDER BY started_at DESC;
                """,
                (save_id,),
            ).fetchall()
            session_ids = [str(r["id"]) for r in rows]
            for sid in session_ids:
                self._conn.execute(
                    """
                    UPDATE sessions
                    SET
                        ended_at = COALESCE(?, strftime('%s','now')),
                        last_updated_at = strftime('%s','now')
                    WHERE id = ? AND ended_at IS NULL;
                    """,
                    (ended_at, sid),
                )
            return session_ids

    def get_session_snapshot_stats(self, session_id: str) -> dict[str, Any]:
        """Get basic snapshot stats for a session (count and date range)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS snapshot_count,
                    MIN(game_date) AS first_game_date,
                    MAX(game_date) AS last_game_date
                FROM snapshots
                WHERE session_id = ?;
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return {
                    "snapshot_count": 0,
                    "first_game_date": None,
                    "last_game_date": None,
                }
            return {
                "snapshot_count": int(row["snapshot_count"]),
                "first_game_date": row["first_game_date"],
                "last_game_date": row["last_game_date"],
            }

    # --- Phase 3 Milestone 3: events ---

    def get_snapshot_row(self, snapshot_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, session_id, captured_at, game_date, save_hash,
                       military_power, colony_count, wars_count, energy_net, alloys_net,
                       tech_power, economy_power, total_pops, research_total, trade_net,
                       full_briefing_json, event_state_json, events_pending
                FROM snapshots
                WHERE id = ?;
                """,
                (int(snapshot_id),),
            ).fetchone()
            return dict(row) if row else None

    def set_snapshot_events_pending(self, *, snapshot_id: int, pending: bool | int) -> None:
        """Set the pending retry counter for a snapshot (0 = resolved, >=1 = failed attempts)."""
        value = int(pending) if not isinstance(pending, bool) else (1 if pending else 0)
        with self._lock:
            self._conn.execute(
                "UPDATE snapshots SET events_pending = ? WHERE id = ?;",
                (max(0, value), int(snapshot_id)),
            )

    def increment_snapshot_events_pending(self, *, snapshot_id: int) -> int:
        """Increment a snapshot's failed event-recording attempt count and return the new total."""
        with self._lock:
            self._conn.execute(
                "UPDATE snapshots SET events_pending = events_pending + 1 WHERE id = ?;",
                (int(snapshot_id),),
            )
            row = self._conn.execute(
                "SELECT events_pending FROM snapshots WHERE id = ?;",
                (int(snapshot_id),),
            ).fetchone()
            return int(row["events_pending"]) if row else 0

    def get_pending_event_snapshots(
        self,
        *,
        session_id: str,
        max_attempts: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return snapshots in capture order for one session whose diff-event recording needs retry."""
        with self._lock:
            if max_attempts is not None:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, captured_at, game_date, full_briefing_json,
                           event_state_json, events_pending
                    FROM snapshots
                    WHERE session_id = ? AND events_pending > 0 AND events_pending < ?
                    ORDER BY id ASC;
                    """,
                    (session_id, int(max_attempts)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, captured_at, game_date, full_briefing_json,
                           event_state_json, events_pending
                    FROM snapshots
                    WHERE session_id = ? AND events_pending > 0
                    ORDER BY id ASC;
                    """,
                    (session_id,),
                ).fetchall()
            return [dict(row) for row in rows]

    def get_pending_event_snapshots_for_save(
        self,
        *,
        save_id: str,
        max_attempts: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return snapshots across all sessions of a campaign whose event recording needs retry."""
        with self._lock:
            if max_attempts is not None:
                rows = self._conn.execute(
                    """
                    SELECT sn.id, sn.session_id, sn.captured_at, sn.game_date,
                           sn.full_briefing_json, sn.event_state_json, sn.events_pending
                    FROM snapshots sn
                    JOIN sessions s ON s.id = sn.session_id
                    WHERE s.save_id = ? AND sn.events_pending > 0 AND sn.events_pending < ?
                    ORDER BY sn.id ASC;
                    """,
                    (save_id, int(max_attempts)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT sn.id, sn.session_id, sn.captured_at, sn.game_date,
                           sn.full_briefing_json, sn.event_state_json, sn.events_pending
                    FROM snapshots sn
                    JOIN sessions s ON s.id = sn.session_id
                    WHERE s.save_id = ? AND sn.events_pending > 0
                    ORDER BY sn.id ASC;
                    """,
                    (save_id,),
                ).fetchall()
            return [dict(row) for row in rows]

    def has_pending_events_through(
        self,
        *,
        save_id: str,
        upper_snapshot_id: int | None = None,
        max_attempts: int = 5,
    ) -> bool:
        """True if any live snapshot on the campaign timeline up to ``upper_snapshot_id`` has pending events."""
        path, _ = self.get_snapshot_timeline(save_id=save_id, upper_snapshot_id=upper_snapshot_id)
        live_ids = {snap_id for snap_id, _ in path}
        if not live_ids:
            return False
        pending_rows = self.get_pending_event_snapshots_for_save(
            save_id=save_id, max_attempts=max_attempts
        )
        return any(int(row["id"]) in live_ids for row in pending_rows)

    def get_live_event_watermark(
        self,
        *,
        save_id: str,
        upper_snapshot_id: int | None = None,
    ) -> tuple[int, int]:
        """Return ``(event_count, max_event_id)`` for live campaign events up to ``upper_snapshot_id``."""
        events = self.get_events_in_snapshot_range(
            save_id=save_id,
            from_snapshot_id=None,
            to_snapshot_id=upper_snapshot_id,
        )
        if not events:
            return (0, 0)
        return (len(events), max(int(e["id"]) for e in events if e.get("id") is not None))

    def get_live_snapshot_by_id(self, *, save_id: str, snapshot_id: int) -> dict[str, Any] | None:
        """Return snapshot metadata if it belongs to ``save_id`` and sits on the dated live timeline."""
        sid = int(snapshot_id)
        path, _ = self.get_snapshot_timeline(save_id=save_id)
        live_ids = {snap_id for snap_id, _ in path}
        if sid not in live_ids:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sn.id, sn.game_date, sn.captured_at
                FROM snapshots sn
                JOIN sessions s ON s.id = sn.session_id
                WHERE s.save_id = ? AND sn.id = ?;
                """,
                (save_id, sid),
            ).fetchone()
            return dict(row) if row else None

    def _store_event_history(self, snapshot_id: int, history: Any) -> None:
        """Replace the history a stored snapshot is compared by."""
        with self._lock:
            row = self._conn.execute(
                "SELECT event_state_json FROM snapshots WHERE id = ?;", (snapshot_id,)
            ).fetchone()
            try:
                state = json.loads((row["event_state_json"] if row else None) or "{}")
            except ValueError:
                return
            if not isinstance(state, dict):
                return
            state["history"] = history if isinstance(history, dict) else {}
            self._conn.execute(
                "UPDATE snapshots SET event_state_json = ? WHERE id = ?;",
                (json_dumps(state), snapshot_id),
            )

    def get_snapshot_timeline(
        self,
        *,
        save_id: str | None = None,
        session_id: str | None = None,
        upper_snapshot_id: int | None = None,
    ) -> tuple[list[tuple[int, tuple[int, int, int]]], set[int]]:
        """Return the live timeline as of a capture, and the dated captures it superseded."""
        if session_id is not None:
            scope, params = "sn.session_id = ?", [session_id]
        else:
            scope, params = "s.save_id = ?", [save_id]
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT sn.id, sn.game_date
                FROM snapshots sn JOIN sessions s ON s.id = sn.session_id
                WHERE {scope} AND (? IS NULL OR sn.id <= ?)
                ORDER BY sn.id ASC;
                """,
                (*params, upper_snapshot_id, upper_snapshot_id),
            ).fetchall()
        path = _live_timeline(rows)
        live = {snapshot_id for snapshot_id, _ in path}
        superseded = {
            int(row["id"])
            for row in rows
            if int(row["id"]) not in live and game_date_key(row["game_date"]) is not None
        }
        return path, superseded

    def get_previous_snapshot_id(self, *, session_id: str, before_snapshot_id: int) -> int | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id
                FROM snapshots
                WHERE session_id = ? AND id < ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (session_id, int(before_snapshot_id)),
            ).fetchone()
            return int(row["id"]) if row else None

    def insert_events(
        self,
        *,
        session_id: str,
        captured_at: int | None,
        game_date: str | None,
        events: list[dict[str, Any]],
    ) -> int:
        if not events:
            return 0
        rows = []
        for e in events:
            data = e.get("data") if isinstance(e.get("data"), dict) else {}
            to_snap_raw = data.get("to_snapshot_id")
            to_snapshot_id: int | None = None
            if to_snap_raw is not None:
                with contextlib.suppress(ValueError, TypeError):
                    to_snapshot_id = int(to_snap_raw)
            rows.append(
                (
                    session_id,
                    int(captured_at) if captured_at is not None else None,
                    game_date,
                    e["event_type"],
                    e["summary"],
                    json_dumps(data),
                    to_snapshot_id,
                )
            )
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO events (
                    session_id, captured_at, game_date, event_type, summary, data_json, to_snapshot_id
                )
                VALUES (?, COALESCE(?, strftime('%s','now')), ?, ?, ?, ?, ?);
                """,
                rows,
            )
        return len(rows)

    def _carry_met_empires_into_session(
        self, *, session_id: str, snapshot_id: int, briefing: dict[str, Any]
    ) -> None:
        """Start a session knowing the empires met earlier in the campaign."""
        from backend.core.history import build_event_state_from_briefing

        save_id = self.get_save_id_for_session(session_id)
        if not save_id:
            return
        path, _ = self.get_snapshot_timeline(save_id=save_id, upper_snapshot_id=snapshot_id)
        if len(path) < 2 or path[-1][0] != snapshot_id:
            return
        row = self.get_snapshot_row(path[-2][0]) or {}
        try:
            earlier = json.loads(row.get("event_state_json") or "{}")
        except ValueError:
            return
        state = build_event_state_from_briefing(briefing)
        carried = carry_met_empires(earlier if isinstance(earlier, dict) else {}, state)
        if carried is not state:
            self._store_event_history(snapshot_id, carried["history"])

    def record_events_for_new_snapshot(
        self,
        *,
        session_id: str,
        snapshot_id: int,
        current_briefing: dict[str, Any],
    ) -> int:
        """Compute and store events for a newly inserted snapshot.

        The baseline is the previous snapshot on this capture's timeline in the
        same session. After loading an older save, that is the latest capture at
        or before its date, never the abandoned future captured just before it.
        """
        path, _ = self.get_snapshot_timeline(
            session_id=session_id, upper_snapshot_id=int(snapshot_id)
        )
        if path and path[-1][0] == int(snapshot_id):
            prev_id = path[-2][0] if len(path) > 1 else None
        else:
            # Undated captures have no timeline position; keep capture order.
            prev_id = self.get_previous_snapshot_id(
                session_id=session_id, before_snapshot_id=int(snapshot_id)
            )
        if prev_id is None:
            self._carry_met_empires_into_session(
                session_id=session_id, snapshot_id=int(snapshot_id), briefing=current_briefing
            )
            return 0

        prev_row = self.get_snapshot_row(prev_id)
        curr_row = self.get_snapshot_row(int(snapshot_id))
        if not prev_row or not curr_row:
            return 0

        prev_state_json = prev_row.get("event_state_json") or prev_row.get("full_briefing_json")
        if not isinstance(prev_state_json, str) or not prev_state_json:
            return 0
        try:
            prev_briefing = json.loads(prev_state_json)
        except Exception:
            return 0

        # Compute current state from the live briefing (avoid depending on persisted JSON).
        try:
            from backend.core.history import build_event_state_from_briefing

            curr_state = build_event_state_from_briefing(current_briefing)
        except Exception:
            curr_state = current_briefing

        prev_state = prev_briefing if isinstance(prev_briefing, dict) else {}
        curr_state = curr_state if isinstance(curr_state, dict) else {}
        prev_state, carried_state = carry_unread_history(prev_state, curr_state)
        carried_state = carry_met_empires(prev_state, carried_state)
        if carried_state is not curr_state:
            # Keep the last reading with this snapshot, so the next save is
            # compared with it and not with a gap.
            self._store_event_history(int(snapshot_id), carried_state.get("history"))
            curr_state = carried_state

        detected = compute_events(
            prev=prev_state,
            curr=curr_state,
            from_snapshot_id=int(prev_id),
            to_snapshot_id=int(snapshot_id),
        )
        # The stored state names the version that read the save. A retried snapshot
        # can have been read before the update that is running now.
        try:
            stored_state = json.loads(curr_row.get("event_state_json") or "{}")
        except ValueError:
            stored_state = {}
        reading = stored_state.get("reading_version") if isinstance(stored_state, dict) else None
        if prev_state.get("reading_version") != reading:
            detected = drop_reading_changes(detected)
        payloads = [
            {"event_type": e.event_type, "summary": e.summary, "data": e.data} for e in detected
        ]

        return self.insert_events(
            session_id=session_id,
            captured_at=curr_row.get("captured_at"),
            game_date=curr_row.get("game_date"),
            events=payloads,
        )

    # --- Queries for Milestone 4 (/history + reports) ---

    def get_active_or_latest_session_id(self, *, save_id: str) -> str | None:
        """Return the active session id for this save_id, else the most recent ended session."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id
                FROM sessions
                WHERE save_id = ?
                ORDER BY (ended_at IS NULL) DESC, started_at DESC
                LIMIT 1;
                """,
                (save_id,),
            ).fetchone()
            return str(row["id"]) if row else None

    def get_active_or_latest_session_id_for_save_path(self, *, save_path: str) -> str | None:
        """Best-effort lookup by last known save_path (useful on startup without parsing gamestate)."""
        if not save_path:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id
                FROM sessions
                WHERE save_path = ?
                ORDER BY (ended_at IS NULL) DESC, COALESCE(last_updated_at, started_at) DESC
                LIMIT 1;
                """,
                (str(save_path),),
            ).fetchone()
            return str(row["id"]) if row else None

    def get_recent_events(
        self,
        *,
        session_id: str,
        limit: int = 20,
        event_types: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Most recent events on the session's live timeline (see get_snapshot_timeline)."""
        lim = max(1, min(int(limit), 500))
        allowed_types: tuple[str, ...] | None = None
        if event_types is not None:
            allowed_types = tuple(dict.fromkeys(str(t) for t in event_types if t))
            if not allowed_types:
                return []
        _, superseded = self.get_snapshot_timeline(session_id=session_id)
        events: list[dict[str, Any]] = []
        with self._lock:
            if allowed_types is not None:
                placeholders = ",".join("?" for _ in allowed_types)
                rows = self._conn.execute(
                    f"""
                    SELECT id, captured_at, game_date, event_type, summary, data_json, to_snapshot_id
                    FROM events
                    WHERE session_id = ? AND event_type IN ({placeholders})
                    ORDER BY captured_at DESC, id DESC;
                    """,
                    (session_id, *allowed_types),
                )
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, captured_at, game_date, event_type, summary, data_json, to_snapshot_id
                    FROM events
                    WHERE session_id = ?
                    ORDER BY captured_at DESC, id DESC;
                    """,
                    (session_id,),
                )
            for row in rows:
                if _on_live_timeline(event := dict(row), superseded):
                    events.append(event)
                    if len(events) >= lim:
                        break
        return events

    def get_first_last_snapshot_rows(
        self, *, session_id: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self._lock:
            first = self._conn.execute(
                """
                SELECT id, captured_at, game_date, full_briefing_json, event_state_json
                FROM snapshots
                WHERE session_id = ?
                ORDER BY captured_at ASC, id ASC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            last = self._conn.execute(
                """
                SELECT id, captured_at, game_date, full_briefing_json, event_state_json
                FROM snapshots
                WHERE session_id = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 1;
                """,
                (session_id,),
            ).fetchone()
            return (dict(first) if first else None, dict(last) if last else None)

    def get_recent_snapshot_points(
        self, *, session_id: str, limit: int = 8
    ) -> list[dict[str, Any]]:
        """Return a small set of snapshot metric points for trend questions."""
        lim = max(1, min(int(limit), 50))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, captured_at, game_date, military_power, colony_count, wars_count,
                       energy_net, alloys_net, tech_power, economy_power, total_pops,
                       research_total, trade_net
                FROM snapshots
                WHERE session_id = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT ?;
                """,
                (session_id, lim),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return all sessions with snapshot stats, ordered by started_at DESC."""
        lim = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    s.id,
                    s.save_id,
                    s.save_path,
                    s.empire_name,
                    s.started_at,
                    s.ended_at,
                    s.last_game_date,
                    s.last_updated_at,
                    COUNT(snap.id) AS snapshot_count,
                    MIN(snap.game_date) AS first_game_date,
                    MAX(snap.game_date) AS last_game_date_computed
                FROM sessions s
                LEFT JOIN snapshots snap ON snap.session_id = s.id
                GROUP BY s.id
                ORDER BY s.started_at DESC
                LIMIT ?;
                """,
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _assemble_playthrough_summaries(
        rows: list[Any],
        cache_rows: list[Any],
        revision_rows: list[Any],
        *,
        language: str,
    ) -> list[dict[str, Any]]:
        cache_summary: dict[str, dict[str, Any]] = {}
        for raw_row in cache_rows:
            cache = dict(raw_row)
            save_id = str(cache.get("resolved_save_id") or "")
            if not save_id:
                continue
            cache_language = str(cache.get("language") or "en")
            chapters_data: dict[str, Any] = {}
            chapters_json = cache.get("chapters_json")
            if isinstance(chapters_json, str) and chapters_json:
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(chapters_json)
                    if isinstance(parsed, dict):
                        chapters_data = parsed
            chapters = chapters_data.get("chapters")
            chapter_count = len(chapters) if isinstance(chapters, list) else 0
            era_cache = chapters_data.get("current_era_cache")
            has_current_era = bool(
                isinstance(era_cache, dict) and isinstance(era_cache.get("current_era"), dict)
            )
            has_content = bool(
                (isinstance(cache.get("chronicle_text"), str) and cache["chronicle_text"].strip())
                or chapter_count
                or has_current_era
            )
            summary = cache_summary.setdefault(
                save_id,
                {
                    "has_chronicle": False,
                    "cached_languages": set(),
                    "chapter_count_by_language": {},
                    "has_content_by_language": {},
                    "has_current_era": False,
                },
            )
            if has_content:
                summary["has_chronicle"] = True
                summary["cached_languages"].add(cache_language)
                summary["has_content_by_language"][cache_language] = True
                summary["chapter_count_by_language"][cache_language] = max(
                    int(summary["chapter_count_by_language"].get(cache_language, 0)),
                    chapter_count,
                )
                summary["has_current_era"] = bool(summary["has_current_era"] or has_current_era)

        revision_counts = {
            (str(row["save_id"]), str(row["language"])): int(row["revision_count"])
            for row in revision_rows
        }

        result: list[dict[str, Any]] = []
        for raw_row in rows:
            item = dict(raw_row)
            save_id = str(item["save_id"])
            summary = cache_summary.get(save_id, {})
            languages = sorted(summary.get("cached_languages", set()))
            chapter_counts = summary.get("chapter_count_by_language", {})
            has_content_by_language = summary.get("has_content_by_language", {})
            item.update(
                {
                    "display_name": item.get("display_label")
                    or item.get("empire_name")
                    or "Unknown Empire",
                    "is_trashed": item.get("trashed_at") is not None,
                    "has_chronicle": bool(summary.get("has_chronicle")),
                    "cached_languages": languages,
                    "chapter_count": int(chapter_counts.get(language, 0)),
                    "total_chapter_count": max(chapter_counts.values(), default=0),
                    "has_current_era": bool(summary.get("has_current_era")),
                    "can_undo_reset": (
                        revision_counts.get((save_id, language), 0) > 0
                        and not bool(has_content_by_language.get(language))
                    ),
                }
            )
            result.append(item)
        return result

    def get_playthroughs(
        self,
        *,
        language: str = "en",
        include_trashed: bool = False,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return save-scoped campaign summaries without mutating Chronicle caches."""
        lim = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                """
                WITH session_rollup AS (
                    SELECT
                        save_id,
                        COUNT(*) AS session_count,
                        MIN(started_at) AS first_seen_at,
                        MAX(COALESCE(last_updated_at, started_at)) AS last_played_at,
                        MIN(last_game_date) AS first_session_game_date,
                        MAX(last_game_date) AS last_session_game_date
                    FROM sessions
                    GROUP BY save_id
                ),
                snapshot_rollup AS (
                    SELECT
                        s.save_id,
                        COUNT(snap.id) AS snapshot_count,
                        MIN(snap.game_date) AS first_snapshot_game_date,
                        MAX(snap.game_date) AS last_snapshot_game_date
                    FROM sessions s
                    LEFT JOIN snapshots snap ON snap.session_id = s.id
                    GROUP BY s.save_id
                ),
                event_rollup AS (
                    SELECT s.save_id, COUNT(e.id) AS event_count
                    FROM sessions s
                    LEFT JOIN events e ON e.session_id = s.id
                    GROUP BY s.save_id
                )
                SELECT
                    sr.save_id,
                    (
                        SELECT s2.empire_name
                        FROM sessions s2
                        WHERE s2.save_id = sr.save_id
                        ORDER BY COALESCE(s2.last_updated_at, s2.started_at) DESC, s2.started_at DESC
                        LIMIT 1
                    ) AS empire_name,
                    (
                        SELECT s2.id
                        FROM sessions s2
                        WHERE s2.save_id = sr.save_id
                        ORDER BY COALESCE(s2.last_updated_at, s2.started_at) DESC, s2.started_at DESC
                        LIMIT 1
                    ) AS latest_session_id,
                    sr.session_count,
                    sr.first_seen_at,
                    sr.last_played_at,
                    COALESCE(sn.first_snapshot_game_date, sr.first_session_game_date) AS first_game_date,
                    CASE
                        WHEN sn.last_snapshot_game_date > sr.last_session_game_date
                            THEN sn.last_snapshot_game_date
                        ELSE COALESCE(sr.last_session_game_date, sn.last_snapshot_game_date)
                    END AS last_game_date,
                    COALESCE(sn.snapshot_count, 0) AS snapshot_count,
                    COALESCE(er.event_count, 0) AS event_count,
                    pm.display_label,
                    pm.trashed_at
                FROM session_rollup sr
                LEFT JOIN snapshot_rollup sn ON sn.save_id = sr.save_id
                LEFT JOIN event_rollup er ON er.save_id = sr.save_id
                LEFT JOIN playthrough_metadata pm ON pm.save_id = sr.save_id
                WHERE (? = 1 OR pm.trashed_at IS NULL)
                ORDER BY sr.last_played_at DESC
                LIMIT ?;
                """,
                (1 if include_trashed else 0, lim),
            ).fetchall()

            cache_rows = self._conn.execute(
                """
                SELECT
                    c.*,
                    COALESCE(NULLIF(c.save_id, ''), s.save_id) AS resolved_save_id
                FROM cached_chronicles c
                LEFT JOIN sessions s ON s.id = c.session_id;
                """
            ).fetchall()
            revision_rows = self._conn.execute(
                """
                SELECT save_id, language, COUNT(*) AS revision_count
                FROM chronicle_revisions
                GROUP BY save_id, language;
                """
            ).fetchall()

        return self._assemble_playthrough_summaries(
            rows, cache_rows, revision_rows, language=language
        )

    def get_playthrough(self, save_id: str, *, language: str = "en") -> dict[str, Any] | None:
        """Query one save-scoped campaign summary directly without scanning all campaigns."""
        if not save_id:
            return None
        with self._lock:
            rows = self._conn.execute(
                """
                WITH session_rollup AS (
                    SELECT
                        save_id,
                        COUNT(*) AS session_count,
                        MIN(started_at) AS first_seen_at,
                        MAX(COALESCE(last_updated_at, started_at)) AS last_played_at,
                        MIN(last_game_date) AS first_session_game_date,
                        MAX(last_game_date) AS last_session_game_date
                    FROM sessions
                    WHERE save_id = ?
                    GROUP BY save_id
                ),
                snapshot_rollup AS (
                    SELECT
                        s.save_id,
                        COUNT(snap.id) AS snapshot_count,
                        MIN(snap.game_date) AS first_snapshot_game_date,
                        MAX(snap.game_date) AS last_snapshot_game_date
                    FROM sessions s
                    LEFT JOIN snapshots snap ON snap.session_id = s.id
                    WHERE s.save_id = ?
                    GROUP BY s.save_id
                ),
                event_rollup AS (
                    SELECT s.save_id, COUNT(e.id) AS event_count
                    FROM sessions s
                    LEFT JOIN events e ON e.session_id = s.id
                    WHERE s.save_id = ?
                    GROUP BY s.save_id
                )
                SELECT
                    sr.save_id,
                    (
                        SELECT s2.empire_name
                        FROM sessions s2
                        WHERE s2.save_id = sr.save_id
                        ORDER BY COALESCE(s2.last_updated_at, s2.started_at) DESC, s2.started_at DESC
                        LIMIT 1
                    ) AS empire_name,
                    (
                        SELECT s2.id
                        FROM sessions s2
                        WHERE s2.save_id = sr.save_id
                        ORDER BY COALESCE(s2.last_updated_at, s2.started_at) DESC, s2.started_at DESC
                        LIMIT 1
                    ) AS latest_session_id,
                    sr.session_count,
                    sr.first_seen_at,
                    sr.last_played_at,
                    COALESCE(sn.first_snapshot_game_date, sr.first_session_game_date) AS first_game_date,
                    CASE
                        WHEN sn.last_snapshot_game_date > sr.last_session_game_date
                            THEN sn.last_snapshot_game_date
                        ELSE COALESCE(sr.last_session_game_date, sn.last_snapshot_game_date)
                    END AS last_game_date,
                    COALESCE(sn.snapshot_count, 0) AS snapshot_count,
                    COALESCE(er.event_count, 0) AS event_count,
                    pm.display_label,
                    pm.trashed_at
                FROM session_rollup sr
                LEFT JOIN snapshot_rollup sn ON sn.save_id = sr.save_id
                LEFT JOIN event_rollup er ON er.save_id = sr.save_id
                LEFT JOIN playthrough_metadata pm ON pm.save_id = sr.save_id;
                """,
                (save_id, save_id, save_id),
            ).fetchall()
            if not rows:
                return None

            cache_rows = self._conn.execute(
                """
                SELECT
                    c.*,
                    COALESCE(NULLIF(c.save_id, ''), s.save_id) AS resolved_save_id
                FROM cached_chronicles c
                LEFT JOIN sessions s ON s.id = c.session_id
                WHERE c.save_id = ?
                   OR ((c.save_id IS NULL OR c.save_id = '') AND s.save_id = ?);
                """,
                (save_id, save_id),
            ).fetchall()
            revision_rows = self._conn.execute(
                """
                SELECT save_id, language, COUNT(*) AS revision_count
                FROM chronicle_revisions
                WHERE save_id = ?
                GROUP BY save_id, language;
                """,
                (save_id,),
            ).fetchall()

        items = self._assemble_playthrough_summaries(
            rows, cache_rows, revision_rows, language=language
        )
        return items[0] if items else None

    def set_playthrough_label(self, save_id: str, display_label: str | None) -> None:
        value = (display_label or "").strip()[:80]
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sessions WHERE save_id = ? LIMIT 1", (save_id,)
            ).fetchone()
            if not exists:
                raise ValueError(f"Playthrough not found: {save_id}")
            self._conn.execute(
                """
                INSERT INTO playthrough_metadata (save_id, display_label, updated_at)
                VALUES (?, ?, strftime('%s','now'))
                ON CONFLICT(save_id) DO UPDATE SET
                    display_label = excluded.display_label,
                    updated_at = excluded.updated_at;
                """,
                (save_id, value or None),
            )

    def trash_playthrough(self, save_id: str) -> None:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sessions WHERE save_id = ? LIMIT 1", (save_id,)
            ).fetchone()
            if not exists:
                raise ValueError(f"Playthrough not found: {save_id}")
            self._conn.execute(
                """
                INSERT INTO playthrough_metadata (save_id, trashed_at, updated_at)
                VALUES (?, strftime('%s','now'), strftime('%s','now'))
                ON CONFLICT(save_id) DO UPDATE SET
                    trashed_at = excluded.trashed_at,
                    updated_at = excluded.updated_at;
                """,
                (save_id,),
            )

    def restore_playthrough(self, save_id: str) -> None:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sessions WHERE save_id = ? LIMIT 1", (save_id,)
            ).fetchone()
            if not exists:
                raise ValueError(f"Playthrough not found: {save_id}")
            self._conn.execute(
                """
                UPDATE playthrough_metadata
                SET trashed_at = NULL, updated_at = strftime('%s','now')
                WHERE save_id = ?;
                """,
                (save_id,),
            )

    def get_cached_chronicle_for_save(
        self,
        save_id: str,
        *,
        language: str = "en",
    ) -> dict[str, Any] | None:
        """Read a save-scoped cache with a non-mutating legacy session fallback."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.*
                FROM cached_chronicles c
                LEFT JOIN sessions s ON s.id = c.session_id
                WHERE c.language = ?
                  AND (c.save_id = ? OR ((c.save_id IS NULL OR c.save_id = '') AND s.save_id = ?))
                ORDER BY CASE WHEN c.save_id = ? THEN 0 ELSE 1 END, c.generated_at DESC
                LIMIT 1;
                """,
                (language, save_id, save_id, save_id),
            ).fetchone()
            return dict(row) if row else None

    def reset_chronicle(
        self, save_id: str, *, language: str = "en", expected_revision: str | None = None
    ) -> int:
        """Save reset backups and invalidate in-flight drafts in the same transaction."""
        with self.transaction(immediate=True):
            current = self.get_cached_chronicle_for_save(save_id, language=language)
            if (
                expected_revision is not None
                and chronicle_revision(load_chapters_data(current)) != expected_revision
            ):
                raise ChronicleConflict(
                    "The Chronicle changed. Read the newer version before resetting."
                )
            rows = self._conn.execute(
                """SELECT c.* FROM cached_chronicles c LEFT JOIN sessions s ON s.id=c.session_id
                   WHERE c.language=? AND (c.save_id=? OR ((c.save_id IS NULL OR c.save_id='') AND s.save_id=?))""",
                (language, save_id, save_id),
            ).fetchall()
            payload = [dict(row) for row in rows]
            meaningful = any(
                str(row.get("chronicle_text") or "").strip()
                or (row.get("chapters_json") and not load_chapters_data(row).get("reset_tombstone"))
                for row in payload
            )
            if not meaningful:
                raise ValueError(f"No cached Chronicle found for save: {save_id}")
            self._conn.execute(
                "INSERT INTO chronicle_revisions(save_id,language,reason,payload_json) VALUES(?,?,'reset',?)",
                (save_id, language, json_dumps(payload)),
            )
            for row in payload:
                self._conn.execute(
                    """UPDATE cached_chronicles SET chronicle_text='',chapters_json=?,event_count=0,
                       snapshot_count=0,generated_at=datetime('now') WHERE id=?""",
                    (
                        json_dumps({"revision_id": uuid.uuid4().hex, "reset_tombstone": True}),
                        row["id"],
                    ),
                )
            self._conn.execute(
                """DELETE FROM chronicle_revisions WHERE id IN (SELECT id FROM chronicle_revisions
                   WHERE save_id=? AND language=? ORDER BY created_at DESC,id DESC LIMIT -1 OFFSET 5)""",
                (save_id, language),
            )
            return len(payload)

    def undo_chronicle_reset(
        self, save_id: str, *, language: str = "en", expected_revision: str | None = None
    ) -> bool:
        with self.transaction(immediate=True):
            current = self.get_cached_chronicle_for_save(save_id, language=language)
            if (
                expected_revision is not None
                and chronicle_revision(load_chapters_data(current)) != expected_revision
            ):
                raise ChronicleConflict(
                    "The Chronicle changed. Read the newer version before undoing its reset."
                )
            revision = self._conn.execute(
                """SELECT id,payload_json FROM chronicle_revisions WHERE save_id=? AND language=?
                   AND reason='reset' ORDER BY created_at DESC,id DESC LIMIT 1""",
                (save_id, language),
            ).fetchone()
            if not revision:
                return False
            rows = self._conn.execute(
                """SELECT c.* FROM cached_chronicles c LEFT JOIN sessions s ON s.id=c.session_id
                   WHERE c.language=? AND (c.save_id=? OR ((c.save_id IS NULL OR c.save_id='') AND s.save_id=?))""",
                (language, save_id, save_id),
            ).fetchall()
            if any(
                str(row["chronicle_text"] or "").strip()
                or (
                    row["chapters_json"]
                    and not load_chapters_data(dict(row)).get("reset_tombstone")
                )
                for row in rows
            ):
                self._conn.execute("DELETE FROM chronicle_revisions WHERE id=?", (revision["id"],))
                return False
            payload = json.loads(revision["payload_json"])
            if not isinstance(payload, list):
                return False
            columns = (
                "id",
                "session_id",
                "save_id",
                "language",
                "chronicle_text",
                "chapters_json",
                "event_count",
                "snapshot_count",
                "generated_at",
                "chronicle_custom_instructions",
            )
            self._conn.execute(
                """DELETE FROM cached_chronicles WHERE language=? AND (save_id=? OR session_id IN
                   (SELECT id FROM sessions WHERE save_id=?))""",
                (language, save_id, save_id),
            )
            for raw in payload:
                if not isinstance(raw, dict):
                    continue
                restored = load_chapters_data(raw)
                restored["revision_id"] = uuid.uuid4().hex
                raw["chapters_json"] = json_dumps(restored)
                self._conn.execute(
                    f"INSERT INTO cached_chronicles({', '.join(columns)}) VALUES({', '.join('?' for _ in columns)})",
                    tuple(raw.get(column) for column in columns),
                )
            self._conn.execute("DELETE FROM chronicle_revisions WHERE id=?", (revision["id"],))
            return True

    def delete_playthrough(self, save_id: str, *, require_trashed: bool = False) -> dict[str, int]:
        """Permanently delete all local data for one playthrough transactionally."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                session_count = int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS count FROM sessions WHERE save_id = ?", (save_id,)
                    ).fetchone()["count"]
                )
                if session_count == 0:
                    raise ValueError(f"Playthrough not found: {save_id}")
                if require_trashed:
                    meta_row = self._conn.execute(
                        "SELECT trashed_at FROM playthrough_metadata WHERE save_id = ?",
                        (save_id,),
                    ).fetchone()
                    if meta_row is None or not meta_row["trashed_at"]:
                        raise PlaythroughNotTrashedError(
                            "Move the campaign to Trash before deleting it permanently"
                        )
                snapshot_count = int(
                    self._conn.execute(
                        """
                        SELECT COUNT(*) AS count FROM snapshots
                        WHERE session_id IN (SELECT id FROM sessions WHERE save_id = ?)
                        """,
                        (save_id,),
                    ).fetchone()["count"]
                )
                event_count = int(
                    self._conn.execute(
                        """
                        SELECT COUNT(*) AS count FROM events
                        WHERE session_id IN (SELECT id FROM sessions WHERE save_id = ?)
                        """,
                        (save_id,),
                    ).fetchone()["count"]
                )
                cache_count = int(
                    self._conn.execute(
                        """
                        SELECT COUNT(*) AS count FROM cached_chronicles
                        WHERE save_id = ? OR session_id IN (SELECT id FROM sessions WHERE save_id = ?)
                        """,
                        (save_id, save_id),
                    ).fetchone()["count"]
                )
                self._conn.execute(
                    """
                    DELETE FROM cached_chronicles
                    WHERE save_id = ? OR session_id IN (SELECT id FROM sessions WHERE save_id = ?)
                    """,
                    (save_id, save_id),
                )
                self._conn.execute("DELETE FROM advisor_memory WHERE save_id = ?", (save_id,))
                self._conn.execute(
                    "DELETE FROM advisor_conversations WHERE save_id = ?", (save_id,)
                )
                self._conn.execute("DELETE FROM chronicle_revisions WHERE save_id = ?", (save_id,))
                self._conn.execute("DELETE FROM chronicle_sync_state WHERE save_id = ?", (save_id,))
                self._conn.execute("DELETE FROM sessions WHERE save_id = ?", (save_id,))
                self._conn.execute("DELETE FROM playthrough_metadata WHERE save_id = ?", (save_id,))
                from backend.core.story_continuity import remove_story_source

                remove_story_source(self, save_id)
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
            return {
                "sessions": session_count,
                "snapshots": snapshot_count,
                "events": event_count,
                "chronicle_caches": cache_count,
            }

    def get_chronicle_sync_state(
        self, save_id: str, *, language: str = "en"
    ) -> dict[str, Any] | None:
        """Read auto-chapter sync cooldown metadata stored separately from Chronicle revisions."""
        if not save_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT pending_chapters, interval_seconds, next_allowed_at, updated_at
                FROM chronicle_sync_state
                WHERE save_id = ? AND language = ?
                LIMIT 1;
                """,
                (save_id, language),
            ).fetchone()
            return dict(row) if row else None

    def set_chronicle_sync_state(
        self,
        *,
        save_id: str,
        language: str = "en",
        pending_chapters: int,
        interval_seconds: int,
        next_allowed_at: str,
        updated_at: str,
    ) -> None:
        """Persist auto-chapter sync cooldown metadata without mutating Chronicle revisions."""
        if not save_id:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO chronicle_sync_state
                    (save_id, language, pending_chapters, interval_seconds, next_allowed_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(save_id, language) DO UPDATE SET
                    pending_chapters = excluded.pending_chapters,
                    interval_seconds = excluded.interval_seconds,
                    next_allowed_at = excluded.next_allowed_at,
                    updated_at = excluded.updated_at;
                """,
                (
                    save_id,
                    language,
                    int(pending_chapters),
                    int(interval_seconds),
                    next_allowed_at,
                    updated_at,
                ),
            )

    def create_backup(self, destination: str | Path) -> dict[str, Any]:
        """Create a verified, atomic SQLite backup without blocking live writes."""
        raw_target = Path(destination).expanduser()
        if raw_target.suffix == "":
            raw_target = raw_target.with_suffix(".db")
        target = raw_target.resolve()
        if target.suffix.lower() not in {".db", ".sqlite"}:
            raise ValueError("Backup destination must end with .db or .sqlite")
        if self.path != Path(":memory:") and target == self.path.resolve():
            raise ValueError("Backup destination must differ from the active database")
        target.parent.mkdir(parents=True, exist_ok=True)
        pending_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            backup_conn = sqlite3.connect(str(pending_path))
            try:
                if self.path == Path(":memory:"):
                    with self._lock:
                        self._conn.backup(backup_conn)
                else:
                    src_conn = sqlite3.connect(str(self.path), timeout=30.0)
                    try:
                        src_conn.backup(backup_conn)
                    finally:
                        src_conn.close()
                integrity = backup_conn.execute("PRAGMA integrity_check;").fetchone()
                if integrity is None or str(integrity[0]).lower() != "ok":
                    detail = str(integrity[0]) if integrity else "no integrity result"
                    raise sqlite3.DatabaseError(f"backup integrity check failed: {detail}")
            finally:
                backup_conn.close()
            os.replace(pending_path, target)
            return {"path": str(target), "bytes": target.stat().st_size}
        except Exception:
            with contextlib.suppress(OSError):
                pending_path.unlink(missing_ok=True)
            raise

    def get_session_by_id(self, session_id: str) -> dict[str, Any] | None:
        """Get a single session by ID with snapshot stats."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    s.id,
                    s.save_id,
                    s.save_path,
                    s.empire_name,
                    s.started_at,
                    s.ended_at,
                    s.last_game_date,
                    s.last_updated_at,
                    COUNT(snap.id) AS snapshot_count,
                    MIN(snap.game_date) AS first_game_date,
                    MAX(snap.game_date) AS last_game_date_computed
                FROM sessions s
                LEFT JOIN snapshots snap ON snap.session_id = s.id
                WHERE s.id = ?
                GROUP BY s.id;
                """,
                (session_id,),
            ).fetchone()
            return dict(row) if row else None

    # --- Chronicle generation support ---

    def get_all_events(self, *, session_id: str) -> list[dict[str, Any]]:
        """Get ALL events for a session (no limit cap).

        Used by chronicle generation which needs full history.
        Note: get_recent_events() has a hard 100-event cap.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, captured_at, game_date, event_type, summary, data_json, to_snapshot_id
                FROM events
                WHERE session_id = ?
                ORDER BY game_date ASC, captured_at ASC, id ASC;
                """,
                (session_id,),
            ).fetchall()
        _, superseded = self.get_snapshot_timeline(session_id=session_id)
        return [event for row in rows if _on_live_timeline(event := dict(row), superseded)]

    def get_cached_chronicle(
        self, session_id: str, *, language: str = "en"
    ) -> dict[str, Any] | None:
        """Get cached chronicle if it exists."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM cached_chronicles
                WHERE session_id = ? AND language = ?
                ORDER BY generated_at DESC LIMIT 1
                """,
                (session_id, language),
            ).fetchone()
            return dict(row) if row else None

    def get_event_count(self, session_id: str) -> int:
        """Get total event count for a session."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return row["cnt"] if row else 0

    def get_snapshot_count(self, session_id: str) -> int:
        """Get total snapshot count for a session."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM snapshots WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return row["cnt"] if row else 0

    def upsert_cached_chronicle(
        self,
        session_id: str,
        chronicle_text: str,
        event_count: int,
        snapshot_count: int,
        chapters_json: str | None = None,
        save_id: str | None = None,
        language: str = "en",
    ) -> None:
        """Insert or update cached chronicle."""
        with self._lock:
            if save_id:
                existing = self._conn.execute(
                    "SELECT id FROM cached_chronicles WHERE save_id = ? AND language = ?",
                    (save_id, language),
                ).fetchone()
            else:
                existing = self._conn.execute(
                    "SELECT id FROM cached_chronicles WHERE session_id = ? AND language = ?",
                    (session_id, language),
                ).fetchone()

            if existing:
                self._conn.execute(
                    """
                    UPDATE cached_chronicles
                    SET chronicle_text = ?,
                        chapters_json = ?,
                        event_count = ?,
                        snapshot_count = ?,
                        save_id = COALESCE(?, save_id),
                        generated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (
                        chronicle_text,
                        chapters_json,
                        event_count,
                        snapshot_count,
                        save_id,
                        existing["id"],
                    ),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO cached_chronicles
                        (id, session_id, chronicle_text, chapters_json, event_count,
                         snapshot_count, save_id, language)
                    VALUES (lower(hex(randomblob(16))), ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        chronicle_text,
                        chapters_json,
                        event_count,
                        snapshot_count,
                        save_id,
                        language,
                    ),
                )

    # --- Incremental Chronicle Support ---

    def get_save_id_for_session(self, session_id: str) -> str | None:
        """Get the save_id for a session."""
        with self._lock:
            row = self._conn.execute(
                "SELECT save_id FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            return row["save_id"] if row else None

    def get_chronicle_by_save_id(
        self,
        save_id: str,
        *,
        language: str = "en",
    ) -> dict[str, Any] | None:
        """Get cached Chronicle by save_id, including legacy session-scoped rows."""
        return self.get_cached_chronicle_for_save(save_id, language=language)

    def get_chronicle_custom_instructions(self, save_id: str) -> str | None:
        """Get chronicle custom instructions for a save_id."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT chronicle_custom_instructions
                FROM cached_chronicles
                WHERE save_id = ? AND chronicle_custom_instructions IS NOT NULL
                ORDER BY generated_at DESC LIMIT 1;
                """,
                (save_id,),
            ).fetchone()
            if not row:
                return None
            value = row["chronicle_custom_instructions"]
            return str(value) if isinstance(value, str) and value.strip() else None

    def update_chronicle_custom_instructions(self, save_id: str, text: str | None) -> None:
        """A style change invalidates drafts prepared with the old instructions."""
        value = (text or "").strip()[:500] or None
        with self.transaction(immediate=True):
            rows = self._conn.execute(
                "SELECT * FROM cached_chronicles WHERE save_id=?", (save_id,)
            ).fetchall()
            if rows:
                for raw in rows:
                    if raw["chronicle_custom_instructions"] == value:
                        continue
                    data = load_chapters_data(dict(raw))
                    data["revision_id"] = uuid.uuid4().hex
                    self._conn.execute(
                        "UPDATE cached_chronicles SET chronicle_custom_instructions=?,chapters_json=? WHERE id=?",
                        (value, json_dumps(data), raw["id"]),
                    )
            else:
                self._conn.execute(
                    """INSERT INTO cached_chronicles(id,session_id,save_id,chronicle_text,event_count,snapshot_count,
                       chronicle_custom_instructions,chapters_json) VALUES(lower(hex(randomblob(16))),'',?,'',0,0,?,?)""",
                    (save_id, value, json_dumps({"revision_id": uuid.uuid4().hex})),
                )

    def get_advisor_conversation(self, save_id: str, conversation_id: str) -> dict[str, Any] | None:
        """Read one campaign-scoped conversation, including empty new conversations."""
        with self._lock:
            row = self._conn.execute(
                _ADVISOR_CONVERSATION_SELECT
                + """
                WHERE c.save_id = ? AND c.id = ? GROUP BY c.id
                """,
                (save_id, conversation_id),
            ).fetchone()
            return dict(row) if row else None

    def list_advisor_conversations(self, save_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                _ADVISOR_CONVERSATION_SELECT
                + """
                WHERE c.save_id = ? GROUP BY c.id
                ORDER BY c.updated_at DESC, c.created_at DESC, c.rowid DESC LIMIT ?
                """,
                (save_id, max(1, min(500, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def create_advisor_conversation(
        self, save_id: str, *, conversation_id: str | None = None, title: str = ""
    ) -> dict[str, Any]:
        """Create a stable thread without changing or removing earlier conversations."""
        identifier = conversation_id or uuid.uuid4().hex
        now = time.time()
        with self.transaction(immediate=True):
            if self.get_active_or_latest_session_id(save_id=save_id) is None:
                raise ValueError("Playthrough not found")
            existing = self.get_advisor_conversation(save_id, identifier)
            if existing:
                return existing
            self._conn.execute(
                "INSERT INTO advisor_conversations (id, save_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (identifier, save_id, str(title).strip()[:100], now, now),
            )
            return self.get_advisor_conversation(save_id, identifier) or {}

    @staticmethod
    def _advisor_turn_payload(row: sqlite3.Row) -> dict[str, Any]:
        turn = dict(row)
        # Only a fixed public response envelope is stored, never prompts or credentials.
        response = json.loads(turn.pop("response_json"))
        turn.update(response)
        return turn

    def get_advisor_turn_by_request(self, save_id: str, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM advisor_turns WHERE save_id = ? AND request_id = ?",
                (save_id, request_id),
            ).fetchone()
            return self._advisor_turn_payload(row) if row else None

    def get_advisor_turns(
        self,
        save_id: str,
        conversation_id: str,
        *,
        limit: int = 300,
        before_turn_id: str | None = None,
        language: str | None = None,
        include_chronicle_events: bool = True,
    ) -> list[dict[str, Any]]:
        """Read a bounded archive page, oldest first, without modifying prompt memory."""
        # Event dates identify evidence, not the campaign clock. Filter before
        # LIMIT so even a long run of event questions leaves chat memory intact.
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM advisor_turns
                WHERE save_id = ? AND conversation_id = ?
                  AND (? IS NULL OR language = ?)
                  AND (? OR json_extract(response_json, '$.chronicle_event') IS NULL)
                  AND (? IS NULL OR rowid < (SELECT rowid FROM advisor_turns
                      WHERE id = ? AND save_id = ? AND conversation_id = ?))
                ORDER BY rowid DESC LIMIT ?
                """,
                (
                    save_id,
                    conversation_id,
                    language,
                    language,
                    include_chronicle_events,
                    before_turn_id,
                    before_turn_id,
                    save_id,
                    conversation_id,
                    max(1, min(501, int(limit))),
                ),
            ).fetchall()
            return [self._advisor_turn_payload(row) for row in reversed(rows)]

    def save_advisor_turn(
        self,
        *,
        save_id: str,
        conversation_id: str,
        request_id: str,
        question: str,
        answer: str,
        language: str,
        game_date: str | None,
        source_hash: str | None,
        response: dict[str, Any],
        snapshot_id: int | None = None,
    ) -> dict[str, Any]:
        """Atomically save only a completed exchange; a request ID cannot create duplicates."""
        now = time.time()
        with self.transaction(immediate=True):
            conversation = self.get_advisor_conversation(save_id, conversation_id)
            if conversation is None:
                raise ValueError("Conversation not found")
            existing = self.get_advisor_turn_by_request(save_id, request_id)
            if existing:
                if (
                    existing["conversation_id"] != conversation_id
                    or existing["question"] != question
                ):
                    raise ValueError("Request ID already belongs to a different exchange")
                return existing
            identifier = uuid.uuid4().hex
            self._conn.execute(
                """
                INSERT INTO advisor_turns
                    (id, conversation_id, save_id, request_id, question, answer, language,
                     game_date, source_hash, snapshot_id, created_at, response_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    conversation_id,
                    save_id,
                    request_id,
                    question,
                    answer,
                    language,
                    game_date,
                    source_hash,
                    snapshot_id,
                    now,
                    json_dumps(response),
                ),
            )
            title = conversation["title"] or " ".join(question.split())[:100]
            self._conn.execute(
                "UPDATE advisor_conversations SET title = ?, updated_at = ? WHERE id = ? AND save_id = ?",
                (title, now, conversation_id, save_id),
            )
            return self.get_advisor_turn_by_request(save_id, request_id) or {}

    def get_advisor_memory_summary(self, save_id: str, *, language: str = "en") -> str | None:
        """Get persisted save-scoped advisor memory summary."""
        if not save_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT summary_text
                FROM advisor_memory
                WHERE save_id = ? AND language = ?
                LIMIT 1;
                """,
                (save_id, language),
            ).fetchone()
            if not row:
                return None
            value = row["summary_text"]
            return str(value) if isinstance(value, str) and value.strip() else None

    def upsert_advisor_memory_summary(
        self,
        *,
        save_id: str,
        language: str = "en",
        summary_text: str | None,
        last_game_date: str | None = None,
    ) -> None:
        """Persist compact save-scoped advisor memory summary."""
        if not save_id:
            return
        cleaned = (summary_text or "").strip()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO advisor_memory (save_id, language, summary_text, last_game_date, updated_at)
                VALUES (?, ?, ?, ?, strftime('%s','now'))
                ON CONFLICT(save_id, language) DO UPDATE SET
                    summary_text = excluded.summary_text,
                    last_game_date = COALESCE(excluded.last_game_date, advisor_memory.last_game_date),
                    updated_at = strftime('%s','now');
                """,
                (save_id, language, cleaned if cleaned else None, last_game_date),
            )

    def get_all_events_by_save_id(self, *, save_id: str) -> list[dict[str, Any]]:
        """Get ALL events across all sessions for a save_id (no limit cap).

        Used by incremental chronicle generation which needs full cross-session history.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT e.id, e.captured_at, e.game_date, e.event_type, e.summary, e.data_json, e.to_snapshot_id
                FROM events e
                JOIN sessions s ON e.session_id = s.id
                WHERE s.save_id = ?
                ORDER BY e.game_date ASC, e.captured_at ASC, e.id ASC;
                """,
                (save_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_events_in_snapshot_range(
        self,
        *,
        save_id: str,
        from_snapshot_id: int | None = None,
        to_snapshot_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Get events within a snapshot ID range for a save_id.

        Events are primarily linked to snapshots via `data_json.to_snapshot_id`
        (recorded by event computation). For backwards compatibility with older
        rows missing snapshot linkage, fall back to `captured_at` bounds derived
        from the snapshot rows.

        Events attached to a timeline the player abandoned by loading an older
        save (as seen at `to_snapshot_id`) are excluded, including legacy events
        that were diffed against it.
        """
        _, superseded = self.get_snapshot_timeline(
            save_id=save_id, upper_snapshot_id=to_snapshot_id
        )
        events = self._get_events_in_snapshot_id_range(
            save_id=save_id, from_snapshot_id=from_snapshot_id, to_snapshot_id=to_snapshot_id
        )
        return [event for event in events if _on_live_timeline(event, superseded)]

    def _get_events_in_snapshot_id_range(
        self,
        *,
        save_id: str,
        from_snapshot_id: int | None,
        to_snapshot_id: int | None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if from_snapshot_id is None and to_snapshot_id is None:
                return self.get_all_events_by_save_id(save_id=save_id)

            from_captured_at: int | None = None
            to_captured_at: int | None = None
            if from_snapshot_id is not None:
                from_row = self._conn.execute(
                    "SELECT captured_at FROM snapshots WHERE id = ?",
                    (int(from_snapshot_id),),
                ).fetchone()
                if from_row and from_row["captured_at"] is not None:
                    from_captured_at = int(from_row["captured_at"])
            if to_snapshot_id is not None:
                to_row = self._conn.execute(
                    "SELECT captured_at FROM snapshots WHERE id = ?",
                    (int(to_snapshot_id),),
                ).fetchone()
                if to_row and to_row["captured_at"] is not None:
                    to_captured_at = int(to_row["captured_at"])

            # Build query based on provided bounds
            conditions = ["s.save_id = ?"]
            params: list[Any] = [save_id]

            safe_event_to_snapshot = (
                "CASE WHEN e.data_json IS NOT NULL AND json_valid(e.data_json) "
                "THEN json_extract(e.data_json, '$.to_snapshot_id') END"
            )
            if from_snapshot_id is not None:
                if from_captured_at is not None:
                    conditions.append(
                        f"""
                        (
                            e.to_snapshot_id > ?
                            OR (
                                e.to_snapshot_id IS NULL
                                AND (
                                    CAST({safe_event_to_snapshot} AS INTEGER) > ?
                                    OR (
                                        {safe_event_to_snapshot} IS NULL
                                        AND e.captured_at > ?
                                    )
                                )
                            )
                        )
                        """
                    )
                    params.extend([int(from_snapshot_id), int(from_snapshot_id), from_captured_at])
                else:
                    conditions.append(
                        f"""
                        (
                            e.to_snapshot_id > ?
                            OR (
                                e.to_snapshot_id IS NULL
                                AND CAST({safe_event_to_snapshot} AS INTEGER) > ?
                            )
                        )
                        """
                    )
                    params.extend([int(from_snapshot_id), int(from_snapshot_id)])
            if to_snapshot_id is not None:
                if to_captured_at is not None:
                    conditions.append(
                        f"""
                        (
                            e.to_snapshot_id <= ?
                            OR (
                                e.to_snapshot_id IS NULL
                                AND (
                                    CAST({safe_event_to_snapshot} AS INTEGER) <= ?
                                    OR (
                                        {safe_event_to_snapshot} IS NULL
                                        AND e.captured_at <= ?
                                    )
                                )
                            )
                        )
                        """
                    )
                    params.extend([int(to_snapshot_id), int(to_snapshot_id), to_captured_at])
                else:
                    conditions.append(
                        f"""
                        (
                            e.to_snapshot_id <= ?
                            OR (
                                e.to_snapshot_id IS NULL
                                AND CAST({safe_event_to_snapshot} AS INTEGER) <= ?
                            )
                        )
                        """
                    )
                    params.extend([int(to_snapshot_id), int(to_snapshot_id)])

            query = f"""
                SELECT e.id, e.captured_at, e.game_date, e.event_type, e.summary, e.data_json, e.to_snapshot_id
                FROM events e
                JOIN sessions s ON e.session_id = s.id
                WHERE {" AND ".join(conditions)}
                ORDER BY e.game_date ASC, e.captured_at ASC, e.id ASC;
            """
            rows = self._conn.execute(query, tuple(params)).fetchall()
            return [dict(r) for r in rows]

    def get_latest_snapshot_at_or_before(
        self,
        *,
        save_id: str,
        game_date: str,
        upper_snapshot_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Get the latest snapshot on the live timeline with game_date <= target."""
        target = game_date_key(game_date)
        if target is None:
            return None
        path, _ = self.get_snapshot_timeline(save_id=save_id, upper_snapshot_id=upper_snapshot_id)
        eligible = [snapshot_id for snapshot_id, key in path if key <= target]
        if not eligible:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT id, game_date, captured_at FROM snapshots WHERE id = ?",
                (eligible[-1],),
            ).fetchone()
            return dict(row) if row else None

    def get_snapshot_range_for_save(
        self, save_id: str, upper_snapshot_id: int | None = None
    ) -> dict[str, Any]:
        """Get the earliest dated source and latest captured source for a Chronicle."""
        return self.get_chronicle_snapshot_range(save_id, upper_snapshot_id)

    def get_all_sessions_for_save(self, save_id: str) -> list[dict[str, Any]]:
        """Get all sessions (active and ended) for a save_id."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, save_id, empire_name, started_at, ended_at, last_game_date
                FROM sessions
                WHERE save_id = ?
                ORDER BY started_at ASC;
                """,
                (save_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_campaign_timeline(self, *, save_id: str, max_points: int = 120) -> dict[str, Any]:
        """Return live-timeline telemetry series and milestone markers for one campaign.

        Superseded snapshots and events from rolled-back save branches (including
        same-date reloads onto an earlier branch) are excluded so loading an older
        save never introduces backwards zig-zags or abandoned events.
        """
        max_pts = max(2, min(int(max_points), 500))
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sessions WHERE save_id = ? LIMIT 1;",
                (save_id,),
            ).fetchone()
            if not exists:
                raise KeyError(f"Playthrough not found: {save_id}")

            raw_rows = self._conn.execute(
                """
                SELECT sn.id, sn.session_id, sn.captured_at, sn.game_date, sn.save_hash,
                       sn.military_power, sn.colony_count, sn.wars_count,
                       sn.energy_net, sn.alloys_net, sn.tech_power,
                       sn.economy_power, sn.total_pops, sn.research_total, sn.trade_net
                FROM snapshots sn
                JOIN sessions s ON s.id = sn.session_id
                WHERE s.save_id = ?
                ORDER BY sn.id ASC;
                """,
                (save_id,),
            ).fetchall()

            live_rows, _, superseded = _live_timeline_rows(raw_rows)

            # Collapse consecutive snapshots on the exact same parsed calendar date
            # (keeping the latest) so formatting variants like 2240.1.1 and 2240.01.01
            # produce a single point and X positions strictly advance.
            deduped_rows: list[dict[str, Any]] = []
            for row in live_rows:
                row_key = game_date_key(row.get("game_date"))
                if (
                    deduped_rows
                    and row_key is not None
                    and game_date_key(deduped_rows[-1].get("game_date")) == row_key
                ):
                    deduped_rows[-1] = row
                else:
                    deduped_rows.append(row)

            sampled_rows = _downsample_preserving_endpoints(deduped_rows, max_pts)
            points = [
                {
                    "snapshot_id": int(row["id"]),
                    "game_date": row["game_date"],
                    "captured_at": row["captured_at"],
                    **{field: row.get(field) for field in _TELEMETRY_METRIC_FIELDS},
                }
                for row in sampled_rows
            ]

            milestones: list[dict[str, Any]] = []
            total_milestones = 0
            milestones_truncated = False
            if live_rows:
                first_key = game_date_key(live_rows[0]["game_date"])
                last_key = game_date_key(live_rows[-1]["game_date"])
                placeholders = ",".join("?" for _ in _TIMELINE_MILESTONE_EVENT_TYPES)
                event_rows = self._conn.execute(
                    f"""
                    SELECT e.id, e.game_date, e.event_type, e.summary, e.data_json, e.to_snapshot_id
                    FROM events e
                    JOIN sessions s ON s.id = e.session_id
                    WHERE s.save_id = ?
                      AND e.event_type IN ({placeholders})
                    ORDER BY e.captured_at ASC, e.id ASC;
                    """,
                    (save_id, *sorted(_TIMELINE_MILESTONE_EVENT_TYPES)),
                ).fetchall()
                seen_milestones: set[tuple[Any, Any, Any]] = set()
                sortable_milestones: list[tuple[tuple[int, int, int], int, dict[str, Any]]] = []
                for row in event_rows:
                    ev = dict(row)
                    if not _on_live_timeline(ev, superseded):
                        continue
                    ev_key = game_date_key(ev.get("game_date"))
                    if ev_key is None:
                        continue
                    if (first_key is not None and ev_key < first_key) or (
                        last_key is not None and ev_key > last_key
                    ):
                        continue
                    dedupe_key = (ev_key, ev.get("event_type"), ev.get("summary"))
                    if dedupe_key in seen_milestones:
                        continue
                    seen_milestones.add(dedupe_key)
                    sortable_milestones.append(
                        (
                            ev_key,
                            int(ev["id"]),
                            {
                                "id": int(ev["id"]),
                                "game_date": ev.get("game_date"),
                                "event_type": ev.get("event_type"),
                                "summary": str(ev.get("summary") or "")[:240],
                                "display": event_display(ev),
                            },
                        )
                    )
                sortable_milestones.sort(key=lambda item: (item[0], item[1]))
                ordered_milestones = [item[2] for item in sortable_milestones]
                total_milestones = len(ordered_milestones)
                milestones, milestones_truncated = _select_ranked_milestones(
                    ordered_milestones, max_items=40
                )

        return {
            "save_id": save_id,
            "total_snapshots": len(live_rows),
            "point_count": len(points),
            "downsampled": len(points) < len(deduped_rows),
            "first_date": live_rows[0]["game_date"] if live_rows else None,
            "last_date": live_rows[-1]["game_date"] if live_rows else None,
            "points": points,
            "milestones": milestones,
            "total_milestones": total_milestones,
            "milestones_truncated": milestones_truncated,
        }

    def get_campaign_catchup(self, *, save_id: str, language: str = "en") -> dict[str, Any]:
        """Return a deterministic, zero-LLM 'Since You Last Played' campaign brief."""
        with self._lock:
            sessions = self._conn.execute(
                """
                SELECT id, empire_name, started_at, ended_at, last_game_date,
                       previous_session_snapshot_id
                FROM sessions
                WHERE save_id = ?
                ORDER BY started_at ASC, id ASC;
                """,
                (save_id,),
            ).fetchall()
            if not sessions:
                raise KeyError(f"Playthrough not found: {save_id}")

            session_checkpoints = {
                str(s["id"]): int(s["previous_session_snapshot_id"])
                for s in sessions
                if s["previous_session_snapshot_id"] is not None
            }

            meta_row = self._conn.execute(
                "SELECT display_label FROM playthrough_metadata WHERE save_id = ? LIMIT 1;",
                (save_id,),
            ).fetchone()
            display_label = (
                str(meta_row["display_label"]).strip()
                if meta_row and meta_row["display_label"]
                else None
            )
            empire_name = display_label or next(
                (str(s["empire_name"]) for s in reversed(sessions) if s["empire_name"]),
                "Unknown Empire",
            )

            raw_rows = self._conn.execute(
                """
                SELECT sn.id, sn.session_id, sn.captured_at, sn.game_date, sn.save_hash,
                       sn.military_power, sn.colony_count, sn.wars_count,
                       sn.energy_net, sn.alloys_net, sn.tech_power,
                       sn.economy_power, sn.total_pops, sn.research_total, sn.trade_net
                FROM snapshots sn
                JOIN sessions s ON s.id = sn.session_id
                WHERE s.save_id = ?
                ORDER BY sn.id ASC;
                """,
                (save_id,),
            ).fetchall()

            live_rows, live_ids, superseded = _live_timeline_rows(raw_rows)
            latest_raw_row = dict(raw_rows[-1]) if raw_rows else None
            latest_dated_row = live_rows[-1] if live_rows else None
            latest_snapshot_undated = bool(
                latest_raw_row is not None
                and game_date_key(latest_raw_row.get("game_date")) is None
                and (
                    latest_dated_row is None
                    or int(latest_raw_row["id"]) > int(latest_dated_row["id"])
                )
            )
            effective_date_key = (
                game_date_key(latest_dated_row["game_date"])
                if latest_dated_row is not None
                else None
            )

            # Only include cached Chronicle prose whose snapshot anchors and coverage
            # belong to the live branch (never abandoned-future prose after a rewind).
            latest_chapter: dict[str, Any] | None = None
            current_era_excerpt: str | None = None
            cached_chronicle = self.get_cached_chronicle_for_save(save_id, language=language)
            if cached_chronicle and live_ids:
                with contextlib.suppress(ValueError, TypeError, AttributeError):
                    ch_data = load_chapters_data(cached_chronicle)
                    if not ch_data.get("reset_tombstone"):
                        raw_chapters = [
                            ch for ch in ch_data.get("chapters", []) if isinstance(ch, dict)
                        ]
                        any_chapter_superseded = False
                        live_chapters: list[tuple[int, dict[str, Any]]] = []
                        for idx, ch in enumerate(raw_chapters, start=1):
                            end_snap = ch.get("end_snapshot_id")
                            if end_snap is not None:
                                try:
                                    end_snap_id = int(end_snap)
                                except (TypeError, ValueError):
                                    continue
                                if end_snap_id not in live_ids:
                                    any_chapter_superseded = True
                                    continue
                            ch_cov_key = game_date_key(
                                ch.get("coverage_date") or ch.get("end_date")
                            )
                            if (
                                ch_cov_key is not None
                                and effective_date_key is not None
                                and ch_cov_key > effective_date_key
                            ):
                                any_chapter_superseded = True
                                continue
                            live_chapters.append((int(ch.get("number") or idx), ch))

                        if live_chapters:
                            ch_num, last_ch = live_chapters[-1]
                            latest_chapter = {
                                "number": ch_num,
                                "title": str(last_ch.get("title") or ""),
                                "start_date": last_ch.get("start_date"),
                                "end_date": last_ch.get("end_date"),
                                "summary": str(last_ch.get("summary") or "").strip(),
                                "excerpt": _excerpt_text(last_ch.get("narrative")),
                            }

                        era_cache = ch_data.get("current_era_cache")
                        era = era_cache.get("current_era") if isinstance(era_cache, dict) else None
                        if isinstance(era, dict) and era.get("narrative"):
                            era_valid = not any_chapter_superseded
                            era_start_snap = ch_data.get("current_era_start_snapshot_id")
                            if era_valid and era_start_snap is not None:
                                try:
                                    era_valid = int(era_start_snap) in live_ids
                                except (TypeError, ValueError):
                                    era_valid = False
                            era_bundle = era.get("source_bundle")
                            if (
                                era_valid
                                and isinstance(era_bundle, dict)
                                and era_bundle.get("end_snapshot_id") is not None
                            ):
                                try:
                                    era_valid = int(era_bundle["end_snapshot_id"]) in live_ids
                                except (TypeError, ValueError):
                                    era_valid = False
                            era_cov_key = game_date_key(
                                era.get("coverage_date")
                                or (
                                    era_cache.get("coverage_date")
                                    if isinstance(era_cache, dict)
                                    else None
                                )
                                or ch_data.get("coverage_date")
                            )
                            if (
                                era_valid
                                and era_cov_key is not None
                                and effective_date_key is not None
                                and era_cov_key > effective_date_key
                            ):
                                era_valid = False
                            if era_valid:
                                current_era_excerpt = _excerpt_text(era.get("narrative"))

            if not live_rows and latest_raw_row is None:
                return {
                    "save_id": save_id,
                    "empire_name": empire_name,
                    "has_history": False,
                    "comparison_basis": "no_snapshots",
                    "session_count": len(sessions),
                    "snapshot_count": 0,
                    "latest_snapshot_undated": False,
                    "from_date": None,
                    "to_date": None,
                    "years_elapsed": None,
                    "current": None,
                    "previous": None,
                    "deltas": None,
                    "recent_events": [],
                    "latest_chapter": latest_chapter,
                    "current_era_excerpt": current_era_excerpt,
                }

            baseline_row: dict[str, Any] | None = None
            comparison_basis = "single_snapshot"

            if latest_snapshot_undated and latest_raw_row is not None:
                current_row = latest_raw_row
                current_key = None
                if latest_dated_row is not None:
                    baseline_row = latest_dated_row
                    comparison_basis = "within_session"
                elif len(raw_rows) >= 2:
                    baseline_row = dict(raw_rows[-2])
                    comparison_basis = "within_session"
            else:
                current_row = live_rows[-1]
                current_key = game_date_key(current_row["game_date"])
                prev_session_rows = [
                    r for r in live_rows[:-1] if r["session_id"] != current_row["session_id"]
                ]

                if prev_session_rows:
                    last_prev = prev_session_rows[-1]
                    last_prev_key = game_date_key(last_prev["game_date"])
                    if (
                        last_prev_key is not None
                        and current_key is not None
                        and last_prev_key < current_key
                    ):
                        baseline_row = last_prev
                        comparison_basis = "since_previous_session"
                    else:
                        # Player just reopened on the same date as the previous session:
                        # summarize the previous play session's arc instead of all-zero deltas.
                        prev_sid = last_prev["session_id"]
                        prev_sid_rows = [
                            r for r in prev_session_rows if r["session_id"] == prev_sid
                        ]
                        first_prev_key = game_date_key(prev_sid_rows[0]["game_date"])
                        if (
                            first_prev_key is not None
                            and current_key is not None
                            and first_prev_key < current_key
                        ):
                            baseline_row = prev_sid_rows[0]
                        else:
                            earlier = [
                                r
                                for r in live_rows[:-1]
                                if (rk := game_date_key(r["game_date"])) is not None
                                and current_key is not None
                                and rk < current_key
                            ]
                            baseline_row = earlier[-1] if earlier else prev_sid_rows[0]
                        comparison_basis = "previous_session"
                elif len(live_rows) >= 2:
                    # Desktop ingestion reuses an open session across restarts. Check the
                    # persisted restart checkpoint and wall-clock play breaks so returning
                    # players see their recent session delta instead of 2200 -> present.
                    live_index_by_id = {int(r["id"]): idx for idx, r in enumerate(live_rows)}
                    checkpoint_idx: int | None = None
                    ckpt_id = session_checkpoints.get(str(current_row["session_id"]))
                    if ckpt_id is not None and ckpt_id in live_index_by_id:
                        idx = live_index_by_id[ckpt_id]
                        if idx < len(live_rows) - 1:
                            checkpoint_idx = idx

                    gap_idx: int | None = None
                    for i in range(len(live_rows) - 1, 0, -1):
                        curr_ts = live_rows[i].get("captured_at")
                        prev_ts = live_rows[i - 1].get("captured_at")
                        if (
                            isinstance(curr_ts, (int, float))
                            and isinstance(prev_ts, (int, float))
                            and (curr_ts - prev_ts) >= _CATCHUP_SESSION_GAP_SECONDS
                        ):
                            gap_idx = i - 1
                            break

                    boundary_idx: int | None = None
                    if checkpoint_idx is not None and gap_idx is not None:
                        boundary_idx = max(checkpoint_idx, gap_idx)
                    elif checkpoint_idx is not None:
                        boundary_idx = checkpoint_idx
                    elif gap_idx is not None:
                        boundary_idx = gap_idx

                    if boundary_idx is not None:
                        boundary_row = live_rows[boundary_idx]
                        boundary_key = game_date_key(boundary_row["game_date"])
                        if (
                            boundary_key is not None
                            and current_key is not None
                            and boundary_key < current_key
                        ):
                            baseline_row = boundary_row
                            comparison_basis = "since_previous_session"
                        else:
                            # Same-date reload after restart/break: recap the burst ending at boundary.
                            burst_start = 0
                            for i in range(boundary_idx, 0, -1):
                                curr_ts = live_rows[i].get("captured_at")
                                prev_ts = live_rows[i - 1].get("captured_at")
                                if (
                                    isinstance(curr_ts, (int, float))
                                    and isinstance(prev_ts, (int, float))
                                    and (curr_ts - prev_ts) >= _CATCHUP_SESSION_GAP_SECONDS
                                ):
                                    burst_start = i
                                    break
                            burst_key = game_date_key(live_rows[burst_start]["game_date"])
                            if (
                                burst_key is not None
                                and current_key is not None
                                and burst_key < current_key
                            ):
                                baseline_row = live_rows[burst_start]
                            else:
                                earlier = [
                                    r
                                    for r in live_rows[:boundary_idx]
                                    if (rk := game_date_key(r["game_date"])) is not None
                                    and current_key is not None
                                    and rk < current_key
                                ]
                                baseline_row = earlier[-1] if earlier else live_rows[0]
                            comparison_basis = "previous_session"
                    else:
                        baseline_row = live_rows[0]
                        comparison_basis = "within_session"

            current_metrics = {field: current_row.get(field) for field in _TELEMETRY_METRIC_FIELDS}
            previous_metrics = (
                {field: baseline_row.get(field) for field in _TELEMETRY_METRIC_FIELDS}
                if baseline_row is not None
                else None
            )
            deltas: dict[str, int | float | None] | None = None
            if previous_metrics is not None:
                deltas = {}
                for field in _TELEMETRY_METRIC_FIELDS:
                    curr_val = current_metrics.get(field)
                    prev_val = previous_metrics.get(field)
                    if curr_val is None or prev_val is None:
                        deltas[field] = None
                    elif isinstance(curr_val, int) and isinstance(prev_val, int):
                        deltas[field] = curr_val - prev_val
                    else:
                        deltas[field] = round(float(curr_val) - float(prev_val), 2)

            from_date = baseline_row["game_date"] if baseline_row is not None else None
            to_date = current_row["game_date"]
            years_elapsed = _game_years_elapsed(from_date, to_date)

            # Gather live-timeline events in the comparison window.
            recent_events: list[dict[str, Any]] = []
            if baseline_row is not None:
                window_events = self._get_events_in_snapshot_id_range(
                    save_id=save_id,
                    from_snapshot_id=int(baseline_row["id"]),
                    to_snapshot_id=int(current_row["id"]),
                )
                filtered_window = [ev for ev in window_events if _on_live_timeline(ev, superseded)]
                if game_date_key(to_date) is not None:
                    filtered_window = events_between_dates(filtered_window, from_date, to_date)
                notable = [
                    ev
                    for ev in filtered_window
                    if ev.get("event_type") in _CATCHUP_NOTABLE_EVENT_TYPES
                ]
                chosen_pool = notable if notable else filtered_window
                deduped_events: list[dict[str, Any]] = []
                seen_ev: set[tuple[Any, Any, Any]] = set()
                for ev in chosen_pool:
                    key = (
                        game_date_key(ev.get("game_date")) or ev.get("game_date"),
                        ev.get("event_type"),
                        ev.get("summary"),
                    )
                    if key in seen_ev:
                        continue
                    seen_ev.add(key)
                    deduped_events.append(
                        {
                            "id": int(ev["id"]),
                            "game_date": ev.get("game_date"),
                            "event_type": ev.get("event_type"),
                            "summary": str(ev.get("summary") or "")[:240],
                            "display": event_display(ev),
                        }
                    )
                recent_events = _select_catchup_events(deduped_events)

        return {
            "save_id": save_id,
            "empire_name": empire_name,
            "has_history": baseline_row is not None,
            "comparison_basis": comparison_basis,
            "session_count": len(sessions),
            "snapshot_count": len(live_rows),
            "latest_snapshot_undated": latest_snapshot_undated,
            "from_date": from_date,
            "to_date": to_date,
            "years_elapsed": years_elapsed,
            "current": current_metrics,
            "previous": previous_metrics,
            "deltas": deltas,
            "recent_events": recent_events,
            "latest_chapter": latest_chapter,
            "current_era_excerpt": current_era_excerpt,
        }

    def _get_events_by_id(
        self, *, save_id: str, events: list[dict[str, Any]]
    ) -> dict[int, dict[str, Any]]:
        ids = [event["id"] for event in events if isinstance(event.get("id"), int)]
        if not ids:
            return {}
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT e.id, e.game_date, e.event_type, e.summary, e.data_json
                FROM events e
                JOIN sessions s ON s.id = e.session_id
                WHERE s.save_id = ? AND e.id IN ({",".join("?" for _ in ids)});
                """,
                (save_id, *ids),
            ).fetchall()
        return {int(row["id"]): dict(row) for row in rows}

    def get_chapter_source_events(
        self,
        *,
        save_id: str,
        chapter_number: int,
        language: str = "en",
        expected_chapter_id: str | None = None,
    ) -> dict[str, Any]:
        """Return bounded recorded source events for one Chronicle chapter on demand."""
        normalized_language = normalize_language(language)
        if self.get_playthrough(save_id, language=normalized_language) is None:
            raise KeyError(f"Playthrough not found: {save_id}")
        cached = self.get_cached_chronicle_for_save(save_id, language=normalized_language)
        if not cached:
            raise KeyError("Chronicle not found")
        data = load_chapters_data(cached)
        if data.get("reset_tombstone"):
            raise KeyError("Chronicle not found")

        # Match the reader's 1-based positional numbering fallback for legacy chapters
        # without an explicit `number` field.
        chapter: dict[str, Any] | None = None
        for idx, ch in enumerate(data.get("chapters", []), start=1):
            if not isinstance(ch, dict):
                continue
            resolved_num = ch.get("number")
            if resolved_num is None:
                resolved_num = idx
            if resolved_num == chapter_number:
                chapter = ch
                break
        if chapter is None:
            raise KeyError("Chapter not found")

        chapter_id = str(chapter.get("id") or "")
        if expected_chapter_id and chapter_id and expected_chapter_id != chapter_id:
            raise ChronicleConflict(
                "This chapter changed since it was opened. Refresh the Chronicle to view its latest source events."
            )

        bundle = chapter.get("source_bundle")
        if isinstance(bundle, dict) and isinstance(bundle.get("events"), list):
            raw_bundle_events = [item for item in bundle["events"] if isinstance(item, dict)]
            capped = raw_bundle_events[:_CHAPTER_SOURCE_EVENTS_MAX]
            normalized = source_events(capped)
            stored = self._get_events_by_id(save_id=save_id, events=normalized)
            source = "recorded_bundle"
            raw_total = bundle.get("source_event_count")
            if (
                isinstance(raw_total, int)
                and not isinstance(raw_total, bool)
                and raw_total >= len(normalized)
            ):
                total_event_count = raw_total
            else:
                total_event_count = len(raw_bundle_events)
            partial_coverage = bool(bundle.get("partial_coverage")) or (
                len(raw_bundle_events) > _CHAPTER_SOURCE_EVENTS_MAX
            )
        else:
            raw_events = self.get_events_in_snapshot_range(
                save_id=save_id,
                from_snapshot_id=chapter.get("start_snapshot_id"),
                to_snapshot_id=chapter.get("end_snapshot_id"),
            )
            dated_events = events_between_dates(
                raw_events,
                chapter.get("start_date"),
                chapter.get("end_date"),
            )
            total_event_count = len(dated_events)
            partial_coverage = total_event_count > _CHAPTER_SOURCE_EVENTS_MAX
            selected_events = _select_chapter_events_prioritized(
                dated_events, max_items=_CHAPTER_SOURCE_EVENTS_MAX
            )
            normalized = source_events(selected_events)
            stored = {event["id"]: event for event in selected_events}
            source = "history_range"

        for event in normalized:
            row = stored.get(event["id"])
            # A bundle keeps its own copy of the summary; only the same event may speak for it.
            same = row is not None and all(
                row[key] == event[key] for key in ("game_date", "event_type", "summary")
            )
            event["display"] = event_display(row) if same else None

        return {
            "save_id": save_id,
            "chapter_number": chapter_number,
            "chapter_id": chapter_id or None,
            "title": str(chapter.get("title") or f"Chapter {chapter_number}"),
            "start_date": chapter.get("start_date"),
            "end_date": chapter.get("end_date"),
            "source": source,
            "total_event_count": total_event_count,
            "partial_coverage": partial_coverage,
            "events": normalized,
        }

    def commit_legacy_chronicle(
        self,
        *,
        session_id: str,
        expected_revision: str,
        chronicle_text: str,
        event_count: int,
        snapshot_count: int,
        coverage_date: str | None,
    ) -> dict[str, Any]:
        """Apply the same revision/lifecycle guarantee to old session-scoped prose."""
        with self.transaction(immediate=True):
            session = self.get_session_by_id(session_id)
            if not session:
                raise ChronicleConflict(
                    "The session was deleted while this Chronicle was prepared."
                )
            playthrough = (
                self.get_playthrough(session["save_id"]) if session.get("save_id") else None
            )
            if playthrough and playthrough.get("is_trashed"):
                raise ChronicleConflict(
                    "The campaign was archived while this Chronicle was prepared."
                )
            cached = self.get_cached_chronicle(session_id)
            data = load_chapters_data(cached)
            if chronicle_revision(data) != expected_revision:
                raise ChronicleConflict("The Chronicle changed while this update was prepared.")
            data.update(
                revision_id=uuid.uuid4().hex,
                content_generated_at=datetime.now(timezone.utc).isoformat(),
                coverage_date=coverage_date,
            )
            self.upsert_cached_chronicle(
                session_id=session_id,
                chronicle_text=chronicle_text,
                chapters_json=json_dumps(data),
                event_count=event_count,
                snapshot_count=snapshot_count,
            )
            return self.get_cached_chronicle(session_id) or {}

    def commit_chronicle(
        self,
        *,
        save_id: str,
        session_id: str,
        language: str,
        expected_revision: str,
        chapters_data: dict[str, Any],
        event_count: int,
        snapshot_count: int,
        record_undo: bool = True,
        external_write: bool = False,
        expected_story_revision: str | None = None,
    ) -> dict[str, Any]:
        """Commit one prepared replacement only while its source archive still exists.

        Provider calls happen before this short transaction. All mutation surfaces
        use the same revision comparison, including edits in another process.
        """
        # MCP already holds the same lock and a short transaction. Native API and
        # generation enter here without one; neither path nests BEGIN statements.
        with (
            self._lock,
            nullcontext() if self._conn.in_transaction else self.transaction(immediate=True),
        ):
            session = self._conn.execute(
                """SELECT s.id FROM sessions s LEFT JOIN playthrough_metadata p
                   ON p.save_id=s.save_id WHERE s.id=? AND s.save_id=?
                   AND p.trashed_at IS NULL""",
                (session_id, save_id),
            ).fetchone()
            if not session:
                raise ChronicleConflict(
                    "The campaign was removed or archived while this Chronicle was prepared."
                )
            if expected_story_revision is not None:
                from backend.core.story_continuity import StoryContinuity

                if (
                    StoryContinuity(self).context(save_id, language=language)["revision"]
                    != expected_story_revision
                ):
                    raise ChronicleConflict(
                        "The story continuation changed while this Chronicle was prepared."
                    )
            cached = self.get_cached_chronicle_for_save(save_id, language=language)
            before = load_chapters_data(cached)
            if chronicle_revision(before) != expected_revision:
                raise ChronicleConflict(
                    "The Chronicle changed while this update was prepared. Read the newer version before retrying."
                )
            candidate = load_chapters_data({"chapters_json": json_dumps(chapters_data)})
            candidate.pop("reset_tombstone", None)
            if record_undo:
                undo = deepcopy(before.get("chapter_undo") or {})
                previous = {
                    str(ch.get("id")): ch
                    for ch in before.get("chapters", [])
                    if isinstance(ch, dict)
                }
                for chapter in candidate.get("chapters", []):
                    if not isinstance(chapter, dict):
                        continue
                    old = previous.get(str(chapter.get("id")))
                    if old and any(
                        old.get(k) != chapter.get(k)
                        for k in ("title", "narrative", "sections", "summary", "epigraph")
                    ):
                        key = str(chapter["id"])
                        backup = deepcopy(old)
                        backup["_archive_written_at"] = before.get("content_generated_at") or (
                            cached or {}
                        ).get("generated_at")
                        undo[key] = [*(undo.get(key) or []), backup][-5:]
                candidate["chapter_undo"] = undo
            # A fresh nonce prevents reset/undo ABA and distinguishes accepted writes.
            candidate["revision_id"] = uuid.uuid4().hex
            history = candidate.get("external_edit_history") or []
            if history and external_write:
                history[-1]["resulting_revision"] = chronicle_revision(candidate)
            self.upsert_chronicle_by_save_id(
                save_id=save_id,
                session_id=session_id,
                language=language,
                chronicle_text=assemble_chronicle(candidate),
                chapters_json=json_dumps(candidate),
                event_count=event_count,
                snapshot_count=snapshot_count,
            )
            return self.get_cached_chronicle_for_save(save_id, language=language) or {}

    def edit_chronicle_chapter(
        self,
        *,
        save_id: str,
        chapter_number: int,
        language: str,
        expected_revision: str,
        narrative: str = "",
        title: str | None = None,
        undo: bool = False,
    ) -> dict[str, Any]:
        """Edit or undo one chapter without replacing unrelated chapter revisions."""
        cached = self.get_cached_chronicle_for_save(save_id, language=language)
        if not cached:
            raise KeyError("Chronicle not found")
        data = load_chapters_data(cached)
        if chronicle_revision(data) != expected_revision:
            raise ChronicleConflict("The Chronicle changed. Read the newer version before editing.")
        chapters = data.get("chapters", [])
        chapter = next((ch for ch in chapters if ch.get("number") == chapter_number), None)
        if chapter is None:
            raise KeyError("Chapter not found")
        if undo:
            history = (data.get("chapter_undo") or {}).get(str(chapter["id"])) or []
            if not history:
                raise ValueError("This chapter has no previous revision to restore")
            restored = deepcopy(history[-1])
            previous_written_at = restored.pop("_archive_written_at", None)
            chapters[chapters.index(chapter)] = restored
            data["chapter_undo"][str(chapter["id"])] = history[:-1]
            dates = [previous_written_at]
            for item in chapters:
                dates.extend(
                    [
                        item.get("generated_at"),
                        item.get("edited_at"),
                        (item.get("external_edit") or {}).get("updated_at"),
                    ]
                )
            era_cache = data.get("current_era_cache") or {}
            dates.append(era_cache.get("generated_at"))
            data["content_generated_at"] = max(
                (date for date in dates if isinstance(date, str) and date), default=""
            )
        else:
            normalized = narrative.replace("\r\n", "\n").strip()
            if not normalized or len(normalized) > 100_000:
                raise ValueError("Chapter narrative must contain 1–100000 characters")
            if title is not None:
                normalized_title = title.strip()
                if not normalized_title or len(normalized_title) > 200:
                    raise ValueError("Chapter title must contain 1–200 characters")
                chapter["title"] = normalized_title
            chapter.update(
                narrative=normalized,
                sections=None,
                epigraph="",
                manual_edit_locked=True,
                source="player_edit",
            )
            # A generated summary can now contradict the player's correction.
            chapter["summary"] = ""
            chapter["edited_at"] = datetime.now(timezone.utc).isoformat()
            data["content_generated_at"] = chapter["edited_at"]
        for later in chapters:
            if later.get("number", 0) > chapter_number:
                later["context_stale"] = True
        era = (data.get("current_era_cache") or {}).get("current_era")
        if isinstance(era, dict):
            era["context_stale"] = True
        return self.commit_chronicle(
            save_id=save_id,
            session_id=str(cached["session_id"]),
            language=language,
            expected_revision=expected_revision,
            chapters_data=data,
            event_count=int(cached.get("event_count") or 0),
            snapshot_count=int(cached.get("snapshot_count") or 0),
            record_undo=not undo,
        )

    def get_chronicle_snapshot_range(
        self, save_id: str, upper_snapshot_id: int | None = None
    ) -> dict[str, Any]:
        """Keep the current capture boundary, starting at the earliest recorded game date."""
        with self._lock:
            bounds = self._conn.execute(
                """SELECT MIN(sn.id) first_id, MAX(sn.id) last_id, COUNT(*) n
                   FROM snapshots sn JOIN sessions s ON s.id=sn.session_id
                   WHERE s.save_id=? AND (? IS NULL OR sn.id<=?)""",
                (save_id, upper_snapshot_id, upper_snapshot_id),
            ).fetchone()
            if not bounds or not bounds["n"]:
                return {"snapshot_count": 0}
            # A campaign can first be observed in 2308 and then loaded in 2303.
            # Capture order still identifies the current source, but cannot define
            # the start of its history. Keep the date and ID from the same row.
            first = self._conn.execute(
                """SELECT sn.id FROM snapshots sn JOIN sessions s ON s.id=sn.session_id
                   WHERE s.save_id=? AND sn.id<=? AND NULLIF(sn.game_date, '') IS NOT NULL
                   ORDER BY sn.game_date ASC, sn.id ASC LIMIT 1""",
                (save_id, bounds["last_id"]),
            ).fetchone()
            first_id = first["id"] if first else bounds["first_id"]
            dates = {
                row["id"]: row["game_date"]
                for row in self._conn.execute(
                    "SELECT id, game_date FROM snapshots WHERE id IN (?,?)",
                    (first_id, bounds["last_id"]),
                ).fetchall()
            }
            return {
                "first_snapshot_id": first_id,
                "last_snapshot_id": bounds["last_id"],
                "first_game_date": dates.get(first_id),
                "last_game_date": dates.get(bounds["last_id"]),
                "snapshot_count": bounds["n"],
            }

    def get_historical_chronicle_briefing(self, save_id: str, snapshot_id: int) -> dict[str, Any]:
        """Use verified context at the chapter boundary, never the mutable latest state."""
        with self._lock:
            row = self._conn.execute(
                """SELECT sn.game_date,sn.full_briefing_json,sn.event_state_json FROM snapshots sn
                   JOIN sessions s ON s.id=sn.session_id WHERE s.save_id=? AND sn.id=?""",
                (save_id, snapshot_id),
            ).fetchone()
            if not row:
                return {}
            from backend.core.chronicle_store import compact_chronicle_context

            for raw in (row["full_briefing_json"], row["event_state_json"]):
                try:
                    data = json.loads(raw or "{}")
                    if data.get("chronicle_context"):
                        context = deepcopy(data["chronicle_context"])
                        context.setdefault("meta", {})["date"] = row["game_date"]
                        return context
                    if data.get("identity"):
                        context = compact_chronicle_context(data)
                        context["meta"]["date"] = row["game_date"]
                        return context
                except (ValueError, AttributeError):
                    continue
            # Legacy rows lack historical politics. Only date/version and the founding
            # empire name may be supplied; latest politics would be imagined backfill.
            baseline = self._conn.execute(
                """SELECT sn.full_briefing_json FROM snapshots sn JOIN sessions s ON s.id=sn.session_id
                   WHERE s.save_id=? AND sn.id<=? AND sn.full_briefing_json IS NOT NULL
                   ORDER BY sn.id ASC LIMIT 1""",
                (save_id, snapshot_id),
            ).fetchone()
            try:
                initial = json.loads(baseline[0]) if baseline else {}
            except ValueError:
                initial = {}
            meta = initial.get("meta") or {}
            return {
                "meta": {"date": row["game_date"]},
                "identity": {"empire_name": meta.get("empire_name")},
                "historical_context_limited": True,
            }

    def upsert_chronicle_by_save_id(
        self,
        *,
        save_id: str,
        session_id: str,
        chronicle_text: str,
        chapters_json: str,
        event_count: int,
        snapshot_count: int,
        language: str = "en",
    ) -> None:
        """Insert or update chronicle keyed by save_id."""
        with self._lock:
            # Check if chronicle exists for this save_id
            existing_by_save = self._conn.execute(
                "SELECT id FROM cached_chronicles WHERE save_id = ? AND language = ?",
                (save_id, language),
            ).fetchone()

            if existing_by_save:
                self._conn.execute(
                    """
                    UPDATE cached_chronicles
                    SET chronicle_text = ?,
                        chapters_json = ?,
                        event_count = ?,
                        snapshot_count = ?,
                        session_id = ?,
                        generated_at = datetime('now')
                    WHERE save_id = ? AND language = ?
                    """,
                    (
                        chronicle_text,
                        chapters_json,
                        event_count,
                        snapshot_count,
                        session_id,
                        save_id,
                        language,
                    ),
                )
            else:
                # Check if there's a legacy record for this session_id (without save_id)
                existing_by_session = self._conn.execute(
                    """
                    SELECT id FROM cached_chronicles
                    WHERE session_id = ? AND language = ? AND (save_id IS NULL OR save_id = '')
                    """,
                    (session_id, language),
                ).fetchone()

                if existing_by_session:
                    # Migrate existing record to use save_id
                    self._conn.execute(
                        """
                        UPDATE cached_chronicles
                        SET save_id = ?,
                            language = ?,
                            chronicle_text = ?,
                            chapters_json = ?,
                            event_count = ?,
                            snapshot_count = ?,
                            generated_at = datetime('now')
                        WHERE session_id = ? AND language = ?
                        """,
                        (
                            save_id,
                            language,
                            chronicle_text,
                            chapters_json,
                            event_count,
                            snapshot_count,
                            session_id,
                            language,
                        ),
                    )
                else:
                    # Insert new record
                    self._conn.execute(
                        """
                        INSERT INTO cached_chronicles
                            (id, session_id, save_id, language, chronicle_text, chapters_json, event_count, snapshot_count)
                        VALUES (lower(hex(randomblob(16))), ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            save_id,
                            language,
                            chronicle_text,
                            chapters_json,
                            event_count,
                            snapshot_count,
                        ),
                    )


_default_db: GameDatabase | None = None


def get_default_db(db_path: str | Path | None = None) -> GameDatabase:
    """Get (and initialize) the singleton DB instance.

    If db_path is provided, a separate instance is returned (not cached).
    """
    global _default_db
    if db_path is not None:
        return GameDatabase(db_path=db_path)

    if _default_db is None:
        _default_db = GameDatabase()

        # Best-effort background maintenance for older DBs.
        # Keeps startup fast while preventing unbounded full JSON accumulation.
        def _maintenance(db: GameDatabase) -> None:
            with contextlib.suppress(Exception):
                db.backfill_latest_briefings_all_sessions(limit_sessions=500)
            with contextlib.suppress(Exception):
                db.enforce_full_briefing_retention_all_sessions(
                    keep_recent=DEFAULT_KEEP_FULL_BRIEFINGS_RECENT, keep_first=True
                )
            with contextlib.suppress(Exception):
                db.maybe_checkpoint_wal()

        with contextlib.suppress(Exception):
            threading.Thread(
                target=_maintenance,
                args=(_default_db,),
                daemon=True,
                name="db-maintenance",
            ).start()
    return _default_db
