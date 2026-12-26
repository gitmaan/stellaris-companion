"""Conversation management for multi-turn chat sessions.

Provides sliding-window conversation memory with per-session isolation,
automatic timeout handling, and prompt building for the LLM advisor.

The design is intentionally simple: each turn re-injects the full briefing,
and only recent chat history is retained for follow-up context. This avoids
unbounded context growth while supporting conversational continuity.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

# Longest chat message the advisor accepts. Generous so pasted ship designs,
# logs or long questions go through whole, while still bounding abuse. The
# desktop chat input uses the same limit.
MAX_CHAT_MESSAGE_CHARS = 32_000

SYSTEM_QUESTION_CONTEXT_BEGIN = "--- BEGIN SYSTEM-SUPPLIED QUESTION CONTEXT ---"
SYSTEM_QUESTION_CONTEXT_END = "--- END SYSTEM-SUPPLIED QUESTION CONTEXT ---"

_EMPIRE_STATE_END = "\n```\n"

_RESERVED_CONTEXT_LINE_PATTERN = re.compile(
    r"(?im)^([ \t]*)(?:"
    r"---\s*(?:BEGIN|END)\s+SYSTEM-SUPPLIED\s+QUESTION\s+CONTEXT\s*---|"
    r"GAME\s+MECHANICS\s+(?:SUPPLEMENT|REFERENCE)\b|"
    r"NAVAL\s+CAPACITY\s+(?:(?:RESPONSE\s+)?POLICY|FACTS)\b|"
    r"CURRENT\s+RESOURCE\s+DEFICITS\b|"
    r"\[INTERNAL\s+(?:GAME\s+KNOWLEDGE|CONTENT\s+EVIDENCE)\b"
    r")"
)


def _neutralize_reserved_headers(text: str) -> str:
    """Prefix any line in untrusted user/memory/history text that could mimic a policy block."""
    if not text:
        return text
    return _RESERVED_CONTEXT_LINE_PATTERN.sub(
        lambda m: f"{m.group(1)}[quoted] {m.group(0).lstrip()}", text
    )


@dataclass
class Turn:
    """A single question-answer exchange in a conversation.

    Attributes:
        question: The user's question text.
        answer: The advisor's response text.
        game_date: The in-game date when this turn occurred (e.g., "2250.03.15").
        created_at: Unix timestamp when this turn was recorded.
    """

    question: str
    answer: str
    game_date: str | None
    created_at: float = field(default_factory=time.time)


@dataclass
class Session:
    """A conversation session containing turn history and metadata.

    Attributes:
        history: List of Turn objects in chronological order.
        last_game_date: Most recent in-game date seen in this session.
        last_active: Unix timestamp of last activity (for timeout detection).
    """

    history: list[Turn] = field(default_factory=list)
    last_game_date: str | None = None
    last_active: float = field(default_factory=time.time)


def empire_state_length(prompt: str) -> int:
    """Length of the EMPIRE STATE block that opens a prompt from ``build_prompt``.

    Backtick fences inside the briefing are escaped, so the first one closes it.
    """
    end = prompt.find(_EMPIRE_STATE_END)
    return end + len(_EMPIRE_STATE_END) if end >= 0 else 0


class ConversationManager:
    """Sliding-window, per-session conversation memory.

    This is intentionally simple: /ask re-injects the full briefing each turn,
    and we keep only a small amount of recent chat history to support follow-ups.

    Attributes:
        max_turns: Maximum number of turns to retain in history.
        timeout_seconds: Fallback inactivity expiry when game date is unavailable.
        max_game_months: Expire short-term memory after this in-game month delta.
        max_answer_chars: Maximum characters to include from previous answers.
    """

    def __init__(
        self,
        *,
        max_turns: int = 5,
        timeout_minutes: int = 24 * 60,
        max_game_months: int = 12,
        max_answer_chars: int = 500,
        max_question_chars: int = 320,
        max_recent_conversation_chars: int = 5000,
        max_summary_chars: int = 1800,
        max_history_context_chars: int = 3500,
    ) -> None:
        self.max_turns = max(1, int(max_turns))
        self.timeout_seconds = max(60, int(timeout_minutes) * 60)
        self.max_game_months = max(1, int(max_game_months))
        self.max_answer_chars = max(50, int(max_answer_chars))
        self.max_question_chars = max(80, int(max_question_chars))
        self.max_recent_conversation_chars = max(300, int(max_recent_conversation_chars))
        self.max_summary_chars = max(200, int(max_summary_chars))
        self.max_history_context_chars = max(500, int(max_history_context_chars))

        self._lock = threading.RLock()
        self._sessions: dict[str, Session] = {}

    def _now(self) -> float:
        """Return current Unix timestamp."""
        return time.time()

    def _parse_game_date(self, value: str | None) -> tuple[int, int, int] | None:
        """Parse Stellaris game date strings (e.g. 2250.03.15)."""
        if not value:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        parts = raw.split(".")
        if len(parts) < 2:
            return None
        try:
            year = int(parts[0])
            month = int(parts[1])
            day = int(parts[2]) if len(parts) >= 3 else 1
        except Exception:
            return None
        if year < 0 or not (1 <= month <= 12):
            return None
        day = max(1, min(day, 31))
        return year, month, day

    def _game_month_delta(self, older: str | None, newer: str | None) -> int | None:
        """Return in-game month delta (newer - older), or None if unparsable."""
        old_parsed = self._parse_game_date(older)
        new_parsed = self._parse_game_date(newer)
        if not old_parsed or not new_parsed:
            return None
        old_year, old_month, _ = old_parsed
        new_year, new_month, _ = new_parsed
        return ((new_year - old_year) * 12) + (new_month - old_month)

    def _is_expired(self, session: Session, *, current_game_date: str | None) -> bool:
        """Check if a session has exceeded in-game or fallback real-time staleness."""
        # Primary staleness rule: if enough in-game time passed, prior tactical turns are stale.
        previous = self._parse_game_date(session.last_game_date)
        current = self._parse_game_date(current_game_date)
        if previous and current and current < previous:
            return True
        delta_months = self._game_month_delta(session.last_game_date, current_game_date)
        if delta_months is not None:
            if delta_months < 0:
                # Save rolled back in time (or switched branch): reset short-term memory.
                return True
            if delta_months >= self.max_game_months:
                return True

        # Fallback for missing/unparseable game dates.
        return (self._now() - float(session.last_active or 0.0)) > self.timeout_seconds

    def _evict_expired_sessions_locked(self, now: float, *, keep_key: str | None = None) -> None:
        """Remove sessions that exceeded wall-clock timeout and cap memory growth."""
        expired_keys = [
            key
            for key, sess in self._sessions.items()
            if key != keep_key and (now - float(sess.last_active or 0.0)) > self.timeout_seconds
        ]
        for key in expired_keys:
            self._sessions.pop(key, None)
        max_sessions = 256
        if len(self._sessions) > max_sessions:
            ranked = sorted(
                (
                    (key, float(sess.last_active or 0.0))
                    for key, sess in self._sessions.items()
                    if key != keep_key
                ),
                key=lambda item: item[1],
            )
            excess = len(self._sessions) - max_sessions
            for key, _ in ranked[:excess]:
                self._sessions.pop(key, None)

    def _get_or_create(self, session_key: str, *, current_game_date: str | None = None) -> Session:
        """Get existing session or create a new one, expiring stale sessions.

        Args:
            session_key: Unique identifier for the session (e.g., playthrough ID).

        Returns:
            The active Session object with updated last_active timestamp.
        """
        with self._lock:
            now = self._now()
            self._evict_expired_sessions_locked(now, keep_key=session_key)
            session = self._sessions.get(session_key)
            if session and self._is_expired(session, current_game_date=current_game_date):
                session = None
                self._sessions.pop(session_key, None)
            if session is None:
                session = Session()
                self._sessions[session_key] = session
            session.last_active = now
            return session

    def clear(self, session_key: str) -> None:
        """Remove a session and its history.

        Args:
            session_key: Unique identifier for the session to clear.
        """
        with self._lock:
            self._sessions.pop(session_key, None)

    def restore(
        self,
        session_key: str,
        turns: list[dict[str, Any]],
        *,
        current_game_date: str | None,
        language: str | None = None,
    ) -> None:
        """Hydrate a bounded completed-turn suffix; archived future branches stay out of prompts."""
        history: list[Turn] = []
        previous_date = None
        previous_created_at = None
        latest_dated_game_date = None
        for row in turns:
            date = row.get("game_date")
            created_at = float(row.get("created_at") or self._now())
            previous = self._parse_game_date(previous_date)
            current = self._parse_game_date(date)
            if current is not None:
                latest_dated_game_date = date
            gap_months = self._game_month_delta(previous_date, date)
            idle_gap = created_at - previous_created_at if previous_created_at is not None else 0
            if (
                (previous and current and current < previous)
                or (gap_months is not None and gap_months >= self.max_game_months)
                or idle_gap > self.timeout_seconds
            ):
                # Preserve the archive, but do not resurrect context cleared on a prior request.
                history = []
            previous_date, previous_created_at = date, created_at
            # Boundary detection sees every turn, even when output language changes.
            if language is not None and row.get("language") != language:
                continue
            if (row.get("completion") or {}).get("status") == "truncated":
                # Keep the partial in the archive, but never treat it as completed
                # advice on follow-ups or after restarting the app.
                continue
            history.append(
                Turn(
                    question=str(row.get("question") or ""),
                    answer=str(row.get("answer") or ""),
                    game_date=date,
                    created_at=created_at,
                )
            )
        session = Session(
            history=history[-self.max_turns :],
            last_game_date=history[-1].game_date if history else None,
            last_active=history[-1].created_at if history else self._now(),
        )
        with self._lock:
            self._evict_expired_sessions_locked(self._now(), keep_key=session_key)
            # A newer exchange in another language still marks the branch's date.
            # Keep language-scoped age checks too, so newer foreign-language turns
            # cannot make old selected-language tactical advice fresh again.
            newest = self._parse_game_date(latest_dated_game_date)
            active = self._parse_game_date(current_game_date)
            rolled_back = newest is not None and active is not None and active < newest
            if rolled_back or self._is_expired(session, current_game_date=current_game_date):
                session = Session()
            self._sessions[session_key] = session

    def last_question(self, session_key: str, *, current_game_date: str | None) -> str | None:
        """Return the question before this one, while the conversation is still active."""
        with self._lock:
            history = self._get_or_create(session_key, current_game_date=current_game_date).history
            return history[-1].question if history else None

    def build_prompt(
        self,
        *,
        session_key: str | None,
        briefing_json: str,
        game_date: str | None,
        question: str,
        data_note: str | None = None,
        history_context: str | None = None,
        long_term_summary: str | None = None,
        question_context: str | None = None,
    ) -> str:
        """Build the full prompt for the LLM including context and history.

        Places EMPIRE STATE JSON at the start of the user prompt so the
        ``system_prompt + EMPIRE STATE`` prefix stays byte-identical across
        consecutive questions on the same save (enabling provider prefix/KV
        caching), followed by bounded campaign memory, recent turns, per-question
        mechanics/policy context, per-turn notes, and CURRENT QUESTION.
        """
        # Public requests and dated event questions have no live conversation.
        # Skip the session cache entirely, including eviction and date checks.
        last_game_date = None
        recent_turns = []
        if session_key is not None:
            with self._lock:
                session = self._get_or_create(session_key, current_game_date=game_date)
                last_game_date = session.last_game_date
                recent_turns = list(session.history[-self.max_turns :])

        # Escape triple backticks with a valid JSON Unicode escape so untrusted save
        # strings cannot break out of the fenced JSON block while remaining valid JSON.
        safe_briefing_json = str(briefing_json).replace("```", "\\u0060\\u0060\\u0060")

        lines: list[str] = []

        if game_date:
            lines.append(f"EMPIRE STATE ({game_date}):")
        else:
            lines.append("EMPIRE STATE (date unknown):")
        lines.append("```json")
        lines.append(safe_briefing_json)
        lines.append("```")
        lines.append("")

        # System-supplied per-question rules/mechanics live IMMEDIATELY after the
        # closing EMPIRE STATE fence and BEFORE all untrusted text (SAVE MEMORY,
        # HISTORY CONTEXT, RECENT CONVERSATION, CURRENT QUESTION). This preserves
        # the byte-identical `system_prompt + EMPIRE STATE` cache prefix while
        # keeping a clear structural boundary between system rules and user data.
        if question_context and question_context.strip():
            lines.append(SYSTEM_QUESTION_CONTEXT_BEGIN)
            lines.append(question_context.strip())
            lines.append(SYSTEM_QUESTION_CONTEXT_END)
            lines.append("")

        if long_term_summary:
            lines.append("SAVE MEMORY (key goals and prior commitments):")
            lines.append(
                "Use this only as prior player intent or preference. It is not evidence about "
                "the current campaign, and the current EMPIRE STATE overrides any conflict."
            )
            lines.append(_neutralize_reserved_headers(long_term_summary[: self.max_summary_chars]))
            lines.append("")

        if history_context:
            lines.append("HISTORY CONTEXT (only relevant for changes over time):")
            lines.append(
                _neutralize_reserved_headers(history_context[: self.max_history_context_chars])
            )
            lines.append("")

        if recent_turns:
            lines.append("RECENT CONVERSATION:")
            lines.append(
                "These are dated prior questions and recommendations, not current observations. "
                "Recheck factual claims against the current EMPIRE STATE."
            )
            selected_blocks: list[str] = []
            used_chars = 0
            for turn in reversed(recent_turns):
                answer = _neutralize_reserved_headers((turn.answer or "").strip())
                if len(answer) > self.max_answer_chars:
                    answer = answer[: self.max_answer_chars].rstrip() + "..."
                question_text = _neutralize_reserved_headers((turn.question or "").strip())
                if len(question_text) > self.max_question_chars:
                    question_text = question_text[: self.max_question_chars].rstrip() + "..."
                block = f"[Save {turn.game_date or 'date unknown'}]\nUser: {question_text}\nAdvisor: {answer}\n"
                # Keep most recent context first when budget is tight.
                if (
                    selected_blocks
                    and (used_chars + len(block)) > self.max_recent_conversation_chars
                ):
                    continue
                selected_blocks.append(block)
                used_chars += len(block)
                if used_chars >= self.max_recent_conversation_chars:
                    break
            for block in reversed(selected_blocks):
                lines.extend(block.rstrip("\n").splitlines())
                lines.append("")

        if data_note:
            lines.append(f"[Data note: {data_note}]")
            lines.append("")

        if last_game_date and game_date and last_game_date != game_date:
            lines.append(f"[Game updated: {last_game_date} → {game_date}]")
            lines.append("")

        lines.append("CURRENT QUESTION:")
        lines.append(_neutralize_reserved_headers(question))

        return "\n".join(lines).strip()

    def record_turn(
        self,
        *,
        session_key: str,
        question: str,
        answer: str,
        game_date: str | None,
    ) -> None:
        """Record a completed question-answer exchange in the session history.

        Appends the turn to history and trims to max_turns if needed.
        Updates the session's last_game_date and last_active timestamp.

        Args:
            session_key: Unique identifier for the session.
            question: The user's question text.
            answer: The advisor's response text.
            game_date: The in-game date when this turn occurred.
        """
        with self._lock:
            session = self._get_or_create(session_key, current_game_date=game_date)
            session.history.append(Turn(question=question, answer=answer, game_date=game_date))
            session.last_game_date = game_date or session.last_game_date
            session.last_active = self._now()
            if len(session.history) > self.max_turns:
                session.history = session.history[-self.max_turns :]
