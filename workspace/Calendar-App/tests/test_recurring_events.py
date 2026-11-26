"""Acceptance tests for weekly recurring events (REQ-010, REQ-011, REQ-012).

These tests exercise the JSON REST API through the Flask test client:
creating weekly series limited by an end date or by a count, listing their
occurrences inside month and week ranges, and editing/deleting a single
occurrence or the whole series.
"""

from __future__ import annotations

from datetime import date, datetime
from email.utils import parsedate_to_datetime

import pytest


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------


def _as_date(value) -> date:
    """Coerce a JSON date value (ISO string, date or datetime) to ``date``."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)
    try:
        return date.fromisoformat(text[:10])
    except ValueError:  # pragma: no cover - defensive for RFC 822 rendering
        return parsedate_to_datetime(text).date()


def _occurrence_date(item: dict) -> date:
    """Return the date of one occurrence JSON object."""
    if "date" in item:
        return _as_date(item["date"])
    return _as_date(item["occurrence_date"])


def _fetch_occurrences(client, start: date, end: date) -> list[dict]:
    """GET /api/events for the inclusive range and return the raw occurrences."""
    response = client.get(
        "/api/events",
        query_string={"start": start.isoformat(), "end": end.isoformat()},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    payload = response.get_json()
    if isinstance(payload, dict):
        for key in ("events", "occurrences", "items"):
            if key in payload:
                payload = payload[key]
                break
    assert isinstance(payload, list), f"unexpected occurrence payload: {payload!r}"
    return payload


def _occurrence_dates(client, start: date, end: date) -> list[date]:
    """Return the sorted dates of all occurrences in the range."""
    return sorted(_occurrence_date(item) for item in _fetch_occurrences(client, start, end))


def _event_id(response) -> int:
    """Extract the id of a created event from the POST response."""
    assert response.status_code == 201, response.get_data(as_text=True)
    body = response.get_json()
    if isinstance(body, dict) and isinstance(body.get("event"), dict):
        body = body["event"]
    assert isinstance(body, dict), f"unexpected event payload: {body!r}"
    event_id = body.get("id")
    assert isinstance(event_id, int), f"event id missing from payload: {body!r}"
    return event_id


def _create_series(
    client,
    factory,
    *,
    title: str = "Team Sync",
    start: str = "2025-03-10T09:00:00",
    end: str = "2025-03-10T10:00:00",
    count: int = 3,
) -> int:
    """Create a weekly series limited by ``count`` and return its event id."""
    payload = factory(title=title, start=start, end=end, count=count)
    return _event_id(client.post("/api/events", json=payload))


# ---------------------------------------------------------------------------
# REQ-010 - creating a weekly recurring event
# ---------------------------------------------------------------------------


def test_weekly_series_until_end_date_has_five_occurrences(client, weekly_until_payload):
    """REQ-010: weekly repetition until 2025-04-07 yields exactly 5 occurrences."""
    payload = weekly_until_payload(
        title="Team Sync",
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        until_date="2025-04-07",
    )
    response = client.post("/api/events", json=payload)
    event_id = _event_id(response)
    assert isinstance(event_id, int)

    body = response.get_json()
    assert body["recurrence"]["frequency"] == "weekly"

    assert _occurrence_dates(client, date(2025, 3, 1), date(2025, 4, 30)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
        date(2025, 3, 31),
        date(2025, 4, 7),
    ]


def test_weekly_series_with_count_has_exactly_three_occurrences(client, weekly_count_payload):
    """REQ-010: weekly repetition with 3 occurrences yields three Mondays only."""
    payload = weekly_count_payload(
        title="Team Sync",
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        count=3,
    )
    response = client.post("/api/events", json=payload)
    _event_id(response)

    assert _occurrence_dates(client, date(2025, 3, 1), date(2025, 4, 30)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    ]


def test_weekly_series_occurrences_keep_the_start_weekday(client, weekly_until_payload):
    """REQ-010: every occurrence of the series falls on the start weekday (Monday)."""
    payload = weekly_until_payload(
        title="Team Sync",
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        until_date="2025-04-07",
    )
    _event_id(client.post("/api/events", json=payload))

    dates = _occurrence_dates(client, date(2025, 3, 1), date(2025, 4, 30))
    assert dates == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
        date(2025, 3, 31),
        date(2025, 4, 7),
    ]
    assert all(day.weekday() == 0 for day in dates)


# ---------------------------------------------------------------------------
# REQ-011 - rendering recurring occurrences in the month and week views
# ---------------------------------------------------------------------------


def test_month_view_shows_series_on_its_own_dates_only(
    client, weekly_count_payload, month_range
):
    """REQ-011: the March 2025 month view shows the title on 03-10, 03-17, 03-24 only."""
    _create_series(client, weekly_count_payload, count=3, title="Team Sync")

    start, end = month_range(2025, 3)
    occurrences = _fetch_occurrences(client, start, end)

    assert sorted(_occurrence_date(item) for item in occurrences) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    ]
    assert {item["title"] for item in occurrences} == {"Team Sync"}


def test_week_view_shows_the_occurrence_inside_that_week(
    client, weekly_count_payload, week_range
):
    """REQ-011: the week of 2025-03-17 contains exactly that one occurrence."""
    _create_series(client, weekly_count_payload, count=3, title="Team Sync")

    monday, sunday = week_range(date(2025, 3, 17))
    assert (monday, sunday) == (date(2025, 3, 17), date(2025, 3, 23))

    occurrences = _fetch_occurrences(client, monday, sunday)
    assert [_occurrence_date(item) for item in occurrences] == [date(2025, 3, 17)]
    assert occurrences[0]["title"] == "Team Sync"


def test_week_view_after_the_series_stays_empty(
    client, weekly_count_payload, week_range
):
    """REQ-011: the week of 2025-03-31 shows nothing once a 3-occurrence series ends."""
    _create_series(client, weekly_count_payload, count=3, title="Team Sync")

    monday, sunday = week_range(date(2025, 3, 31))
    assert (monday, sunday) == (date(2025, 3, 31), date(2025, 4, 6))

    assert _fetch_occurrences(client, monday, sunday) == []


# ---------------------------------------------------------------------------
# REQ-012 - edit or delete a single occurrence
# ---------------------------------------------------------------------------


def test_edit_single_occurrence_changes_only_that_date(client, weekly_count_payload):
    """REQ-012: editing the 2025-03-17 occurrence leaves 2025-03-10 untouched."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    update = {
        "title": "Team Sync (moved)",
        "start": "2025-03-17T09:00:00",
        "end": "2025-03-17T10:00:00",
        "all_day": False,
        "description": "",
    }
    response = client.put(
        f"/api/events/{event_id}",
        json=update,
        query_string={"scope": "occurrence", "occurrence_date": "2025-03-17"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)

    occurrences = _fetch_occurrences(client, date(2025, 3, 1), date(2025, 3, 31))
    by_date = {_occurrence_date(item): item["title"] for item in occurrences}
    assert by_date == {
        date(2025, 3, 10): "Team Sync",
        date(2025, 3, 17): "Team Sync (moved)",
    }


def test_delete_single_occurrence_removes_only_that_date(client, weekly_count_payload):
    """REQ-012: deleting the 2025-03-17 occurrence keeps the 2025-03-10 occurrence."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    response = client.delete(
        f"/api/events/{event_id}",
        query_string={"scope": "occurrence", "occurrence_date": "2025-03-17"},
    )
    assert response.status_code == 204

    assert _occurrence_dates(client, date(2025, 3, 1), date(2025, 3, 31)) == [
        date(2025, 3, 10)
    ]


# ---------------------------------------------------------------------------
# REQ-012 - edit or delete the whole series
# ---------------------------------------------------------------------------


def test_edit_series_scope_updates_all_occurrences(client, weekly_count_payload):
    """REQ-012: editing with scope "series" renames every occurrence."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    update = weekly_count_payload(
        title="Team Sync (rescheduled)",
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        count=2,
    )
    response = client.put(
        f"/api/events/{event_id}",
        json=update,
        query_string={"scope": "series"},
    )
    assert response.status_code == 200, response.get_data(as_text=True)

    occurrences = _fetch_occurrences(client, date(2025, 3, 1), date(2025, 3, 31))
    assert sorted(_occurrence_date(item) for item in occurrences) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
    ]
    assert {item["title"] for item in occurrences} == {"Team Sync (rescheduled)"}


def test_delete_series_scope_removes_all_occurrences(client, weekly_count_payload):
    """REQ-012: deleting with scope "series" removes every occurrence of the series."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    response = client.delete(
        f"/api/events/{event_id}",
        query_string={"scope": "series", "occurrence_date": "2025-03-10"},
    )
    assert response.status_code == 204

    assert _fetch_occurrences(client, date(2025, 3, 1), date(2025, 3, 31)) == []
    assert client.get(f"/api/events/{event_id}").status_code == 404


# ---------------------------------------------------------------------------
# REQ-012 - invalid scope / occurrence date
# ---------------------------------------------------------------------------


def test_put_with_unknown_scope_returns_400(client, weekly_count_payload):
    """REQ-012: an unknown edit scope is rejected with HTTP 400."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    update = {
        "title": "Team Sync (moved)",
        "start": "2025-03-17T09:00:00",
        "end": "2025-03-17T10:00:00",
        "all_day": False,
        "description": "",
    }
    response = client.put(
        f"/api/events/{event_id}",
        json=update,
        query_string={"scope": "fortnight", "occurrence_date": "2025-03-17"},
    )
    assert response.status_code == 400
    body = response.get_json()
    assert isinstance(body, dict)
    assert isinstance(body.get("error"), str)


def test_delete_with_unknown_scope_returns_400(client, weekly_count_payload):
    """REQ-012: an unknown delete scope is rejected with HTTP 400."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    response = client.delete(
        f"/api/events/{event_id}",
        query_string={"scope": "fortnight", "occurrence_date": "2025-03-17"},
    )
    assert response.status_code == 400
    body = response.get_json()
    assert isinstance(body, dict)
    assert isinstance(body.get("error"), str)


def test_put_occurrence_scope_with_invalid_occurrence_date_returns_400(
    client, weekly_count_payload
):
    """REQ-012: a malformed occurrence date is rejected with HTTP 400."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    update = {
        "title": "Team Sync (moved)",
        "start": "2025-03-17T09:00:00",
        "end": "2025-03-17T10:00:00",
        "all_day": False,
        "description": "",
    }
    response = client.put(
        f"/api/events/{event_id}",
        json=update,
        query_string={"scope": "occurrence", "occurrence_date": "next-monday"},
    )
    assert response.status_code == 400
    body = response.get_json()
    assert isinstance(body, dict)
    assert isinstance(body.get("error"), str)


def test_put_occurrence_scope_without_occurrence_date_returns_400(
    client, weekly_count_payload
):
    """REQ-012: occurrence scope without an occurrence date is rejected with HTTP 400."""
    event_id = _create_series(client, weekly_count_payload, count=2, title="Team Sync")

    update = {
        "title": "Team Sync (moved)",
        "start": "2025-03-17T09:00:00",
        "end": "2025-03-17T10:00:00",
        "all_day": False,
        "description": "",
    }
    response = client.put(
        f"/api/events/{event_id}",
        json=update,
        query_string={"scope": "occurrence"},
    )
    assert response.status_code == 400
    body = response.get_json()
    assert isinstance(body, dict)
    assert isinstance(body.get("error"), str)

    # Nothing changed: both occurrences are still present.
    assert _occurrence_dates(client, date(2025, 3, 1), date(2025, 3, 31)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
    ]
