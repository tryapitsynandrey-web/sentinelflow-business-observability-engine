from datetime import datetime, timezone
from typing import Dict

from src.models.entities import AlertEvent


class AlertPolicy:
    """
    Suppresses repeats of the same alert (metric, evaluator, severity) inside a
    dedupe window. The first alert after the window says how many were held back.
    """

    def __init__(self) -> None:
        self._last_seen: Dict[str, datetime] = {}
        self._last_dispatched: Dict[str, datetime] = {}
        self._suppressed_counts: Dict[str, int] = {}

    @staticmethod
    def _fingerprint(event: AlertEvent) -> str:
        return f"{event.metric_id}:{event.evaluator_type}:{event.severity}"

    def admit(self, event: AlertEvent, dedupe_window_seconds: int) -> AlertEvent | None:
        """Return the event to dispatch, or None if it is a duplicate."""
        now = datetime.now(timezone.utc)
        fingerprint = self._fingerprint(event)
        self._last_seen[fingerprint] = now

        last_dispatched = self._last_dispatched.get(fingerprint)
        if last_dispatched is not None and (now - last_dispatched).total_seconds() < dedupe_window_seconds:
            self._suppressed_counts[fingerprint] = self._suppressed_counts.get(fingerprint, 0) + 1
            return None

        self._last_dispatched[fingerprint] = now
        suppressed = self._suppressed_counts.pop(fingerprint, 0)
        if suppressed:
            # AlertEvent is frozen: send a copy instead of editing the caller's event.
            return event.model_copy(
                update={"message": f"{event.message} (suppressed {suppressed} times since last alert)"}
            )
        return event

    def purge_old_state(self, max_age_seconds: int = 86400) -> None:
        now = datetime.now(timezone.utc)
        for fingerprint, seen in list(self._last_seen.items()):
            if (now - seen).total_seconds() > max_age_seconds:
                del self._last_seen[fingerprint]
                self._last_dispatched.pop(fingerprint, None)
                self._suppressed_counts.pop(fingerprint, None)
