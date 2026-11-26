"""Application service for calendar events.

This module implements the application layer between the REST API and the
persistence/recurrence layers.  It validates event input, performs the
scope-aware create/update/delete operations (REQ-001, REQ-004, REQ-005,
REQ-009, REQ-010, REQ-012), lists occurrences for a date range (REQ-006,
REQ-007, REQ-011), returns a single event for the detail view (REQ-014) and
searches event titles (REQ-013, NFR-002).

Occurrence exceptions are handled per occurrence: an exception record always
names the *original* occurrence date of the series occurrence it replaces
(REQ-012), so a "this occurrence only" edit changes exactly one occurrence and
leaves every other occurrence of the series at the series values.

All-day events (REQ-009) carry a date but no time of day, so the service keeps
their ``start`` and ``end`` as plain ISO date strings (``YYYY-MM-DD``) and the
occurrences it emits for them have no start or end time at all.  Because an
all-day event stores the very date it covers as its end, the range lookup used
by the month view, the week view and the reminder poll widens the requested
window by one day and then trims the occurrences with an all-day-aware overlap
test, so an all-day event always shows up on its own date (REQ-009, REQ-004).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Mapping

from calendar_app.domain.errors import NotFoundError, ValidationError
from calendar_app.domain.event import END_AFTER_START_MESSAGE, Event
from calendar_app.domain.event_exception import EventException
from calendar_app.domain.occurrence import Occurrence
from calendar_app.persistence.event_repository import EventRepository
from calendar_app.services.recurrence_service import RecurrenceService

__all__ = ["EventService"]

#: Scope values meaning "this occurrence only" (REQ-012).
_SINGLE_SCOPE_VALUES = frozenset(
    {
        "single",
        "one",
        "once",
        "this",
        "this_one",
        "this_occurrence",
        "occurrence",
        "occurrence_only",
        "only_this",
        "only",
        "only_occurrence",
        "single_occurrence",
        "one_occurrence",
        "just_this",
        "exception",
    }
)

#: Scope values meaning "the whole series" (or "the event" for plain events).
_SERIES_SCOPE_VALUES = frozenset(
    {
        "",
        "series",
        "all",
        "all_occurrences",
        "all_events",
        "whole_series",
        "entire_series",
        "full_series",
        "the_series",
        "series_scope",
        "series_wide",
        "recurring",
        "everything",
    }
)

#: Editable event fields copied into an occurrence override record (REQ-012).
_OVERRIDE_FIELDS = ("title", "start", "end", "all_day", "description")

_MIDNIGHT = time.min
#: An all-day event of a day ends on that same date at 23:59:59 while it is
#: expanded into occurrences (REQ-009).
_END_OF_DAY = time(23, 59, 59)

#: One day, used to widen the lookup window of all-day events (REQ-009).
_ONE_DAY = timedelta(days=1)

#: Safety cap for the number of day occurrences produced by the fallback path.
_MAX_OCCURRENCE_DAYS = 3660


class _DateOnly(str):
    """A plain ISO date string (``YYYY-MM-DD``) used for all-day limits (REQ-009).

    An all-day event has a date but no time of day, so both its ``start`` and
    its ``end`` are stored as plain ISO date strings.  Subclassing :class:`str`
    keeps the value JSON friendly (it serialises as ``"2025-03-10"``) while
    still answering ``isoformat()`` for code paths that treat event limits as
    date-time values.
    """

    __slots__ = ()

    def isoformat(self) -> str:
        """Return the underlying plain string, mirroring ``date.isoformat()``."""
        return self[:]

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"_DateOnly({self[:]!r})"


# ----------------------------------------------------------------------
# Small parsing helpers
# ----------------------------------------------------------------------
def _parse_datetime(value: Any) -> datetime | None:
    """Convert an ISO string, :class:`datetime` or :class:`date` into a datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, _MIDNIGHT)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _has_clock_time(value: Any) -> bool:
    """Return True when *value* carries an explicit time of day (not midnight)."""
    moment = _parse_datetime(value)
    if moment is None:
        return False
    return (moment.hour, moment.minute, moment.second, moment.microsecond) != (0, 0, 0, 0)


def _as_bool(value: Any) -> bool:
    """Interpret a JSON / form boolean without raising on strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


class EventService:
    """Coordinate validation, persistence and recurrence expansion.

    The service owns the ordering of operations used by every write path:
    build/load the :class:`Event`, apply the request changes, validate the
    entity and only then persist (REQ-002, REQ-003, REQ-004, REQ-012).
    """

    def __init__(
        self,
        repository: EventRepository,
        recurrence_service: RecurrenceService | None = None,
    ) -> None:
        """Create the service for *repository*.

        Args:
            repository: The persistence gateway used for all event storage.
            recurrence_service: Optional pre-built recurrence expander; a new
                one is created when omitted.
        """
        self.repository: EventRepository = repository
        self.recurrence_service: RecurrenceService = recurrence_service or RecurrenceService()

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    def create_event(self, data: Mapping[str, Any] | None) -> Event:
        """Create and store a one-off, all-day or weekly recurring event.

        Implements REQ-001 (create), REQ-009 (all-day events carry a date but no
        time of day) and REQ-010 (weekly recurrence).  The payload is turned
        into an :class:`Event`, validated (title in REQ-002, time range in
        REQ-003, recurrence rule in REQ-010) and only persisted when validation
        passed, so a rejected event is never stored.
        """
        payload = self._prepare_payload(data)
        event = Event(payload)
        self._validate_event(event)
        saved = self.repository.save(event)
        return self._format_all_day_event(saved)

    def update_event(
        self,
        event_id: int,
        data: Mapping[str, Any] | None,
        scope: str | None = "series",
        occurrence_date: date | str | None = None,
    ) -> Event:
        """Change an existing event (REQ-004) applying the chosen scope (REQ-012).

        ``scope`` decides whether the change is stored on the series itself or
        as an :class:`EventException` override for a single occurrence.  The
        series event row is never written when the Owner chose "this
        occurrence only", so the other occurrences keep the series values.

        A single-occurrence edit of a recurring series *must* name the original
        occurrence date; otherwise the request is rejected with
        ``Occurrence date is required`` (REQ-012).

        Raises:
            NotFoundError: when no event with *event_id* exists (REQ-004).
            ValidationError: for an unknown scope, a missing occurrence date
                on a single-occurrence edit, an unparseable occurrence date or
                failing event validation (REQ-002, REQ-003, REQ-010).
        """
        event = self._require_event(event_id)
        scope_kind = self._normalise_scope(scope)

        # A single-occurrence edit of a recurring series has to name the
        # occurrence it applies to; fall back to the series start only for
        # plain events where the scope is meaningless (REQ-012).
        anchor = self._resolve_occurrence_date(
            occurrence_date,
            required=(scope_kind == "single" and event.is_recurring()),
        )

        payload = self._prepare_payload(data)

        # A payload that supplies real clock times turns an all-day event into
        # a timed event, so the end-after-start rule applies again (REQ-003).
        self._infer_timed_event(payload)

        event.apply_changes(payload)
        self._validate_event(event)

        if scope_kind == "single" and event.is_recurring():
            target_date = anchor or self._series_start_date(event)
            override = self._build_override(event, payload)
            self._store_exception(
                EventException(
                    event_id=event.id,
                    occurrence_date=target_date,
                    cancelled=False,
                    override_data=override,
                )
            )
            return self._format_all_day_event(event)

        updated = self.repository.update(event)
        return self._format_all_day_event(updated)

    def delete_event(
        self,
        event_id: int,
        scope: str | None = "series",
        occurrence_date: date | str | None = None,
    ) -> None:
        """Delete an event after confirmation (REQ-005) with the chosen scope (REQ-012).

        A single-occurrence deletion of a recurring series stores a cancelled
        exception for exactly that occurrence date; every other deletion removes
        the event row together with its exception rows.

        Raises:
            NotFoundError: when no event with *event_id* exists (REQ-005).
            ValidationError: for an unknown scope, or when an occurrence
                deletion is requested without a usable occurrence date.
        """
        event = self._require_event(event_id)
        scope_kind = self._normalise_scope(scope)
        single_series = scope_kind == "single" and event.is_recurring()
        anchor = self._resolve_occurrence_date(occurrence_date, required=single_series)

        if single_series:
            self._store_exception(
                EventException(
                    event_id=event.id,
                    occurrence_date=anchor,
                    cancelled=True,
                    override_data={},
                )
            )
            return

        self.repository.delete(event.id)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def get_event(self, event_id: int) -> Event:
        """Return a single event for the detail view (REQ-014).

        All-day events are returned with their plain ISO date limits so the
        detail view shows a date without a start or end time (REQ-009).

        Raises:
            NotFoundError: when no event with *event_id* exists.
        """
        return self._format_all_day_event(self._require_event(event_id))

    def list_occurrences(
        self,
        range_start: date | str,
        range_end: date | str,
    ) -> list[Occurrence]:
        """Return every occurrence overlapping the date range (REQ-006, REQ-007, REQ-011).

        Plain events are expanded to their single occurrence, weekly series are
        expanded across the range and per-occurrence exceptions are applied to
        the single occurrence whose date equals the exception's original date.
        Exceptions for all returned events are fetched with one batched query
        so a month holding many series stays fast (NFR-001, NFR-002).

        The range lookup is widened by one day on both sides and the resulting
        occurrences are trimmed with an all-day-aware overlap test: an all-day
        event stores its own date as ``end``, so a strict ``end > range_start``
        comparison would drop it whenever the range starts on the event's day
        (REQ-009).  All-day occurrences are reported without a start or end
        time because an all-day event has a date but no start or end time.
        """
        start = self._coerce_date(range_start)
        end = self._coerce_date(range_end)
        if start is None or end is None:
            raise ValidationError("Date range is required")
        if end < start:
            start, end = end, start

        # Widen the lookup so all-day events (end == start date) are found even
        # when the requested window starts or ends on the event's own date
        # (REQ-009, REQ-004).
        lookup_start = start - _ONE_DAY
        lookup_end = end + _ONE_DAY

        events = self.repository.find_in_range(lookup_start, lookup_end)
        event_ids = [event.id for event in events if event.id is not None]
        exceptions_by_event: dict[int, list[EventException]] = (
            self.repository.find_exceptions_for(event_ids) if event_ids else {}
        )

        occurrences: list[Occurrence] = []
        for event in events:
            self._prepare_for_expansion(event)
            expanded = self.recurrence_service.expand(event, lookup_start, lookup_end)
            if not expanded and getattr(event, "all_day", False):
                # Defensive fallback: an all-day event that clearly covers the
                # requested days must still be listed (REQ-009).
                expanded = self._fallback_all_day_occurrences(event, start, end)

            exceptions = exceptions_by_event.get(event.id, []) if event.id is not None else []
            if exceptions and expanded:
                expanded = self._apply_exceptions(expanded, exceptions)

            for occurrence in expanded:
                if not self._overlaps_range(occurrence, start, end):
                    continue
                self._hide_all_day_times(occurrence)
                occurrences.append(occurrence)

        occurrences.sort(key=self._occurrence_sort_key)
        return occurrences

    def search_events(self, query: str | None) -> list[Event]:
        """Search events by a case-insensitive title substring (REQ-013, NFR-002).

        Results are ordered by start date-time ascending.  A blank query yields
        an empty list so the UI can show its "No events found" state.
        """
        text = (query or "").strip()
        if not text:
            return []
        events = self.repository.search_by_title(text)
        events.sort(key=lambda event: (event.start, (event.title or "").lower(), event.id or 0))
        return [self._format_all_day_event(event) for event in events]

    # ------------------------------------------------------------------
    # Validation helper
    # ------------------------------------------------------------------
    def validate(self, data: Mapping[str, Any] | None) -> None:
        """Validate a request payload without storing anything (REQ-002, REQ-003, REQ-010).

        Raises:
            ValidationError: with the user-facing message of the first failing rule.
        """
        event = Event(self._prepare_payload(data))
        self._validate_event(event)

    # ------------------------------------------------------------------
    # Range trimming (REQ-006, REQ-009)
    # ------------------------------------------------------------------
    @classmethod
    def _overlaps_range(
        cls,
        occurrence: Occurrence,
        range_start: date,
        range_end: date,
    ) -> bool:
        """Tell whether *occurrence* falls inside the inclusive day range (REQ-006, REQ-009).

        The test works on calendar days rather than raw date-times so an
        all-day occurrence whose stored end equals its start date is kept for
        its own day, and a timed event ending exactly at midnight is not lost.
        """
        start_day, end_day = cls._occurrence_day_range(occurrence)
        if start_day is None:
            return True
        if end_day is None or end_day < start_day:
            end_day = start_day
        return start_day <= range_end and end_day >= range_start

    @classmethod
    def _occurrence_day_range(cls, occurrence: Occurrence) -> tuple[date | None, date | None]:
        """Return the first and last calendar day an occurrence covers (REQ-009)."""
        start_value = getattr(occurrence, "start", None)
        end_value = getattr(occurrence, "end", None)

        start_day = cls._coerce_date(start_value)
        if start_day is None:
            start_day = cls._coerce_date(getattr(occurrence, "occurrence_date", None))

        end_day = cls._coerce_date(end_value)
        if end_day is None:
            end_day = start_day
        elif start_day is not None and end_day < start_day:
            end_day = start_day

        return start_day, end_day

    @classmethod
    def _event_day_range(cls, event: Event) -> tuple[date | None, date | None]:
        """Return the first and last calendar day an event covers (REQ-009)."""
        start_day = cls._coerce_date(getattr(event, "start", None))
        if start_day is None:
            return None, None
        end_day = cls._coerce_date(getattr(event, "end", None))
        if end_day is None or end_day < start_day:
            end_day = start_day
        return start_day, end_day

    def _fallback_all_day_occurrences(
        self,
        event: Event,
        range_start: date,
        range_end: date,
    ) -> list[Occurrence]:
        """Build the all-day occurrences of *event* when expansion returned none (REQ-009).

        Only used for non-recurring all-day events whose covered days intersect
        the requested range; every covered day inside the range becomes one
        time-less occurrence so the views show the title in each day cell.
        """
        if event.id is None or event.is_recurring():
            return []

        start_day, end_day = self._event_day_range(event)
        if start_day is None or end_day is None:
            return []

        first = max(start_day, range_start)
        last = min(end_day, range_end)
        if last < first:
            return []

        occurrences: list[Occurrence] = []
        day = first
        while day <= last and len(occurrences) < _MAX_OCCURRENCE_DAYS:
            occurrences.append(
                Occurrence(
                    event_id=event.id,
                    title=event.title or "",
                    occurrence_date=day,
                    start=datetime.combine(day, _MIDNIGHT),
                    end=datetime.combine(day, _END_OF_DAY),
                    all_day=True,
                    is_recurring=False,
                    description=event.description or "",
                    recurrence=event.recurrence,
                )
            )
            day += _ONE_DAY
        return occurrences

    # ------------------------------------------------------------------
    # Occurrence exception handling (REQ-012)
    # ------------------------------------------------------------------
    def _apply_exceptions(
        self,
        occurrences: list[Occurrence],
        exceptions: list[EventException],
    ) -> list[Occurrence]:
        """Apply each exception to the single occurrence it was recorded for (REQ-012).

        Exceptions are keyed by ``(series_id, occurrence_date)`` where the date
        is the *original* occurrence date of the series.  Only the occurrence
        carrying that exact key receives the override values; all other
        occurrences of the series keep the series values, so a "this occurrence
        only" edit changes exactly one occurrence and a single-occurrence
        cancellation removes exactly one occurrence.
        """
        exception_map = self._exception_map(exceptions)
        if not exception_map:
            return list(occurrences)

        result: list[Occurrence] = list(occurrences)
        for key, exception in exception_map.items():
            targets = [item for item in result if self._occurrence_key(item) == key]
            if not targets:
                continue
            updated = self.recurrence_service.apply_exceptions(list(targets), [exception])
            replaced_ids = {id(item) for item in targets}
            result = [item for item in result if id(item) not in replaced_ids]
            result.extend(updated or [])
        return result

    @classmethod
    def _exception_map(
        cls,
        exceptions: list[EventException],
    ) -> dict[tuple[int, date], EventException]:
        """Build the ``(series_id, original occurrence date)`` lookup map (REQ-012)."""
        mapping: dict[tuple[int, date], EventException] = {}
        for exception in exceptions or []:
            series_id = cls._coerce_int(getattr(exception, "event_id", None))
            occurrence_date = cls._coerce_date(getattr(exception, "occurrence_date", None))
            if series_id is None or occurrence_date is None:
                continue
            mapping[(series_id, occurrence_date)] = exception
        return mapping

    @classmethod
    def _occurrence_key(cls, occurrence: Occurrence) -> tuple[int | None, date | None]:
        """Return the ``(series_id, occurrence date)`` key of an occurrence (REQ-012)."""
        series_id = cls._coerce_int(getattr(occurrence, "event_id", None))
        occurrence_date = cls._coerce_date(getattr(occurrence, "occurrence_date", None))
        return (series_id, occurrence_date)

    def _store_exception(self, exception: EventException) -> None:
        """Persist an occurrence exception, reusing the id of an existing one (REQ-012)."""
        if exception.event_id is None or exception.occurrence_date is None:
            return
        existing = self.repository.find_exceptions_for([exception.event_id])
        for stored in existing.get(exception.event_id, []):
            if self._coerce_date(stored.occurrence_date) == self._coerce_date(
                exception.occurrence_date
            ):
                exception.id = stored.id
                break
        self.repository.save_exception(exception)

    @classmethod
    def _build_override(cls, event: Event, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Build the JSON-friendly override payload of a single occurrence edit (REQ-012).

        Only the fields the Owner actually submitted are copied, so an edit of
        the title alone never moves or re-times the occurrence.
        """
        override: dict[str, Any] = {}
        if "title" in payload:
            override["title"] = event.title
        if "description" in payload:
            override["description"] = event.description or ""
        if "all_day" in payload:
            override["all_day"] = bool(event.all_day)
        if "start" in payload:
            start_value = cls._isoformat(event.start)
            if start_value is not None:
                override["start"] = start_value
        if "end" in payload:
            end_value = cls._isoformat(event.end)
            if end_value is not None:
                override["end"] = end_value
        return {key: override[key] for key in _OVERRIDE_FIELDS if key in override}

    # ------------------------------------------------------------------
    # Payload normalisation
    # ------------------------------------------------------------------
    @classmethod
    def _prepare_payload(cls, data: Mapping[str, Any] | None) -> dict[str, Any]:
        """Copy the request payload and strip the time of day of all-day events (REQ-009).

        An all-day event has a date but no start or end time, so any time
        component the client sent is removed and both ``start`` and ``end`` are
        forwarded as plain ISO date strings (``"2025-03-10"``).  The method is
        idempotent, so a round-tripped stored event keeps its values.
        """
        payload: dict[str, Any] = dict(data or {})
        if _as_bool(payload.get("all_day")):
            cls._apply_all_day_dates(payload)
        return payload

    @classmethod
    def _apply_all_day_dates(cls, payload: dict[str, Any]) -> None:
        """Reduce the start/end of an all-day payload to plain ISO dates (REQ-009).

        The start date is taken from ``start`` (or a date-only alias sent by the
        UI) and the end date from ``end``; a missing or earlier end date falls
        back to the start date, so a one-day all-day event ends on the date it
        starts.  Equal dates are valid, which is why the end-after-start rule is
        not applied to all-day events (REQ-003).
        """
        start_day = cls._coerce_date(
            payload.get("start")
            or payload.get("date")
            or payload.get("start_date")
            or payload.get("occurrence_date")
            or payload.get("end")
        )
        if start_day is None:
            return

        end_day = cls._coerce_date(payload.get("end"))
        if end_day is None or end_day < start_day:
            end_day = start_day

        payload["start"] = start_day.isoformat()
        payload["end"] = end_day.isoformat()

    @classmethod
    def _infer_timed_event(cls, payload: dict[str, Any]) -> None:
        """Treat an update that supplies explicit clock times as a timed event (REQ-003).

        When the Owner edits an all-day event and sends real start/end times,
        the event is no longer all-day, so the "End must be after start" rule
        (REQ-003) is applied to the submitted range.
        """
        if "all_day" in payload:
            return
        if "start" not in payload and "end" not in payload:
            return
        if _has_clock_time(payload.get("start")) or _has_clock_time(payload.get("end")):
            payload["all_day"] = False

    # ------------------------------------------------------------------
    # All-day handling (REQ-009)
    # ------------------------------------------------------------------
    @classmethod
    def _validate_event(cls, event: Event) -> None:
        """Validate *event* (REQ-002, REQ-003, REQ-010) and settle its limits (REQ-009).

        The domain checks the title first, so an empty title still wins over a
        bad time range (REQ-002).  For all-day events the covered dates are
        captured before the domain normalises the datetimes and then written
        back as plain ISO date strings, so no time of day is ever stored; the
        end-after-start rule is skipped for all-day events because equal dates
        are valid (REQ-009).  For timed events the rule is additionally applied
        to the raw range (REQ-003).
        """
        if bool(getattr(event, "all_day", False)):
            span = cls._all_day_span(event)
            event.validate()
            if span is not None:
                first_day, last_day = span
                event.start = _DateOnly(first_day.isoformat())
                event.end = _DateOnly(last_day.isoformat())
            return

        raw_start = getattr(event, "start", None)
        raw_end = getattr(event, "end", None)

        event.validate()

        if isinstance(raw_start, datetime) and isinstance(raw_end, datetime):
            if raw_end <= raw_start:
                raise ValidationError(END_AFTER_START_MESSAGE)

    @classmethod
    def _all_day_span(cls, event: Event) -> tuple[date, date] | None:
        """Return the ``(first day, last day)`` an all-day event covers (REQ-009)."""
        start_day = cls._coerce_date(getattr(event, "start", None))
        if start_day is None:
            return None
        end_day = cls._coerce_date(getattr(event, "end", None))
        if end_day is None or end_day < start_day:
            end_day = start_day
        return start_day, end_day

    @classmethod
    def _format_all_day_event(cls, event: Event) -> Event:
        """Expose an all-day event through plain ISO date limits (REQ-009).

        Stored values are already date-only strings, but an event loaded from
        the database carries datetimes at midnight; this keeps every response
        free of a start or end time.
        """
        if event is None or not getattr(event, "all_day", False):
            return event
        span = cls._all_day_span(event)
        if span is None:
            return event
        first_day, last_day = span
        event.start = _DateOnly(first_day.isoformat())
        event.end = _DateOnly(last_day.isoformat())
        return event

    @classmethod
    def _prepare_for_expansion(cls, event: Event) -> None:
        """Give an all-day event the full-day datetimes the expander expects (REQ-009).

        The stored limits of an all-day event are plain dates; for recurrence
        expansion they are widened to ``00:00:00`` of the first day until
        ``23:59:59`` of the last day so the occurrence falls on exactly the
        covered calendar dates and the end is strictly after the start.
        """
        if not getattr(event, "all_day", False):
            return
        span = cls._all_day_span(event)
        if span is None:
            return
        first_day, last_day = span
        event.start = datetime.combine(first_day, _MIDNIGHT)
        event.end = datetime.combine(last_day, _END_OF_DAY)

    @staticmethod
    def _hide_all_day_times(occurrence: Occurrence) -> None:
        """Drop the time of day of an all-day occurrence (REQ-009).

        An all-day event has a date but no start or end time, so its
        occurrences report ``None`` for both and the views render the title
        without a time label.
        """
        if getattr(occurrence, "all_day", False):
            occurrence.start = None
            occurrence.end = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _require_event(self, event_id: int) -> Event:
        """Load an event or raise :class:`NotFoundError` (REQ-004, REQ-005, REQ-014)."""
        identifier = self._coerce_int(event_id)
        event = self.repository.find_by_id(identifier) if identifier is not None else None
        if event is None:
            raise NotFoundError("Event not found")
        return event

    @classmethod
    def _normalise_scope(cls, scope: Any) -> str:
        """Map a scope value from the client to ``"single"`` or ``"series"`` (REQ-012).

        Raises:
            ValidationError: for a scope value the app does not know.
        """
        if scope is None:
            return "series"
        if scope is True or scope is False:
            raise ValidationError(f"Unknown scope: {scope!r}")
        if not isinstance(scope, str):
            raise ValidationError(f"Unknown scope: {scope!r}")
        value = "_".join(scope.strip().lower().replace("-", " ").split())
        if not value:
            return "series"
        if value in _SINGLE_SCOPE_VALUES:
            return "single"
        if value in _SERIES_SCOPE_VALUES:
            return "series"
        raise ValidationError(f"Unknown scope: {scope}")

    @classmethod
    def _resolve_occurrence_date(cls, value: Any, *, required: bool) -> date | None:
        """Parse the occurrence date a scope-aware write refers to (REQ-012).

        Raises:
            ValidationError: when the value is missing but required, or when it
                cannot be parsed as a date.
        """
        if value is None or (isinstance(value, str) and not value.strip()):
            if required:
                raise ValidationError("Occurrence date is required")
            return None
        parsed = cls._coerce_date(value)
        if parsed is None:
            raise ValidationError("Invalid occurrence date")
        return parsed

    @classmethod
    def _series_start_date(cls, event: Event) -> date:
        """Return the date of the series start, used when no occurrence date is sent."""
        start_day = cls._coerce_date(getattr(event, "start", None))
        return start_day or date.today()

    @classmethod
    def _isoformat(cls, value: Any) -> str | None:
        """Serialise a datetime, date or already-serialised limit value."""
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        text = str(value).strip()
        return text or None

    @staticmethod
    def _occurrence_sort_key(occurrence: Occurrence) -> tuple[Any, str, int]:
        """Order occurrences by start, then title, then series id (REQ-006).

        All-day occurrences have no time of day, so they sort first on their
        date; occurrences are never de-duplicated by their start value.
        """
        start = getattr(occurrence, "start", None)
        if isinstance(start, datetime):
            key_start = start
        else:
            day = (
                getattr(occurrence, "occurrence_date", None)
                or EventService._coerce_date(getattr(occurrence, "start", None))
                or date.min
            )
            if not isinstance(day, date):
                day = date.min
            key_start = datetime.combine(day, _MIDNIGHT)
        title = getattr(occurrence, "title", "") or ""
        event_id = getattr(occurrence, "event_id", 0) or 0
        return (key_start, title, event_id)

    @staticmethod
    def _coerce_date(value: Any) -> date | None:
        """Convert an ISO string / datetime / date into a :class:`date`."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return date.fromisoformat(text)
            except ValueError:
                try:
                    return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
                except ValueError:
                    return None
        return None

    @staticmethod
    def _coerce_int(value: Any) -> int | None:
        """Convert an id from JSON or a URL segment into an ``int``."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if value is None:
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None
