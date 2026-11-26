"""Occurrence read model for one rendered event instance (REQ-006, REQ-007, REQ-011, REQ-014, REQ-016)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from calendar_app.domain.recurrence_rule import RecurrenceRule


class Occurrence:
    """One concrete instance of an event on a certain date.

    The month view (REQ-006), the week view (REQ-007) and the reminder check
    (REQ-016) work on occurrences rather than on the stored events, because a
    weekly series produces one occurrence per week (REQ-011).  The detail view
    (REQ-014) reads the description and the recurrence rule carried here.
    """

    def __init__(
        self,
        event_id: int,
        title: str,
        occurrence_date: date,
        start: datetime,
        end: datetime,
        all_day: bool = False,
        is_recurring: bool = False,
        description: str = "",
        recurrence: RecurrenceRule | None = None,
    ) -> None:
        self.event_id: int = event_id
        self.title: str = title
        # ``date`` is the day cell the occurrence belongs to, ``occurrence_date``
        # is the same value under the name used by the exception handling.
        self.date: date = occurrence_date
        self.start: datetime = start
        self.end: datetime = end
        self.all_day: bool = all_day
        self.is_recurring: bool = is_recurring
        self.description: str = description
        self.recurrence: RecurrenceRule | None = recurrence

    @property
    def occurrence_date(self) -> date:
        """The date of this occurrence (alias of ``date``)."""
        return self.date

    @occurrence_date.setter
    def occurrence_date(self, value: date) -> None:
        self.date = value

    def to_dict(self) -> dict[str, Any]:
        """Serialise the occurrence for the JSON API.

        Includes the description and the recurrence rule so the frontend can
        render the detail view without another request (REQ-014).  All-day
        occurrences keep their normalised 00:00 times but are flagged with
        ``all_day`` so no time label is rendered (REQ-009, REQ-006).
        """
        return {
            "event_id": self.event_id,
            "title": self.title,
            "date": self.date.isoformat(),
            "occurrence_date": self.date.isoformat(),
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "all_day": self.all_day,
            "is_recurring": self.is_recurring,
            "description": self.description,
            "recurrence": self.recurrence.to_dict() if self.recurrence else None,
        }

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Occurrence):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def __repr__(self) -> str:
        return (
            f"Occurrence(event_id={self.event_id!r}, title={self.title!r}, "
            f"date={self.date!r}, start={self.start!r}, end={self.end!r}, "
            f"all_day={self.all_day!r}, is_recurring={self.is_recurring!r})"
        )

