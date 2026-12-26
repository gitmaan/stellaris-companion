"""
History helpers for Phase 3 snapshot recording.

Milestone 1: record a snapshot on save detection without re-parsing.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.core.database import GameDatabase
from backend.core.json_utils import json_dumps
from backend.core.utils import compute_legacy_snapshot_fingerprint, safe_float, safe_int

logger = logging.getLogger(__name__)


class _SupersededCommit(Exception):
    """Internal control-flow signal to abort a superseded DB transaction cleanly."""


def extract_campaign_id_from_gamestate(gamestate: str) -> str | None:
    """Extract a stable campaign identifier from the gamestate text.

    Stellaris saves include a top-level `galaxy={ ... name=\"<uuid>\" ... }`.
    That UUID is a strong campaign discriminator across multiple runs.
    """
    if not gamestate:
        return None

    # Find the galaxy block (near the start of the file in practice).
    start = gamestate.find("\ngalaxy=")
    if start == -1:
        if gamestate.startswith("galaxy="):
            start = 0
        else:
            return None

    # Search a bounded window for the galaxy name UUID.
    window = gamestate[start : start + 20000]
    key = 'name="'
    pos = window.find(key)
    if pos == -1:
        return None
    end = window.find('"', pos + len(key))
    if end == -1:
        return None
    value = window[pos + len(key) : end].strip()
    return value or None


def extract_galaxy_settings_from_gamestate(
    gamestate: str | None,
) -> dict[str, Any] | None:
    """Extract a few stable galaxy/game settings used for milestone events."""
    if not gamestate:
        return None

    start = gamestate.find("\ngalaxy=")
    if start == -1:
        if gamestate.startswith("galaxy="):
            start = 0
        else:
            return None

    window = gamestate[start : start + 25000]

    def _find_int(key: str) -> int | None:
        import re

        m = re.search(rf"\b{key}\s*=\s*(\d+)\b", window)
        return int(m.group(1)) if m else None

    def _find_str(key: str) -> str | None:
        import re

        m = re.search(rf'\b{key}\s*=\s*"([^"]+)"', window)
        return m.group(1).strip() if m and m.group(1).strip() else None

    return {
        "galaxy_name": _find_str("name"),
        "mid_game_start": _find_int("mid_game_start"),
        "end_game_start": _find_int("end_game_start"),
        "victory_year": _find_int("victory_year"),
        "ironman": _find_str("ironman"),
        "difficulty": _find_str("difficulty"),
        "crisis_type": _find_str("crisis_type"),
    }


def compute_save_id(
    *,
    campaign_id: str | None,
    player_id: int | None,
    empire_name: str | None,
    save_path: Path | None,
) -> str:
    """Compute an identifier for a playthrough/save source.

    Priority:
    1) campaign_id (galaxy UUID) + player_id: robust across many campaigns in one folder.
    2) empire_name + save folder path: fallback when campaign_id is unavailable.
    """
    if campaign_id:
        pid = "" if player_id is None else str(int(player_id))
        raw = f"campaign:{campaign_id}|player:{pid}".encode("utf-8", errors="replace")
        return hashlib.sha1(raw).hexdigest()[:16]

    empire_part = (empire_name or "unknown").strip().lower()
    root = str(save_path.parent.resolve()) if save_path else "unknown"
    raw = f"empire:{empire_part}|root:{root}".encode("utf-8", errors="replace")
    return hashlib.sha1(raw).hexdigest()[:16]


def extract_snapshot_metrics(briefing: dict[str, Any]) -> dict[str, Any]:
    meta = briefing.get("meta", {}) if isinstance(briefing, dict) else {}
    military = briefing.get("military", {}) if isinstance(briefing, dict) else {}
    economy = briefing.get("economy", {}) if isinstance(briefing, dict) else {}
    territory = briefing.get("territory", {}) if isinstance(briefing, dict) else {}
    situation = briefing.get("situation", {}) if isinstance(briefing, dict) else {}

    game_date = meta.get("date")
    empire_name = meta.get("empire_name")
    campaign_id = meta.get("campaign_id")
    player_id = meta.get("player_id")

    net = economy.get("net_monthly", {}) if isinstance(economy.get("net_monthly", {}), dict) else {}
    key_resources = (
        economy.get("key_resources", {})
        if isinstance(economy.get("key_resources", {}), dict)
        else {}
    )
    resources = (
        economy.get("resources", {}) if isinstance(economy.get("resources", {}), dict) else {}
    )
    resources_summary = (
        resources.get("summary", {}) if isinstance(resources.get("summary", {}), dict) else {}
    )
    pop_statistics = (
        economy.get("pop_statistics", {})
        if isinstance(economy.get("pop_statistics", {}), dict)
        else {}
    )
    colonies = (
        territory.get("colonies", {}) if isinstance(territory.get("colonies", {}), dict) else {}
    )

    wars_count = safe_int(situation.get("war_count")) if isinstance(situation, dict) else None
    if wars_count is None:
        mil_wars = military.get("wars") if isinstance(military, dict) else None
        if isinstance(mil_wars, dict):
            if mil_wars.get("count") is not None:
                wars_count = safe_int(mil_wars.get("count"))
            elif isinstance(mil_wars.get("wars"), list):
                wars_count = len(mil_wars["wars"])

    total_pops = safe_int(colonies.get("total_population"))
    if total_pops is None:
        total_pops = safe_int(pop_statistics.get("total_pops"))

    research_total = safe_float(key_resources.get("research_total"))
    if research_total is None:
        research_total = safe_float(resources_summary.get("research_total"))

    return {
        "game_date": str(game_date) if game_date is not None else None,
        "empire_name": str(empire_name) if empire_name is not None else None,
        "campaign_id": str(campaign_id) if campaign_id is not None else None,
        "player_id": int(player_id) if isinstance(player_id, int) else None,
        "military_power": safe_int(military.get("military_power")),
        "colony_count": safe_int(colonies.get("total_count")),
        "wars_count": wars_count,
        "energy_net": safe_float(net.get("energy")),
        "alloys_net": safe_float(net.get("alloys")),
        "tech_power": safe_int(economy.get("tech_power")),
        "economy_power": safe_int(economy.get("economy_power")),
        "total_pops": total_pops,
        "research_total": research_total,
        "trade_net": safe_float(net.get("trade")),
    }


# Raise this when an update reads an unchanged save differently in a way that
# compute_events() would report, such as a corrected income or colony count.
# Snapshots stored before 1.4.0 have no reading version.
EVENT_READING_VERSION = 1


def build_event_state_from_briefing(briefing: dict[str, Any]) -> dict[str, Any]:
    """Build a compact state snapshot used for event detection and reporting.

    This intentionally excludes large, low-signal lists (planets, ship breakdowns, etc.)
    while preserving the keys consumed by `backend.core.events.compute_events()` and
    `backend.core.reporting`.
    """
    if not isinstance(briefing, dict):
        return {}

    meta = briefing.get("meta") if isinstance(briefing.get("meta"), dict) else {}
    military = briefing.get("military") if isinstance(briefing.get("military"), dict) else {}
    economy = briefing.get("economy") if isinstance(briefing.get("economy"), dict) else {}
    territory = briefing.get("territory") if isinstance(briefing.get("territory"), dict) else {}
    technology = briefing.get("technology") if isinstance(briefing.get("technology"), dict) else {}
    diplomacy = briefing.get("diplomacy") if isinstance(briefing.get("diplomacy"), dict) else {}

    net_monthly = economy.get("net_monthly") if isinstance(economy.get("net_monthly"), dict) else {}
    colonies = territory.get("colonies") if isinstance(territory.get("colonies"), dict) else {}

    # Keep only economy nets used by event detection (plus a few high-signal ones).
    economy_state = {
        "net_monthly": {
            k: net_monthly.get(k)
            for k in ("energy", "alloys", "consumer_goods", "food", "minerals")
            if k in net_monthly
        }
    }

    territory_state = (
        {"colonies": {"total_count": colonies.get("total_count")}} if colonies else {"colonies": {}}
    )

    # Military keys used by event detection/reporting.
    military_state = {
        k: military.get(k)
        for k in ("military_power", "military_fleets", "fleet_count")
        if k in military
    }

    technology_state: dict[str, Any] = {}
    if "completed_count" in technology:
        technology_state["completed_count"] = technology.get("completed_count")
    if "tech_count" in technology:
        technology_state["tech_count"] = technology.get("tech_count")
    elif "completed_count" in technology_state:
        technology_state["tech_count"] = technology_state["completed_count"]

    diplomacy_state = {}
    if "federation" in diplomacy:
        diplomacy_state["federation"] = diplomacy.get("federation")

    federation_details_raw = briefing.get("federation_details")
    federation_details_state: dict[str, Any] | None = None
    if isinstance(federation_details_raw, dict):
        filtered_fed = {
            k: federation_details_raw.get(k)
            for k in ("federation_id", "name", "type", "level")
            if k in federation_details_raw and federation_details_raw.get(k) is not None
        }
        if filtered_fed:
            federation_details_state = filtered_fed

    # History payload is already “small by design” (built by history enrichment helpers).
    history = briefing.get("history") if isinstance(briefing.get("history"), dict) else {}

    event_state: dict[str, Any] = {
        "reading_version": EVENT_READING_VERSION,
        "meta": {
            k: meta.get(k) for k in ("date", "empire_name", "campaign_id", "player_id") if k in meta
        },
        "military": military_state,
        "economy": economy_state,
        "territory": territory_state,
        "technology": technology_state,
        "diplomacy": diplomacy_state,
    }
    if federation_details_state:
        event_state["federation_details"] = federation_details_state
    if history:
        event_state["history"] = history

    nomad = briefing.get("nomad")
    if isinstance(nomad, dict) and nomad.get("is_nomadic") is True:
        reserves = nomad.get("operational_reserves")
        reserves = reserves if isinstance(reserves, dict) else {}
        # Same shape as the briefing so event detection reads either one.
        event_state["nomad"] = {
            "is_nomadic": True,
            "operational_reserves": {
                k: reserves.get(k) for k in ("stage", "current") if k in reserves
            },
        }

    return event_state


def build_history_enrichment(
    *,
    gamestate: str | None,
    player_id: int | None,
    precomputed_signals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the optional `history` payload stored with a snapshot.

    This is intentionally best-effort and returns an empty dict when inputs are missing.

    Args:
        gamestate: Raw gamestate string for regex-based extraction (legacy path).
        player_id: The player's empire ID.
        precomputed_signals: Optional SnapshotSignals dict from build_snapshot_signals().
            When provided, uses signals data for leaders, wars, diplomacy, technology,
            megastructures, crisis, fallen_empires, policies, edicts instead of parsing
            gamestate. This provides resolved names and better performance.

    Returns:
        History enrichment dict for storage with snapshot.
    """
    # Start with precomputed signals if available
    signals = precomputed_signals if isinstance(precomputed_signals, dict) else {}

    # If no gamestate and no signals, return empty
    if not gamestate and not signals:
        return {}

    # All history data now comes from precomputed signals
    # Signals are built in ingestion_worker with active Rust session for fast, resolved data
    # Legacy gamestate extraction functions have been removed (UHE-023)
    leaders = signals.get("leaders")
    wars = signals.get("wars")
    diplomacy = signals.get("diplomacy")
    techs = signals.get("technology")
    policies = signals.get("policies")
    edicts = signals.get("edicts")
    megastructures = signals.get("megastructures")
    crisis = signals.get("crisis")
    fallen_empires = signals.get("fallen_empires")

    # Ascension perks from signals (added in CHR-003)
    ascension_perks = signals.get("ascension_perks")

    # Galaxy settings from signals (added in UHE-020)
    galaxy = signals.get("galaxy_settings")

    # Systems count from signals (added in UHE-021)
    systems = signals.get("systems")

    # L-Gate status from signals (added in CHR-005)
    lgate = signals.get("lgate")

    # Menace/Become the Crisis status from signals (added in CHR-007)
    menace = signals.get("menace")

    # Great Khan / Marauder status from signals (added in CHR-012)
    great_khan = signals.get("great_khan")

    # Galactic Community status from signals (added in CHR-014)
    galactic_community = signals.get("galactic_community")

    # Traditions status from signals (added in CHR-016)
    traditions = signals.get("traditions")

    # Precursor discovery status from signals (added in CHR-018)
    precursors = signals.get("precursors")

    # Subject/vassal relationships from signals
    subjects = signals.get("subjects")

    # Strategic geography from signals
    geography = signals.get("geography")

    history: dict[str, Any] = {}
    if wars:
        history["wars"] = wars
    if leaders:
        history["leaders"] = leaders
    if diplomacy:
        history["diplomacy"] = diplomacy
    if galaxy:
        history["galaxy"] = galaxy
    if techs:
        history["technology"] = techs
    if policies:
        history["policies"] = policies
    if edicts:
        history["edicts"] = edicts
    if megastructures:
        history["megastructures"] = megastructures
    if crisis:
        history["crisis"] = crisis
    if systems:
        history["systems"] = systems
    if fallen_empires:
        history["fallen_empires"] = fallen_empires
    if ascension_perks:
        history["ascension_perks"] = ascension_perks
    if lgate:
        history["lgate"] = lgate
    if menace:
        history["menace"] = menace
    if great_khan:
        history["great_khan"] = great_khan
    if galactic_community:
        history["galactic_community"] = galactic_community
    if traditions:
        history["traditions"] = traditions
    if precursors:
        history["precursors"] = precursors
    if subjects:
        history["subjects"] = subjects
    if geography:
        history["geography"] = geography

    unread = signals.get("unread")
    if isinstance(unread, list) and unread:
        history["unread"] = sorted(
            "galaxy" if key == "galaxy_settings" else str(key) for key in unread
        )

    return history


def _record_events_in_savepoint(
    db: GameDatabase,
    *,
    session_id: str,
    snapshot_id: int,
    current_briefing: dict[str, Any],
) -> bool:
    """Record diff events inside a SAVEPOINT so event failures never lose the snapshot."""
    db.execute("SAVEPOINT record_events;")
    try:
        db.record_events_for_new_snapshot(
            session_id=session_id,
            snapshot_id=snapshot_id,
            current_briefing=current_briefing,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to record events for snapshot %s (preserving snapshot): %s",
            snapshot_id,
            exc,
        )
        db.execute("ROLLBACK TO SAVEPOINT record_events;")
        return False
    finally:
        db.execute("RELEASE SAVEPOINT record_events;")


MAX_EVENT_RETRY_ATTEMPTS = 5
MAX_PENDING_RETRIES_PER_INGEST = 8


def _retry_pending_events_for_save(
    db: GameDatabase,
    *,
    save_id: str,
    exclude_snapshot_id: int | None = None,
) -> set[str]:
    """Replay diff-event detection for pending snapshots across all sessions of a campaign.

    Returns the set of session IDs that still have an unresolved retryable predecessor,
    so callers defer recording events for newer snapshots in those sessions rather than
    diffing past an unrecovered snapshot (which could miss ``carry_unread_history`` state).
    """
    pending_rows = db.get_pending_event_snapshots_for_save(
        save_id=save_id, max_attempts=MAX_EVENT_RETRY_ATTEMPTS
    )
    if not pending_rows:
        return set()

    _, superseded = db.get_snapshot_timeline(save_id=save_id)
    blocked_sessions: set[str] = set()
    attempts_this_ingest = 0

    for row in pending_rows:
        pending_id = int(row["id"])
        pending_session_id = str(row["session_id"])
        if exclude_snapshot_id is not None and pending_id == int(exclude_snapshot_id):
            continue
        if pending_id in superseded:
            # Abandoned future branch after loading an older save: no longer needs events.
            db.set_snapshot_events_pending(snapshot_id=pending_id, pending=0)
            continue
        if pending_session_id in blocked_sessions:
            continue
        if attempts_this_ingest >= MAX_PENDING_RETRIES_PER_INGEST:
            blocked_sessions.add(pending_session_id)
            continue

        raw_state = row.get("event_state_json") or row.get("full_briefing_json")
        if not isinstance(raw_state, str) or not raw_state:
            logger.warning(
                "Clearing events_pending on snapshot %s: missing stored state JSON",
                pending_id,
            )
            db.set_snapshot_events_pending(snapshot_id=pending_id, pending=0)
            continue
        try:
            pending_briefing = json.loads(raw_state)
        except Exception as exc:
            logger.warning(
                "Clearing events_pending on snapshot %s: corrupt state JSON (%s)",
                pending_id,
                exc,
            )
            db.set_snapshot_events_pending(snapshot_id=pending_id, pending=0)
            continue
        if not isinstance(pending_briefing, dict):
            logger.warning(
                "Clearing events_pending on snapshot %s: stored state is not an object",
                pending_id,
            )
            db.set_snapshot_events_pending(snapshot_id=pending_id, pending=0)
            continue

        attempts_this_ingest += 1
        if _record_events_in_savepoint(
            db,
            session_id=pending_session_id,
            snapshot_id=pending_id,
            current_briefing=pending_briefing,
        ):
            db.set_snapshot_events_pending(snapshot_id=pending_id, pending=0)
        else:
            new_attempts = db.increment_snapshot_events_pending(snapshot_id=pending_id)
            if new_attempts < MAX_EVENT_RETRY_ATTEMPTS:
                blocked_sessions.add(pending_session_id)
            else:
                logger.warning(
                    "Snapshot %s exhausted %s event-recording attempts; giving up on retries",
                    pending_id,
                    MAX_EVENT_RETRY_ATTEMPTS,
                )

    return blocked_sessions


def record_snapshot_from_briefing(
    *,
    db: GameDatabase,
    save_path: Path | None,
    save_hash: str | None,
    briefing: dict[str, Any],
    briefing_json: str | None = None,
    is_superseded: Callable[[], bool] | None = None,
    commit_lock: Any | None = None,
) -> tuple[bool, int | None, str | None]:
    """Record a snapshot when you already have a full briefing dict.

    This avoids re-parsing gamestate in the main process (useful when ingestion happens
    in a separate worker process). If the briefing already contains a `history` key,
    it will be persisted as-is.
    """
    metrics = extract_snapshot_metrics(briefing)
    resolved_campaign_id = metrics.get("campaign_id")
    resolved_player_id = metrics.get("player_id")

    history = briefing.get("history") if isinstance(briefing.get("history"), dict) else None
    wars = history.get("wars") if isinstance(history, dict) else None

    from backend.core.story_continuity import register_campaign_source

    full_json = (
        briefing_json if isinstance(briefing_json, str) and briefing_json else json_dumps(briefing)
    )
    event_state_json = json_dumps(build_event_state_from_briefing(briefing))
    save_id = compute_save_id(
        campaign_id=resolved_campaign_id,
        player_id=resolved_player_id,
        empire_name=metrics.get("empire_name"),
        save_path=save_path,
    )

    if is_superseded is not None and is_superseded():
        return False, None, None

    def _before_commit() -> None:
        if is_superseded is not None and is_superseded():
            raise _SupersededCommit()

    tx_kwargs: dict[str, Any] = {"immediate": True}
    try:
        params = inspect.signature(db.transaction).parameters
    except (TypeError, ValueError):
        params = {}
    if commit_lock is not None and "commit_lock" in params:
        tx_kwargs["commit_lock"] = commit_lock
    if is_superseded is not None and "before_commit" in params:
        tx_kwargs["before_commit"] = _before_commit

    try:
        with db.transaction(**tx_kwargs):
            session_id = db.get_or_create_active_session(
                save_id=save_id,
                save_path=str(save_path) if save_path else None,
                empire_name=metrics.get("empire_name"),
                last_game_date=metrics.get("game_date"),
            )
            register_campaign_source(db, db.get_save_id_for_session(session_id), briefing)
            legacy_save_hash = compute_legacy_snapshot_fingerprint(briefing)
            wars_count_val = (
                safe_int(wars.get("count"))
                if isinstance(wars, dict) and wars.get("count") is not None
                else metrics.get("wars_count")
            )
            inserted, snapshot_id = db.insert_snapshot_if_new(
                session_id=session_id,
                game_date=metrics.get("game_date"),
                save_hash=save_hash,
                legacy_save_hash=legacy_save_hash,
                military_power=metrics.get("military_power"),
                colony_count=metrics.get("colony_count"),
                wars_count=wars_count_val,
                energy_net=metrics.get("energy_net"),
                alloys_net=metrics.get("alloys_net"),
                tech_power=metrics.get("tech_power"),
                economy_power=metrics.get("economy_power"),
                total_pops=metrics.get("total_pops"),
                research_total=metrics.get("research_total"),
                trade_net=metrics.get("trade_net"),
                # Full briefings are stored on the session row (latest) and only kept per-snapshot for the baseline.
                full_briefing_json=full_json,
                event_state_json=event_state_json,
            )
            # Reprocessing the same save can contain extractor fixes even when the
            # snapshot identity is unchanged. Keep the latest briefing fresh without
            # manufacturing another historical snapshot.
            db.update_session_latest_briefing(
                session_id=session_id,
                latest_briefing_json=full_json,
                last_game_date=metrics.get("game_date"),
            )
            canonical_save_id = db.get_save_id_for_session(session_id) or save_id
            blocked_sessions = _retry_pending_events_for_save(
                db,
                save_id=canonical_save_id,
                exclude_snapshot_id=snapshot_id if inserted else None,
            )
            if inserted and snapshot_id is not None:
                if session_id in blocked_sessions:
                    # Wait for the earlier pending snapshot in this session to recover first
                    # so unread-history carry-forward stays intact.
                    db.set_snapshot_events_pending(snapshot_id=snapshot_id, pending=1)
                elif not _record_events_in_savepoint(
                    db,
                    session_id=session_id,
                    snapshot_id=snapshot_id,
                    current_briefing=briefing,
                ):
                    db.set_snapshot_events_pending(snapshot_id=snapshot_id, pending=1)
            if is_superseded is not None and is_superseded():
                raise _SupersededCommit()
    except _SupersededCommit:
        return False, None, None

    if inserted and snapshot_id is not None:
        with contextlib.suppress(Exception):
            db.enforce_full_briefing_retention(session_id=session_id)
        with contextlib.suppress(Exception):
            db.maybe_checkpoint_wal()

    return inserted, snapshot_id, session_id


def record_snapshot_from_companion(
    *,
    db: GameDatabase,
    save_path: Path | None,
    save_hash: str | None,
    gamestate: str | None = None,
    player_id: int | None = None,
    campaign_id: str | None = None,
    briefing: dict[str, Any],
) -> tuple[bool, int | None, str]:
    """Record a snapshot and create/reuse an active session.

    Note: This is a legacy path. History extraction now requires signals
    built in ingestion_worker where Rust session is active. This function
    will use any history already present in the briefing, but won't extract
    new history data. For full history support, use ingestion_worker +
    record_snapshot_from_briefing.

    Returns:
        (inserted, snapshot_id, session_id)
    """
    metrics = extract_snapshot_metrics(briefing)
    resolved_campaign_id = (
        campaign_id
        or metrics.get("campaign_id")
        or (extract_campaign_id_from_gamestate(gamestate) if gamestate else None)
    )
    resolved_player_id = player_id if player_id is not None else metrics.get("player_id")

    # Use history from briefing if already present (from ingestion_worker)
    # Legacy gamestate extraction has been removed (UHE-023)
    briefing_for_storage = dict(briefing)
    history = briefing.get("history") if isinstance(briefing.get("history"), dict) else {}
    wars = history.get("wars") if isinstance(history, dict) else None

    from backend.core.story_continuity import register_campaign_source

    full_json = json_dumps(briefing_for_storage)
    event_state_json = json_dumps(build_event_state_from_briefing(briefing_for_storage))
    save_id = compute_save_id(
        campaign_id=resolved_campaign_id,
        player_id=resolved_player_id,
        empire_name=metrics.get("empire_name"),
        save_path=save_path,
    )

    with db.transaction(immediate=True):
        session_id = db.get_or_create_active_session(
            save_id=save_id,
            save_path=str(save_path) if save_path else None,
            empire_name=metrics.get("empire_name"),
            last_game_date=metrics.get("game_date"),
        )
        register_campaign_source(db, db.get_save_id_for_session(session_id), briefing_for_storage)
        legacy_save_hash = compute_legacy_snapshot_fingerprint(briefing_for_storage)
        wars_count_val = (
            safe_int(wars.get("count"))
            if isinstance(wars, dict) and wars.get("count") is not None
            else metrics.get("wars_count")
        )
        inserted, snapshot_id = db.insert_snapshot_if_new(
            session_id=session_id,
            game_date=metrics.get("game_date"),
            save_hash=save_hash,
            legacy_save_hash=legacy_save_hash,
            military_power=metrics.get("military_power"),
            colony_count=metrics.get("colony_count"),
            wars_count=wars_count_val,
            energy_net=metrics.get("energy_net"),
            alloys_net=metrics.get("alloys_net"),
            tech_power=metrics.get("tech_power"),
            economy_power=metrics.get("economy_power"),
            total_pops=metrics.get("total_pops"),
            research_total=metrics.get("research_total"),
            trade_net=metrics.get("trade_net"),
            full_briefing_json=full_json,
            event_state_json=event_state_json,
        )
        db.update_session_latest_briefing(
            session_id=session_id,
            latest_briefing_json=full_json,
            last_game_date=metrics.get("game_date"),
        )
        canonical_save_id = db.get_save_id_for_session(session_id) or save_id
        blocked_sessions = _retry_pending_events_for_save(
            db,
            save_id=canonical_save_id,
            exclude_snapshot_id=snapshot_id if inserted else None,
        )
        if inserted and snapshot_id is not None:
            if session_id in blocked_sessions or not _record_events_in_savepoint(
                db,
                session_id=session_id,
                snapshot_id=snapshot_id,
                current_briefing=briefing_for_storage,
            ):
                db.set_snapshot_events_pending(snapshot_id=snapshot_id, pending=1)

    if inserted and snapshot_id is not None:
        with contextlib.suppress(Exception):
            db.enforce_full_briefing_retention(session_id=session_id)
        with contextlib.suppress(Exception):
            db.maybe_checkpoint_wal()

    return inserted, snapshot_id, session_id
