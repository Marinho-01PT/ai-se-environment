"""Acceptance tests for creating events through the REST API.

Covers REQ-001 (create a one-off event), REQ-002 (invalid titles),
REQ-003 (invalid time range) and REQ-009 (all-day events).  Every test talks
to the public JSON API exposed by :class:`calendar_app.api.api_server.ApiServer`
through the Flask test client provided by ``tests/conftest.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

MARCH_START = "2025-03-01"
MARCH_END = "2025-03-31"

TITLE_REQUIRED = "Title is required"
TITLE_TOO_LONG = "Title must be at most 120 characters"
END_NOT_AFTER_START = "End must be after start"
DESCRIPTION_TOO_LONG = "Description must be at most 1000 characters"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _texts(value: Any):
    """Yield every string contained in a decoded JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


def _contains_message(body: Any, message: str) -> bool:
    """True if *message* appears in the decoded JSON error body."""
    return any(message in text for text in _texts(body))


def _items(body: Any) -> list[dict[str, Any]]:
    """Return the list of occurrences/events from a listing payload."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in ("occurrences", "events", "items", "results", "data"):
            value = body.get(key)
            if isinstance(value, list):
                return value
        for value in body.values():
            if isinstance(value, list):
                return value
    raise AssertionError(f"unexpected listing payload: {body!r}")


def _event_body(body: Any) -> dict[str, Any]:
    """Return the event object from a single-event payload."""
    if isinstance(body, dict):
        if "id" in body:
            return body
        for key in ("event", "data", "result"):
            value = body.get(key)
            if isinstance(value, dict) and "id" in value:
                return value
    raise AssertionError(f"unexpected event payload: {body!r}")


def _list_events(
    client: Any, start: str = MARCH_START, end: str = MARCH_END
) -> list[dict[str, Any]]:
    """GET /api/events for an inclusive date range and return the occurrences."""
    response = client.get(f"/api/events?start={start}&end={end}")
    assert response.status_code == 200, response.get_data(as_text=True)
    return _items(response.get_json())


def _has_no_time_of_day(value: str) -> bool:
    """True when an ISO string carries no meaningful time of day."""
    if "T" not in value:
        return True
    return value.split("T", 1)[1] in ("", "00:00:00")


# ---------------------------------------------------------------------------
# REQ-001 - create a one-off event
# ---------------------------------------------------------------------------


def test_creates_one_off_event_and_returns_it(client, one_off_payload):
    """REQ-001: a valid one-off event is created and returned by the API."""
    response = client.post("/api/events", json=one_off_payload())

    assert response.status_code == 201, response.get_data(as_text=True)
    event = _event_body(response.get_json())
    assert isinstance(event["id"], int)
    assert event["title"] == "Team Sync"
    assert event["start"].startswith("2025-03-10T10:00")
    assert event["end"].startswith("2025-03-10T11:00")
    assert event["all_day"] is False


def test_created_event_is_retrievable_by_id(client, one_off_payload, event_url):
    """REQ-001: the created event can be opened again through its id."""
    created = _event_body(
        client.post("/api/events", json=one_off_payload()).get_json()
    )

    response = client.get(event_url(created["id"]))

    assert response.status_code == 200, response.get_data(as_text=True)
    event = _event_body(response.get_json())
    assert event["id"] == created["id"]
    assert event["title"] == "Team Sync"
    assert event["start"].startswith("2025-03-10T10:00")
    assert event["end"].startswith("2025-03-10T11:00")


def test_created_event_appears_in_month_view_range(client, one_off_payload):
    """REQ-001: the event is listed for March 2025 on its start day."""
    assert client.post("/api/events", json=one_off_payload()).status_code == 201

    occurrences = _list_events(client, MARCH_START, MARCH_END)

    matching = [item for item in occurrences if item["title"] == "Team Sync"]
    assert len(matching) == 1
    assert matching[0]["date"] == "2025-03-10"
    assert matching[0]["all_day"] is False


def test_created_event_appears_in_week_view_range(client, one_off_payload):
    """REQ-001: the event is listed in the Monday-Sunday week of 2025-03-10."""
    assert client.post("/api/events", json=one_off_payload()).status_code == 201

    occurrences = _list_events(client, "2025-03-10", "2025-03-16")

    matching = [item for item in occurrences if item["title"] == "Team Sync"]
    assert len(matching) == 1
    assert matching[0]["date"] == "2025-03-10"


def test_created_event_is_not_listed_outside_its_range(client, one_off_payload):
    """REQ-001: the event is not listed for a range that does not contain it."""
    assert client.post("/api/events", json=one_off_payload()).status_code == 201

    occurrences = _list_events(client, "2025-04-01", "2025-04-30")

    assert [item for item in occurrences if item["title"] == "Team Sync"] == []


def test_description_defaults_to_empty_when_omitted(client):
    """REQ-001: the description is optional; the detail view shows it empty."""
    payload = {
        "title": "Team Sync",
        "start": "2025-03-10T10:00:00",
        "end": "2025-03-10T11:00:00",
    }

    response = client.post("/api/events", json=payload)

    assert response.status_code == 201, response.get_data(as_text=True)
    created = _event_body(response.get_json())
    assert created["description"] == ""

    detail = client.get(f"/api/events/{created['id']}")
    assert detail.status_code == 200
    assert _event_body(detail.get_json())["description"] == ""


def test_explicit_empty_description_is_accepted(client, one_off_payload):
    """REQ-001: saving with an empty description succeeds and stays empty."""
    response = client.post("/api/events", json=one_off_payload(description=""))

    assert response.status_code == 201, response.get_data(as_text=True)
    created = _event_body(response.get_json())
    assert created["description"] == ""

    detail = client.get(f"/api/events/{created['id']}")
    assert detail.status_code == 200
    assert _event_body(detail.get_json())["description"] == ""


def test_description_of_1000_characters_is_accepted(client, one_off_payload):
    """REQ-001: a description at the 1000 character limit is accepted."""
    description = "d" * 1000

    response = client.post("/api/events", json=one_off_payload(description=description))

    assert response.status_code == 201, response.get_data(as_text=True)
    assert _event_body(response.get_json())["description"] == description


# ---------------------------------------------------------------------------
# REQ-002 - invalid titles
# ---------------------------------------------------------------------------


def test_rejects_empty_title(client, one_off_payload):
    """REQ-002: an empty title is rejected with 'Title is required'."""
    response = client.post("/api/events", json=one_off_payload(title=""))

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), TITLE_REQUIRED)
    assert _list_events(client) == []


def test_rejects_title_of_121_characters(client, one_off_payload):
    """REQ-002: a title longer than 120 characters is rejected."""
    response = client.post("/api/events", json=one_off_payload(title="a" * 121))

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), TITLE_TOO_LONG)
    assert _list_events(client) == []


def test_accepts_title_of_120_characters(client, one_off_payload):
    """REQ-002: a title of exactly 120 characters is accepted."""
    title = "a" * 120

    response = client.post("/api/events", json=one_off_payload(title=title))

    assert response.status_code == 201, response.get_data(as_text=True)
    assert _event_body(response.get_json())["title"] == title


def test_rejects_all_day_event_with_empty_title(client, all_day_payload):
    """REQ-002: the title rule also applies to all-day events."""
    response = client.post("/api/events", json=all_day_payload(title=""))

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), TITLE_REQUIRED)
    assert _list_events(client) == []


# ---------------------------------------------------------------------------
# REQ-003 - invalid time ranges
# ---------------------------------------------------------------------------


def test_rejects_end_before_start(client, one_off_payload):
    """REQ-003: an end before the start is rejected with 'End must be after start'."""
    response = client.post(
        "/api/events",
        json=one_off_payload(
            start="2025-03-10T11:00:00", end="2025-03-10T10:00:00"
        ),
    )

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), END_NOT_AFTER_START)
    assert _list_events(client) == []


def test_rejects_end_equal_to_start(client, one_off_payload):
    """REQ-003: an end equal to the start is rejected as well."""
    response = client.post(
        "/api/events",
        json=one_off_payload(
            start="2025-03-10T10:00:00", end="2025-03-10T10:00:00"
        ),
    )

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), END_NOT_AFTER_START)
    assert _list_events(client) == []


def test_accepts_event_spanning_several_days(client, one_off_payload):
    """REQ-003: an end later than the start on a later day is accepted."""
    response = client.post(
        "/api/events",
        json=one_off_payload(
            start="2025-03-10T22:00:00", end="2025-03-12T02:00:00"
        ),
    )

    assert response.status_code == 201, response.get_data(as_text=True)
    event = _event_body(response.get_json())
    assert event["start"].startswith("2025-03-10T22:00")
    assert event["end"].startswith("2025-03-12T02:00")


# ---------------------------------------------------------------------------
# REQ-009 - all-day events
# ---------------------------------------------------------------------------


def test_creates_all_day_event_without_start_or_end_time(client, all_day_payload):
    """REQ-009: an all-day event stores a date and no start/end time."""
    response = client.post("/api/events", json=all_day_payload())

    assert response.status_code == 201, response.get_data(as_text=True)
    event = _event_body(response.get_json())
    assert event["title"] == "Holiday"
    assert event["all_day"] is True
    assert event["start"].startswith("2025-03-10")
    assert event["end"].startswith("2025-03-10")
    assert _has_no_time_of_day(event["start"])
    assert _has_no_time_of_day(event["end"])


def test_all_day_occurrence_is_listed_without_time_label(client, all_day_payload):
    """REQ-009: the occurrence for 2025-03-10 is all-day and carries no times."""
    assert client.post("/api/events", json=all_day_payload()).status_code == 201

    occurrences = _list_events(client, "2025-03-10", "2025-03-10")

    matching = [item for item in occurrences if item["title"] == "Holiday"]
    assert len(matching) == 1
    occurrence = matching[0]
    assert occurrence["date"] == "2025-03-10"
    assert occurrence["all_day"] is True
    assert occurrence.get("start") is None
    assert occurrence.get("end") is None


def test_all_day_event_detail_view_keeps_all_day_flag(client, all_day_payload):
    """REQ-009: reopening the all-day event keeps the all-day flag."""
    created = _event_body(
        client.post("/api/events", json=all_day_payload()).get_json()
    )

    detail = client.get(f"/api/events/{created['id']}")

    assert detail.status_code == 200, detail.get_data(as_text=True)
    event = _event_body(detail.get_json())
    assert event["all_day"] is True
    assert event["start"].startswith("2025-03-10")


# ---------------------------------------------------------------------------
# Description length (REQ-001 field constraints)
# ---------------------------------------------------------------------------


def test_rejects_description_longer_than_1000_characters(client, one_off_payload):
    """REQ-001: a description longer than 1000 characters is rejected."""
    response = client.post(
        "/api/events", json=one_off_payload(description="d" * 1001)
    )

    assert response.status_code == 400
    assert _contains_message(response.get_json(silent=True), DESCRIPTION_TOO_LONG)
    assert _list_events(client) == []
