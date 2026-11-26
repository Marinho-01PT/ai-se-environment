"""Exception records for single occurrences of weekly recurring events (REQ-012).

An :class:`EventException` ties one original occurrence date of a recurring
series to either a cancellation flag or a set of overridden field values.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any


class EventException:
    """Record that overrides or cancels one occurrence of a weekly series (REQ-012).

    Attributes:
        id: Database identifier, ``None`` for a not-yet-persisted record.
        event_id: Identifier of the recurring series event.
        occurrence_date: Original date of the occurrence in the series.
        cancelled: ``True`` when the occurrence is deleted.
        override_data: Field values overriding the series for this occurrence.
    """

    id: int | None
    event_id: int | None
    occurrence_date: date | None
    cancelled: bool
    override_data: dict[str, Any]

    def __init__(
        self,
        id: int | None = None,
        event_id: int | date | None = None,
        occurrence_date: date | bool | dict[str, Any] | None = None,
        cancelled: bool | dict[str, Any] = False,
        override_data: dict[str, Any] | None = None,
    ) -> None:
        """Create an exception record (REQ-012).

        The preferred form is keyword based::

            EventException(
                event_id=1,
                occurrence_date=date(2025, 3, 17),
                cancelled=False,
                override_data={"title": "Team Sync (moved)"},
            )

        For convenience, construction without a database id also accepts the
        common positional form ``EventException(event_id, occurrence_date,
        cancelled, override_data)`` as well as the class-diagram order
        ``EventException(id, event_id, occurrence_date, cancelled,
        override_data)``.
        """

        # Support EventException(event_id, occurrence_date, ...) when the id is
        # omitted. In this positional form the first argument is the event id
        # and the second argument is the occurrence date.
        if isinstance(event_id, date):
            real_event_id = id
            real_occurrence_date = event_id

            if isinstance(cancelled, dict):
                # EventException(event_id, occurrence_date, cancelled, override_data)
                real_cancelled = bool(occurrence_date) if occurrence_date is not None else False
                real_override_data = cancelled
            else:
                # EventException(event_id, occurrence_date, cancelled=..., override_data=...)
                real_cancelled = bool(cancelled) if cancelled is not None else False
                if isinstance(occurrence_date, dict):
                    # EventException(event_id, occurrence_date, override_data)
                    real_override_data = occurrence_date
                else:
                    real_override_data = override_data or {}

            self.id = None
            self.event_id = int(real_event_id) if real_event_id is not None else None
            self.occurrence_date = self._normalise_date(real_occurrence_date)
            self.cancelled = bool(real_cancelled)
            self.override_data = dict(real_override_data or {})
            return

        # Standard form: EventException(id, event_id, occurrence_date, cancelled, override_data)
        # or keyword arguments in any order.
        self.id = int(id) if id is not None else None
        self.event_id = int(event_id) if event_id is not None else None
        self.occurrence_date = self._normalise_date(occurrence_date)

        if isinstance(cancelled, dict):
            # Be forgiving if override data is supplied in the cancelled position.
            self.cancelled = False
            self.override_data = dict(cancelled)
        else:
            self.cancelled = bool(cancelled)
            self.override_data = dict(override_data or {})

    @staticmethod
    def _normalise_date(value: Any) -> date | None:
        """Return a plain date for common date-like inputs (REQ-012)."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                return None
        return None

    def to_dict(self) -> dict[str, Any]:
        """Serialise the exception record to JSON-compatible values."""
        return {
            "id": self.id,
            "event_id": self.event_id,
            "occurrence_date": (
                self.occurrence_date.isoformat()
                if self.occurrence_date is not None
                else None
            ),
            "cancelled": self.cancelled,
            "override_data": dict(self.override_data),
        }
