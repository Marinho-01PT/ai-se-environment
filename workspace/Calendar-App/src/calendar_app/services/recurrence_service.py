"""Expansion of weekly recurring series into concrete occurrences.

The module implements the recurrence half of the calendar domain:

* REQ-010 - a weekly rule anchored on the weekday of the start date is
  limited by exactly one of an end date or an occurrence count.
* REQ-011 - every occurrence of the series is materialised for the requested
  date range so that the month and week views can render it.
* REQ-012 - single occurrence edits and cancellations are stored as
  :class:`~calendar_app.domain.event_exception.EventException` records and are
  applied to the expanded occurrences by this service.

All-day events are stored with a *date inclusive* end: an event from
2025-03-10 to 2025-03-12 (both values at midnight) covers the 10th, the 11th and
the 12th, and a single-date all-day event has its start and end on the same date
(REQ-009).  Timed events are split per covered day and clipped to the requested
range so that the week view only draws the part of an event that falls inside
the displayed week (REQ-007); a timed event ending exactly at 00:00 does not
cover the following day.

All-day occurrences deliberately carry no time-of-day: their ``start`` and
``end`` are ``None`` and only ``occurrence_date`` identifies the day they belong
to, so neither the API nor the UI emits a time label (REQ-009).

The overlap test for an all-day occurrence uses an *exclusive* effective end
derived from the stored inclusive end date (the next midnight).  This keeps an
all-day event visible on its date even though its stored start and end may both
be midnight (REQ-004, REQ-009).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from calendar_app.domain.event import Event
from calendar_app.domain.event_exception import EventException
from calendar_app.domain.occurrence import Occurrence
from calendar_app.domain.recurrence_rule import RecurrenceRule

__all__ = ["RecurrenceService"]

_ONE_DAY = timedelta(days=1)
_ONE_WEEK = timedelta(weeks=1)
_MICROSECOND = timedelta(microseconds=1)

# Safety net so a corrupt rule can never make the expansion loop run forever.
_MAX_OCCURRENCES = 100_000


def _parse_datetime(value: Any) -> datetime | None:
    """Best-effort conversion of a stored value to a naive datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _parse_date(value: Any) -> date | None:
    """Best-effort conversion of a stored value to a plain date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text).date()
        except ValueError:
            return None
    return None


def _as_date(value: Any) -> date | None:
    """Normalise ``value`` to a date (alias of :func:`_parse_date` with intent)."""
    return _parse_date(value)


def _flatten_exceptions(exceptions: Any) -> list[EventException]:
    """Accept a list, a single record or the ``event id -> list`` lookup map."""
    if exceptions is None:
        return []
    if isinstance(exceptions, EventException):
        return [exceptions]
    if isinstance(exceptions, dict):
        flat: list[EventException] = []
        for value in exceptions.values():
            flat.extend(_flatten_exceptions(value))
        return flat
    if isinstance(exceptions, Iterable):
        flat = []
        for item in exceptions:
            if isinstance(item, EventException):
                flat.append(item)
            elif isinstance(item, (list, tuple, set)):
                flat.extend(_flatten_exceptions(item))
        return flat
    return []


class RecurrenceService:
    """Expand events into occurrences and apply per-occurrence exceptions.

    The service is stateless: it only reads domain objects and never touches
    the database, which keeps the recurrence logic easy to test.
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def expand(
        self,
        event: Event,
        range_start: date,
        range_end: date,
    ) -> list[Occurrence]:
        """Return the occurrences of ``event`` inside ``range_start``..``range_end``.

        REQ-011: a weekly series yields one occurrence per week inside the
        range.  A plain event yields one occurrence per day it covers so that a
        multi-day event is visible in every day cell of the month view (REQ-006)
        and in the correct column of the week view (REQ-007).

        The range is treated as an inclusive date range: both ``range_start``
        and ``range_end`` are days that belong to the requested period.  For
        all-day events the overlap test uses the exclusive next midnight of the
        stored inclusive end date so that an event whose start and end are both
        midnight is still returned (REQ-004, REQ-009).
        """
        if event is None:
            return []

        start_day = _as_date(range_start)
        end_day = _as_date(range_end)
        if start_day is None or end_day is None:
            return []
        if start_day > end_day:
            start_day, end_day = end_day, start_day

        if self._is_recurring(event):
            return self._expand_series(event, start_day, end_day)
        return self._expand_plain(event, start_day, end_day)

    def apply_exceptions(
        self,
        occurrences: list[Occurrence],
        exceptions: list[EventException],
    ) -> list[Occurrence]:
        """Apply cancellation / override records to expanded occurrences (REQ-012).

        A cancelled exception removes the occurrence; an override replaces the
        title, description, all-day flag and the *time* of the occurrence but
        keeps the occurrence on the date it was expanded for, so that editing
        one occurrence never moves or rewrites the other occurrences of the
        series.
        """
        if not occurrences:
            return []

        records = _flatten_exceptions(exceptions)
        if not records:
            return list(occurrences)

        by_key: dict[tuple[Any, date], EventException] = {}
        by_date: dict[date, EventException] = {}
        for exception in records:
            occurrence_date = _as_date(exception.occurrence_date)
            if occurrence_date is None:
                continue
            event_id = exception.event_id if isinstance(exception.event_id, int) else None
            if event_id is None:
                by_date[occurrence_date] = exception
            else:
                by_key[(event_id, occurrence_date)] = exception

        if not by_key and not by_date:
            return list(occurrences)

        result: list[Occurrence] = []
        for occurrence in occurrences:
            occurrence_date = _as_date(occurrence.occurrence_date)
            exception = None
            if occurrence_date is not None:
                exception = by_key.get((occurrence.event_id, occurrence_date))
                if exception is None:
                    exception = by_date.get(occurrence_date)
            if exception is None:
                result.append(occurrence)
                continue
            if exception.cancelled:
                # The whole occurrence was deleted for this series (REQ-012).
                continue
            result.append(self._override_occurrence(occurrence, exception))
        return result

    # ------------------------------------------------------------------
    # Plain events
    # ------------------------------------------------------------------
    def _expand_plain(
        self,
        event: Event,
        range_start: date,
        range_end: date,
    ) -> list[Occurrence]:
        """Turn a non-recurring event into its occurrence(s)."""
        start = _parse_datetime(getattr(event, "start", None))
        if start is None:
            return []
        end = _parse_datetime(getattr(event, "end", None))
        if end is None:
            end = start

        if bool(getattr(event, "all_day", False)):
            start_day = start.date()
            end_day = end.date() if end is not None else start_day
            if end_day < start_day:
                end_day = start_day
            return self._all_day_occurrences(
                event,
                start_day,
                end_day,
                range_start,
                range_end,
                is_recurring=False,
                rule=None,
            )

        if end < start:
            end = start
        return self._timed_occurrences(
            event,
            start,
            end,
            range_start,
            range_end,
            is_recurring=False,
            rule=None,
        )

    # ------------------------------------------------------------------
    # Weekly series
    # ------------------------------------------------------------------
    def _expand_series(
        self,
        event: Event,
        range_start: date,
        range_end: date,
    ) -> list[Occurrence]:
        """Expand the weekly series of ``event`` inside the requested range (REQ-010)."""
        rule = getattr(event, "recurrence", None)
        start_dt = _parse_datetime(getattr(event, "start", None))
        if rule is None or start_dt is None:
            return []

        end_dt = _parse_datetime(getattr(event, "end", None))
        if end_dt is None:
            end_dt = start_dt
        if end_dt < start_dt:
            end_dt = start_dt

        until_date = _parse_date(rule.until_date)
        count = rule.count if isinstance(rule.count, int) else None

        occurrence_date = start_dt.date()
        index = 0

        if bool(getattr(event, "all_day", False)):
            duration_days = (end_dt.date() - start_dt.date()).days

            # Jump forward to the first occurrence that can overlap the range
            # so a long running series stays cheap to expand (NFR-001, NFR-002).
            if range_start > occurrence_date:
                window_days = (range_start - occurrence_date).days - duration_days
                if window_days > 0:
                    steps = window_days // 7
                    if steps > 0:
                        occurrence_date += timedelta(weeks=steps)
                        index += steps

            occurrences: list[Occurrence] = []
            while index < _MAX_OCCURRENCES:
                if count is not None and index >= count:
                    break
                if until_date is not None and occurrence_date > until_date:
                    break
                if occurrence_date > range_end:
                    break

                occurrence_end_day = occurrence_date + timedelta(days=duration_days)
                occurrences.extend(
                    self._all_day_occurrences(
                        event,
                        occurrence_date,
                        occurrence_end_day,
                        range_start,
                        range_end,
                        is_recurring=True,
                        rule=rule,
                    )
                )
                occurrence_date += _ONE_WEEK
                index += 1
            return occurrences

        duration = end_dt - start_dt
        if duration < timedelta(0):
            duration = timedelta(0)

        # Jump forward to the first occurrence that can overlap the range.
        if range_start > occurrence_date:
            window_days = (range_start - occurrence_date).days - duration.days
            if window_days > 0:
                steps = window_days // 7
                if steps > 0:
                    occurrence_date += timedelta(weeks=steps)
                    index += steps

        occurrences = []
        while index < _MAX_OCCURRENCES:
            if count is not None and index >= count:
                break
            if until_date is not None and occurrence_date > until_date:
                break
            if occurrence_date > range_end:
                break

            occurrence_start = datetime.combine(occurrence_date, start_dt.time())
            occurrence_end = occurrence_start + duration
            occurrences.extend(
                self._timed_occurrences(
                    event,
                    occurrence_start,
                    occurrence_end,
                    range_start,
                    range_end,
                    is_recurring=True,
                    rule=rule,
                )
            )
            occurrence_date += _ONE_WEEK
            index += 1
        return occurrences

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_recurring(event: Event) -> bool:
        """Return ``True`` when the event carries a weekly rule."""
        try:
            return bool(event.is_recurring())
        except AttributeError:  # pragma: no cover - defensive
            return getattr(event, "recurrence", None) is not None

    @staticmethod
    def _covered_days(start: datetime, end: datetime) -> tuple[date, date]:
        """Return the first and last day covered by the timed span ``start``..``end``.

        ``end`` is exclusive in the sense that an event ending exactly at
        midnight does not cover the following day (REQ-007).
        """
        if end is None or end <= start:
            return start.date(), start.date()
        last_instant = end - _MICROSECOND
        if last_instant < start:
            last_instant = start
        return start.date(), last_instant.date()

    def _all_day_occurrences(
        self,
        event: Event,
        start_day: date,
        end_day: date,
        range_start: date,
        range_end: date,
        is_recurring: bool,
        rule: RecurrenceRule | None,
    ) -> list[Occurrence]:
        """One whole-day occurrence per covered date, end date inclusive (REQ-009).

        The overlap test uses the exclusive next midnight of the inclusive end
        date.  This is what keeps an all-day event whose stored start and end
        are both midnight visible on its date (REQ-004, REQ-009).
        """
        if start_day is None or end_day is None:
            return []
        if end_day < start_day:
            end_day = start_day

        # Effective exclusive end: the midnight after the inclusive end date.
        occ_start = datetime.combine(start_day, time.min)
        effective_end = datetime.combine(end_day + _ONE_DAY, time.min)
        range_start_dt = datetime.combine(range_start, time.min)
        range_end_dt = datetime.combine(range_end + _ONE_DAY, time.min)

        if not (occ_start < range_end_dt and effective_end > range_start_dt):
            return []

        occurrences: list[Occurrence] = []
        day = max(start_day, range_start)
        last_day = min(end_day, range_end)
        while day <= last_day:
            occurrences.append(
                Occurrence(
                    event_id=event.id,
                    title=event.title,
                    occurrence_date=day,
                    start=None,  # type: ignore[arg-type]
                    end=None,  # type: ignore[arg-type]
                    all_day=True,
                    is_recurring=is_recurring,
                    description=event.description or "",
                    recurrence=rule,
                )
            )
            day += _ONE_DAY
        return occurrences

    def _timed_occurrences(
        self,
        event: Event,
        start: datetime,
        end: datetime,
        range_start: date,
        range_end: date,
        is_recurring: bool,
        rule: RecurrenceRule | None,
    ) -> list[Occurrence]:
        """One day-clipped occurrence per covered date of a timed span (REQ-007)."""
        occurrences: list[Occurrence] = []
        first_day, last_day = self._covered_days(start, end)
        day = first_day
        while day <= last_day:
            if day > range_end:
                break
            if day >= range_start:
                day_start = datetime.combine(day, time.min)
                day_end = day_start + _ONE_DAY
                occurrence_start = start if start > day_start else day_start
                occurrence_end = end if end < day_end else day_end
                if occurrence_end < occurrence_start:
                    occurrence_end = occurrence_start
                occurrences.append(
                    Occurrence(
                        event_id=event.id,
                        title=event.title,
                        occurrence_date=day,
                        start=occurrence_start,
                        end=occurrence_end,
                        all_day=False,
                        is_recurring=is_recurring,
                        description=event.description or "",
                        recurrence=rule,
                    )
                )
            day += _ONE_DAY
        return occurrences

    def _override_occurrence(
        self,
        occurrence: Occurrence,
        exception: EventException,
    ) -> Occurrence:
        """Return a copy of ``occurrence`` with the exception's overrides applied.

        REQ-012: the overridden occurrence stays on the date it was expanded
        for; only an explicitly supplied ``date`` / ``occurrence_date`` moves
        it.  Times, title, description and the all-day flag come from the
        override record when present.
        """
        data = exception.override_data or {}
        if not isinstance(data, dict):
            data = {}

        base_date = _as_date(occurrence.occurrence_date)
        if base_date is None and occurrence.start is not None:
            base_date = occurrence.start.date()
        explicit_date = _as_date(data.get("date")) or _as_date(data.get("occurrence_date"))
        target_date = explicit_date or base_date or date.today()

        title = data.get("title")
        if not isinstance(title, str) or not title:
            title = occurrence.title

        description = data.get("description", occurrence.description)
        if description is None:
            description = ""
        if not isinstance(description, str):
            description = str(description)

        all_day = occurrence.all_day
        if data.get("all_day") is not None:
            all_day = bool(data.get("all_day"))

        if all_day:
            # All-day occurrences carry no time-of-day (REQ-009).
            start = None  # type: ignore[assignment]
            end = None  # type: ignore[assignment]
        else:
            override_start = _parse_datetime(data.get("start"))
            override_end = _parse_datetime(data.get("end"))
            if override_start is not None:
                start = datetime.combine(target_date, override_start.time())
            elif occurrence.start is not None:
                start = datetime.combine(target_date, occurrence.start.time())
            else:
                start = datetime.combine(target_date, time.min)

            if (
                override_start is not None
                and override_end is not None
                and override_end > override_start
            ):
                duration = override_end - override_start
            elif (
                occurrence.start is not None
                and occurrence.end is not None
                and occurrence.end > occurrence.start
            ):
                duration = occurrence.end - occurrence.start
            else:
                duration = _ONE_DAY
            end = start + duration

        return Occurrence(
            event_id=occurrence.event_id,
            title=title,
            occurrence_date=target_date,
            start=start,  # type: ignore[arg-type]
            end=end,  # type: ignore[arg-type]
            all_day=all_day,
            is_recurring=occurrence.is_recurring,
            description=description,
            recurrence=occurrence.recurrence,
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"
