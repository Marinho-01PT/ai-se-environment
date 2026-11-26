"""Weekly recurrence rule value object (REQ-010, REQ-014)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from calendar_app.domain.errors import ValidationError

WEEKLY_FREQUENCY = "weekly"
LIMIT_MESSAGE = "Recurrence needs an end date or a count"
END_BEFORE_START_MESSAGE = "Recurrence end date must not be before the start date"


def _coerce_weekday(value: Any) -> int | None:
    """Convert a weekday value to an integer when possible."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_date(value: Any) -> date | None:
    """Convert a date-like value to a date when possible."""
    if value is None or value == "":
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


def _coerce_count(value: Any) -> int | None:
    """Convert a recurrence count to an integer when possible."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        # Invalid counts are represented as 0 so validate() rejects them with
        # the single recurrence-limit message.
        return 0


def _start_date(start: datetime | date | str) -> date:
    """Return the date part of a recurrence start value."""
    if isinstance(start, datetime):
        return start.date()
    if isinstance(start, date):
        return start
    if isinstance(start, str):
        return datetime.fromisoformat(start).date()
    raise TypeError("start must be a datetime, date or ISO 8601 string")


class RecurrenceRule:
    """The single weekly recurrence rule of an event series (REQ-010, REQ-014).

    The rule is anchored on the weekday of the event's start date. Exactly one
    limit must be present: either an end date (``until_date``) or an occurrence
    count (``count``).
    """

    def __init__(
        self,
        frequency: str | Mapping[str, Any] = WEEKLY_FREQUENCY,
        weekday: int | str | None = None,
        until_date: date | datetime | str | None = None,
        count: int | str | None = None,
        **extra: Any,
    ) -> None:
        """Build a recurrence rule from a payload mapping or explicit values."""
        if isinstance(frequency, Mapping):
            data = frequency
            frequency = data.get("frequency", WEEKLY_FREQUENCY)
            weekday = data.get("weekday", weekday)
            until_date = data.get("until_date", until_date)
            count = data.get("count", count)

        if frequency is None:
            self.frequency = WEEKLY_FREQUENCY
        elif isinstance(frequency, str):
            self.frequency = frequency.strip().lower() or WEEKLY_FREQUENCY
        else:
            self.frequency = str(frequency).strip().lower()

        self.weekday = _coerce_weekday(weekday)
        self.until_date = _coerce_date(until_date)
        self.count = _coerce_count(count)

    def validate(self, start: datetime) -> None:
        """Validate the recurrence rule against its series start (REQ-010).

        A weekly rule is valid when exactly one of ``until_date`` or ``count``
        is set, the count is at least 1, and an end date is not before the
        start date.
        """
        if self.frequency != WEEKLY_FREQUENCY:
            raise ValidationError(LIMIT_MESSAGE)

        has_until_date = self.until_date is not None
        has_count = self.count is not None

        if has_until_date == has_count:
            raise ValidationError(LIMIT_MESSAGE)

        if has_count:
            if not isinstance(self.count, int) or self.count < 1:
                raise ValidationError(LIMIT_MESSAGE)

        if has_until_date:
            start_day = _start_date(start)
            if self.until_date is None:
                raise ValidationError(LIMIT_MESSAGE)
            if self.until_date < start_day:
                raise ValidationError(END_BEFORE_START_MESSAGE)

    def to_dict(self) -> dict:
        """Serialise the recurrence rule for API responses (REQ-014)."""
        return {
            "frequency": self.frequency,
            "weekday": self.weekday,
            "until_date": self.until_date.isoformat() if self.until_date else None,
            "count": self.count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> RecurrenceRule | None:
        """Build a rule from a payload mapping, or return None when absent."""
        if not data:
            return None
        return cls(data)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RecurrenceRule):
            return NotImplemented
        return (
            self.frequency,
            self.weekday,
            self.until_date,
            self.count,
        ) == (
            other.frequency,
            other.weekday,
            other.until_date,
            other.count,
        )

    def __repr__(self) -> str:
        return (
            "RecurrenceRule("
            f"frequency={self.frequency!r}, "
            f"weekday={self.weekday!r}, "
            f"until_date={self.until_date!r}, "
            f"count={self.count!r})"
        )
