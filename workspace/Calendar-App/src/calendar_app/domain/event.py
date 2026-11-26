"""Domain entity for a calendar event.

Implements REQ-001, REQ-002, REQ-003, REQ-004, REQ-009, REQ-010, REQ-014 and
REQ-015.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from typing import Any

from calendar_app.domain.errors import ValidationError
from calendar_app.domain.recurrence_rule import RecurrenceRule

TITLE_MAX_LENGTH = 120
DESCRIPTION_MAX_LENGTH = 1000

TITLE_REQUIRED_MESSAGE = "Title is required"
TITLE_TOO_LONG_MESSAGE = "Title must be at most 120 characters"
END_AFTER_START_MESSAGE = "End must be after start"
DESCRIPTION_TOO_LONG_MESSAGE = "Description must be at most 1000 characters"
START_REQUIRED_MESSAGE = "Start is required"

_MISSING = object()


def _first_value(data: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present value for one of the aliases in *keys*."""
    for key in keys:
        if key in data:
            return data[key]
    return _MISSING


def _to_datetime(value: Any, field_name: str) -> datetime | None:
    """Parse an ISO 8601 string, date or datetime into a naive datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone().replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed_date = date.fromisoformat(text)
            except ValueError:
                raise ValidationError(f"Invalid {field_name} date-time") from None
            return datetime.combine(parsed_date, time.min)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    raise ValidationError(f"Invalid {field_name} date-time")


def _to_bool(value: Any) -> bool:
    """Coerce common JSON/form values to a boolean."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y", "t"}
    return bool(value)


def _to_int(value: Any) -> int | None:
    """Parse an integer identifier, returning None for an absent value."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError("Invalid event id") from None


def _to_recurrence(value: Any) -> RecurrenceRule | None:
    """Build a RecurrenceRule from a dict, JSON string or existing rule."""
    if value is None:
        return None
    if isinstance(value, RecurrenceRule):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                raise ValidationError("Invalid recurrence rule") from None
            return _to_recurrence(parsed)
        return RecurrenceRule(frequency=text)
    if isinstance(value, Mapping):
        return RecurrenceRule.from_dict(value)
    raise ValidationError("Invalid recurrence rule")


class Event:
    """A single calendar event, optionally the anchor of a weekly series.

    The entity is deliberately constructed without validation so that the
    application service can decide when validation and persistence happen.
    Call :meth:`validate` after :meth:`__init__` or :meth:`apply_changes`
    (REQ-001, REQ-004).
    """

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self.id: int | None = None
        self.title: str = ""
        self.start: datetime | None = None
        self.end: datetime | None = None
        self.all_day: bool = False
        self.description: str = ""
        self.created_at: datetime = datetime.now()
        self.recurrence: RecurrenceRule | None = None

        if data is not None:
            self._load(data)

    def _load(self, data: Mapping[str, Any]) -> None:
        """Populate all fields from persisted or request data."""
        value = _first_value(data, ("id",))
        if value is not _MISSING:
            self.id = _to_int(value)

        value = _first_value(data, ("created_at", "createdAt"))
        if value is not _MISSING:
            parsed = _to_datetime(value, "created_at")
            if parsed is not None:
                self.created_at = parsed

        self._apply_editable_fields(data)

    def _apply_editable_fields(self, data: Mapping[str, Any]) -> None:
        """Overwrite the fields the Calendar Owner may change (REQ-004)."""
        value = _first_value(data, ("title",))
        if value is not _MISSING:
            self.title = "" if value is None else str(value)

        value = _first_value(data, ("start", "start_time"))
        if value is not _MISSING:
            self.start = _to_datetime(value, "start")

        value = _first_value(data, ("end", "end_time"))
        if value is not _MISSING:
            self.end = _to_datetime(value, "end")

        value = _first_value(data, ("all_day", "allDay"))
        if value is not _MISSING:
            self.all_day = _to_bool(value)

        value = _first_value(data, ("description",))
        if value is not _MISSING:
            self.description = "" if value is None else str(value)

        value = _first_value(data, ("recurrence", "recurrence_rule"))
        if value is _MISSING:
            # Also accept recurrence fields sent at the top level.
            if any(
                key in data
                for key in ("frequency", "until_date", "untilDate", "count")
            ):
                value = {
                    "frequency": data.get("frequency", "weekly"),
                    "until_date": data.get("until_date", data.get("untilDate")),
                    "count": data.get("count"),
                }
            else:
                value = _MISSING

        if value is not _MISSING:
            self.recurrence = _to_recurrence(value)

    def apply_changes(self, data: Mapping[str, Any]) -> None:
        """Overwrite editable fields on an existing event (REQ-004)."""
        if not data:
            return
        self._apply_editable_fields(data)

    def validate(self) -> None:
        """Validate and normalise the event (REQ-002, REQ-003, REQ-009)."""
        # Validate the title (REQ-002).
        title = self.title if isinstance(self.title, str) else str(self.title or "")
        title = title.strip()
        if not title:
            raise ValidationError(TITLE_REQUIRED_MESSAGE)
        if len(title) > TITLE_MAX_LENGTH:
            raise ValidationError(TITLE_TOO_LONG_MESSAGE)
        self.title = title

        # Validate the optional description (REQ-001).
        description = (
            self.description
            if isinstance(self.description, str)
            else str(self.description or "")
        )
        if len(description) > DESCRIPTION_MAX_LENGTH:
            raise ValidationError(DESCRIPTION_TOO_LONG_MESSAGE)
        self.description = description

        # Normalise all-day events and validate the time range
        # (REQ-003, REQ-009).
        if self.start is None:
            if self.all_day and self.end is not None:
                self.start = datetime.combine(self.end.date(), time.min)
            else:
                raise ValidationError(START_REQUIRED_MESSAGE)

        if self.all_day:
            start_date = self.start.date()
            self.start = datetime.combine(start_date, time.min)
            self.end = datetime.combine(start_date + timedelta(days=1), time.min)
        else:
            if self.end is None or self.end <= self.start:
                raise ValidationError(END_AFTER_START_MESSAGE)

        # Anchor the weekly recurrence rule on the start weekday and validate
        # it (REQ-010).
        if self.recurrence is not None:
            self.recurrence.weekday = self.start.weekday()
            self.recurrence.validate(self.start)

    def is_recurring(self) -> bool:
        """Return True when this event is the anchor of a recurring series."""
        return self.recurrence is not None

    def to_dict(self) -> dict:
        """Serialise the event for the JSON API and persistence layer."""
        return {
            "id": self.id,
            "title": self.title,
            "start": self.start.isoformat() if self.start is not None else None,
            "end": self.end.isoformat() if self.end is not None else None,
            "all_day": self.all_day,
            "description": self.description,
            "created_at": (
                self.created_at.isoformat() if self.created_at is not None else None
            ),
            "recurrence": (
                self.recurrence.to_dict() if self.recurrence is not None else None
            ),
        }

    def __repr__(self) -> str:
        return (
            f"Event(id={self.id!r}, title={self.title!r}, "
            f"start={self.start!r}, end={self.end!r}, "
            f"all_day={self.all_day!r}, recurrence={self.recurrence!r})"
        )
