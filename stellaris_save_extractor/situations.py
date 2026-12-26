"""The entries of the player's Situation Log, such as a shortage or a planet's revolt.

Every situation in the galaxy is in ``situations.situations.<id>`` with the ``country``
that has it. The game also uses them for its own bookkeeping, always on another country
(a mercenary enclave's payouts, a Fallen Empire's behaviour), and the player's log shows
only the player's own. So only those are read.

``stage`` counts from 0 and ``stage_durations`` holds where each stage starts and ends.
Saves from 3.10 have neither. ``last_month_progress`` is the change of the last month.
"""

from __future__ import annotations

import math
import re
from typing import Any

from stellaris_companion.rust_bridge import ParserError, _get_active_session
from stellaris_save_extractor.nomads import NOMAD_ECONOMY_SITUATION
from stellaris_save_extractor.save_values import block, repeated, text

# The empire defaults when a shortage is full, and the shortage is over at 0
# (``on_progress_complete`` and ``on_fail`` in 02_deficit_situations.txt).
_SHORTAGE = re.compile(r"^situation_(\w+)_deficit$")


def _number(value: Any) -> int | float | None:
    try:
        number = round(float(text(value)), 2)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number == int(number) else number


class SituationsMixin:
    """Extract the situations the player's empire is in."""

    def get_active_situations(self) -> list[dict[str, Any]]:
        """Return the player's situations; the Nomad reserves are in get_nomad_economy()."""
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for get_active_situations")
        player_id = str(self.get_player_empire_id())
        data = block(session.extract_sections(["situations"]).get("situations"))
        found = []
        for entry in block(data.get("situations")).values():
            entry = block(entry)
            kind = text(entry.get("type"))
            if kind and kind != NOMAD_ECONOMY_SITUATION and text(entry.get("country")) == player_id:
                found.append(self._active_situation(kind, entry))
        return found

    def _active_situation(self, kind: str, entry: dict) -> dict[str, Any]:
        progress = _number(entry.get("progress"))
        change = _number(entry.get("last_month_progress"))
        stages = [block(stage) for stage in repeated(entry.get("stage_durations"))]
        full = _number(stages[-1].get("end")) if stages else None
        stage = _number(entry.get("stage"))
        result = {
            "type": kind,
            "target": self._situation_target(block(entry.get("target"))),
            "progress": progress,
            "progress_when_full": full,
            "change_last_month": change,
            "stage": stage + 1 if isinstance(stage, int) and 0 <= stage < len(stages) else None,
            "stage_count": len(stages) or None,
            "approach": text(entry.get("approach")) or None,
        }
        shortage = _SHORTAGE.match(kind)
        if shortage:
            result["shortage_of"] = shortage[1]
            if change and change > 0 and None not in (progress, full):
                result["months_until_default"] = max(0, math.ceil((full - progress) / change))
        return {key: value for key, value in result.items() if value is not None}

    def _situation_target(self, target: dict) -> str | None:
        """The name of the player's colony a situation is about.

        4.4 and later point at the colony, earlier saves at its planet. Any other
        target is left out: it can be something the player has not met.
        """
        kind, target_id = text(target.get("type")), text(target.get("id"))
        if kind not in ("colony", "planet"):
            return None
        for ref in self._get_player_colony_resolution().refs:
            if kind == "planet" and ref.carrier_type == "ship":
                continue  # An Arkship's ID can equal the ID of an unrelated planet.
            if target_id == (ref.colony_id if kind == "colony" else ref.carrier_id):
                name = ref.carrier.get("name") or ref.colony.get("name")
                return self.resolve_name(name, default="", context="planet").display or None
        return None
