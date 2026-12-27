"""Shared Chronicle revision, source metadata, and read-only presentation helpers."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Any

# Matches stellaris_save_extractor.geography.UNKNOWN_EMPIRE_NAME and
# backend.core.model_briefing.UNCONTACTED_EMPIRE_NAME.
UNKNOWN_EMPIRE_NAME = "Unknown Empire"


class ChronicleConflict(ValueError):
    """A source archive changed or disappeared while work was being prepared."""


def game_date_key(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    try:
        parts = tuple(int(part) for part in value.strip().split("."))
    except ValueError:
        return None
    if len(parts) != 3 or parts[0] < 0 or not 1 <= parts[1] <= 12 or not 1 <= parts[2] <= 31:
        return None
    return parts


def events_between_dates(
    events: list[dict[str, Any]], start: Any, end: Any
) -> list[dict[str, Any]]:
    lower, upper = game_date_key(start), game_date_key(end)
    if upper is None:
        return []
    return [
        event
        for event in events
        if (date := game_date_key(event.get("game_date"))) is not None
        and (lower is None or date >= lower)
        and date <= upper
    ]


def load_chapters_data(cached: dict[str, Any] | None) -> dict[str, Any]:
    raw = (cached or {}).get("chapters_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError as exc:
        raise ValueError(
            "This Chronicle's stored chapters are damaged. Reset the Chronicle to write a new one."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError("Stored Chronicle chapter data is not an object")
    data = deepcopy(data)
    data.setdefault("format_version", 1)
    data.setdefault("chapters", [])
    if not isinstance(data["chapters"], list):
        raise ValueError("Stored Chronicle chapters are not a list")
    data.setdefault("current_era_start_date", None)
    data.setdefault("current_era_start_snapshot_id", None)
    for chapter in data["chapters"]:
        if isinstance(chapter, dict):
            chapter.setdefault("id", chapter_identity(chapter))
    return data


def load_chapters_data_or_empty(cached: dict[str, Any] | None) -> dict[str, Any]:
    """Read a damaged archive as an empty one, so that it can still be reset or replaced."""
    try:
        return load_chapters_data(cached)
    except ValueError:
        return load_chapters_data(None)


def compact_chronicle_context(briefing: dict[str, Any]) -> dict[str, Any]:
    """Retain only bounded, dated facts used by the Chronicle's context formatter.

    This lives with the lightweight snapshot state rather than retaining every
    full briefing. Unknown historical facts remain absent.
    """

    def fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        result = {}
        for name in names:
            item = value.get(name)
            if isinstance(item, (str, int, float, bool)):
                result[name] = item[:400] if isinstance(item, str) else item
            elif isinstance(item, list):
                result[name] = [v[:400] for v in item[:8] if isinstance(v, str)]
        return result

    identity = fields(
        briefing.get("identity"),
        ("empire_name", "ethics", "authority", "civics", "origin", "is_machine", "is_hive_mind"),
    )
    raw_identity = briefing.get("identity")
    if isinstance(raw_identity, dict):
        for key in ("ethics", "civics"):
            if isinstance(raw_identity.get(key), list):
                identity[key] = deepcopy(raw_identity[key])
    meta = fields(briefing.get("meta"), ("date", "version", "empire_name", "required_dlcs_status"))
    raw_meta = briefing.get("meta")
    # A truncated list would change the evidence. Preserve the reported fields
    # verbatim, including invalid/legacy values for the read-time resolver.
    for name in ("required_dlcs", "mods"):
        if isinstance(raw_meta, dict) and name in raw_meta:
            meta[name] = deepcopy(raw_meta[name])
    if not identity.get("empire_name") and meta.get("empire_name"):
        identity["empire_name"] = meta["empire_name"]
    diplomacy = briefing.get("diplomacy") or {}
    geography = briefing.get("strategic_geography") or {}
    relation_fields = (
        "empire_name",
        "country_type",
        "ethics",
        "authority",
        "opinion",
        "opinion_of_player",
        "rivals_player",
        "closed_borders_to_player",
        "has_contact",
        "alliance",
        "rival",
        "defensive_pact",
        "non_aggression_pact",
        "commercial_pact",
        "research_agreement",
        "migration_treaty",
        "embassy",
        "closed_borders",
        "has_truce",
    )

    raw_relations = [v for v in (diplomacy.get("relations") or []) if isinstance(v, dict)]
    enforce_positive_contact = any(
        "has_contact" in r or "communications" in r or "country_id" in r for r in raw_relations
    )
    active_tie_keys = (
        "alliance",
        "rival",
        "defensive_pact",
        "non_aggression_pact",
        "commercial_pact",
        "research_agreement",
        "migration_treaty",
        "embassy",
        "has_truce",
    )

    def _relation_visible(rel: dict[str, Any]) -> bool:
        if rel.get("has_contact") is False:
            return False
        comms = rel.get("communications")
        if isinstance(comms, str) and comms.strip().lower() == "no":
            return False
        if enforce_positive_contact:
            if rel.get("has_contact") is True:
                return True
            if isinstance(comms, str) and comms.strip().lower() == "yes":
                return True
            return any(bool(rel.get(k)) for k in active_tie_keys)
        return True

    visible_relations = [r for r in raw_relations if _relation_visible(r)]
    filtered_any_uncontacted = len(visible_relations) < len(raw_relations)
    visible_country_ids = {
        str(r["country_id"]) for r in visible_relations if r.get("country_id") is not None
    }

    # Border empires are shown even before contact, as the Advisor's briefing
    # does: the player sees their borders on the map. The extractor already
    # names an uncontacted one with a placeholder (has_contact False). A
    # briefing stored before 1.2.0 carries the real name and no flag, so an
    # uncontacted neighbour there gets the placeholder here.
    raw_borders = [v for v in (geography.get("border_neighbors") or []) if isinstance(v, dict)]
    visible_borders = []
    for border in raw_borders:
        if (
            border.get("has_contact") is None
            and filtered_any_uncontacted
            and border.get("empire_id") is not None
            and str(border["empire_id"]) not in visible_country_ids
        ):
            border = {**border, "empire_name": UNKNOWN_EMPIRE_NAME, "has_contact": False}
        visible_borders.append(border)

    fed_details = fields(
        briefing.get("federation_details"),
        ("federation_id", "name", "type", "level"),
    )
    dip_fed = diplomacy.get("federation")
    dip_fed_dict = fields(dip_fed, ("name",)) if isinstance(dip_fed, dict) else {}
    if not fed_details.get("name") and dip_fed_dict.get("name"):
        fed_details["name"] = dip_fed_dict["name"]
    if not dip_fed_dict.get("name") and fed_details.get("name"):
        dip_fed_dict["name"] = fed_details["name"]

    compact: dict[str, Any] = {
        "meta": meta,
        "identity": identity,
        "diplomacy": {
            "relations": [fields(v, relation_fields) for v in visible_relations[:40]],
            "federation": dip_fed_dict,
        },
        "strategic_geography": {
            "border_neighbors": [
                fields(v, ("empire_name", "direction")) for v in visible_borders[:5]
            ],
            "chokepoints": [
                fields(
                    v, ("system_name", "enemy_neighbors", "neutral_neighbors", "neighbor_empires")
                )
                for v in (geography.get("chokepoints") or [])[:3]
            ],
        },
    }
    if fed_details:
        compact["federation_details"] = fed_details
    return compact


def source_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep precisely the bounded facts formatted into the provider prompt."""
    return [
        {
            "id": event.get("id"),
            "game_date": event.get("game_date"),
            "event_type": event.get("event_type"),
            "summary": str(event.get("summary") or event.get("event_type") or "Unknown event")[
                :1000
            ],
        }
        for event in events
    ]


def chapter_identity(chapter: dict[str, Any]) -> str:
    """Legacy chapters retain their anchor when their title/prose is rewritten."""
    source = [
        chapter.get(k)
        for k in ("number", "start_snapshot_id", "end_snapshot_id", "start_date", "end_date")
    ]
    return "chapter_" + hashlib.sha256(json.dumps(source).encode()).hexdigest()[:24]


def chronicle_revision(data: dict[str, Any]) -> str:
    visible = deepcopy(data)
    for key in (
        "external_edit_history",
        "external_edit_last_updated_at",
        "chapter_undo",
        "auto_chapter_sync",
    ):
        visible.pop(key, None)
    encoded = json.dumps(
        visible, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return "chronicle_" + hashlib.sha256(encoded).hexdigest()[:24]


def assemble_chronicle(data: dict[str, Any]) -> str:
    parts = []
    for chapter in data.get("chapters", []):
        parts.extend(
            [
                f"## Chapter {chapter.get('number')}: {chapter.get('title', '')}",
                f"**{chapter.get('start_date', '?')} – {chapter.get('end_date', '?')}**",
                str(chapter.get("narrative") or ""),
            ]
        )
    era = (data.get("current_era_cache") or {}).get("current_era")
    if isinstance(era, dict):
        parts.extend(["## Current Era", str(era.get("narrative") or "")])
    return "\n\n".join(parts).strip()


def cached_chronicle_response(cached: dict[str, Any] | None) -> dict[str, Any]:
    """Read existing prose without advancing its writing time or source coverage."""
    warning = None
    try:
        data = load_chapters_data(cached)
    except (ValueError, TypeError):
        data = load_chapters_data(None)
        warning = "Stored chapter data could not be parsed; legacy prose was preserved."
    undo = data.get("chapter_undo") or {}
    chapters = []
    for index, raw in enumerate(data.get("chapters", []), start=1):
        if not isinstance(raw, dict):
            continue
        # Source bundles and revision backups stay local, outside the renderer payload.
        chapter = {k: deepcopy(v) for k, v in raw.items() if k != "source_bundle"}
        chapter.setdefault("number", index)
        chapter.setdefault("title", f"Chapter {index}")
        chapter.setdefault("narrative", "")
        chapter.setdefault("start_date", "")
        chapter.setdefault("end_date", "")
        chapter.setdefault("summary", "")
        chapter.setdefault("is_finalized", True)
        chapter.setdefault("context_stale", False)
        chapter["can_regenerate"] = bool(chapter["is_finalized"])
        chapter["can_undo"] = bool(undo.get(str(chapter.get("id"))))
        chapter["manual_edit_locked"] = bool(chapter.get("manual_edit_locked"))
        chapter.setdefault("coverage_date", None)
        chapters.append(chapter)
    era_cache = data.get("current_era_cache") or {}
    era = deepcopy(era_cache.get("current_era")) if isinstance(era_cache, dict) else None
    if isinstance(era, dict):
        era.pop("source_bundle", None)
        era.setdefault("coverage_date", era_cache.get("coverage_date"))
        era.setdefault("generated_at", era_cache.get("generated_at"))
    response = {
        "chapters": chapters,
        "current_era": era,
        "pending_chapters": 0,
        "message": None,
        "chronicle": (cached or {}).get("chronicle_text") or "",
        "cached": bool(cached),
        "event_count": int((cached or {}).get("event_count") or 0),
        "generated_at": ""
        if data.get("reset_tombstone")
        else (data.get("content_generated_at") or (cached or {}).get("generated_at") or ""),
        "coverage_date": data.get("coverage_date"),
        "model_routing": None,
        "language": (cached or {}).get("language") or data.get("language") or "en",
        "chronicle_revision": chronicle_revision(data),
    }
    if warning:
        response["cache_warning"] = warning
    return response
