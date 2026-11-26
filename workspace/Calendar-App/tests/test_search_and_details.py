"""Acceptance tests for REQ-013 (search events by title) and REQ-014 (event details).

Every test drives the public JSON REST API through the Flask test client and
inspects the returned JSON payloads.  The tests never rely on the frontend or
on the current time: all event dates are fixed values taken from the
acceptance criteria.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?)?")

#: Keys under which a search response may wrap its result list.
_RESULT_KEYS = ("results", "events", "items", "matches", "data")

#: Keys under which an event payload may expose its (start) date/time.
_START_KEYS = ("start", "start_datetime", "start_at", "startDate", "date")

#: Keys under which an error payload may expose its message.
_ERROR_KEYS = ("error", "message", "detail")


def _create_event(client: Any, payload: dict[str, Any]) -> int:
    """POST *payload* to /api/events and return the new event id."""
    response = client.post("/api/events", json=payload)
    assert response.status_code == 201, response.get_data(as_text=True)
    body = response.get_json()
    if isinstance(body, dict):
        if isinstance(body.get("id"), int):
            return body["id"]
        for key in ("event", "data", "result"):
            nested = body.get(key)
            if isinstance(nested, dict) and isinstance(nested.get("id"), int):
                return nested["id"]
    raise AssertionError(f"create response did not contain an event id: {body!r}")


def _as_result_list(payload: Any) -> list[dict[str, Any]]:
    """Normalise a search response body into a list of event dictionaries."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in _RESULT_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise AssertionError(f"unexpected search payload: {payload!r}")


def _search(client: Any, query: str) -> list[dict[str, Any]]:
    """Run a title search and return the normalised result list."""
    response = client.get("/api/search", query_string={"q": query})
    assert response.status_code == 200, response.get_data(as_text=True)
    return _as_result_list(response.get_json())


def _first_iso(item: dict[str, Any]) -> str:
    """Return the first ISO date/date-time string found in *item*."""
    for key in _START_KEYS:
        value = item.get(key)
        if isinstance(value, str) and _ISO_RE.match(value):
            return value
    match = _ISO_RE.search(json.dumps(item))
    if match is not None:
        return match.group(0)
    raise AssertionError(f"no ISO date/time found in event payload: {item!r}")


def _error_text(payload: Any) -> str:
    """Return the textual error message of an error payload."""
    if isinstance(payload, dict):
        for key in _ERROR_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# REQ-013 - search events by title
# ---------------------------------------------------------------------------


def test_search_lists_only_the_matching_event_with_date_and_time(
    client, one_off_payload
):
    """REQ-013: searching 'team' lists exactly 'Team Sync' with date and time."""
    _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )
    _create_event(
        client,
        one_off_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        ),
    )

    results = _search(client, "team")

    assert len(results) == 1
    match = results[0]
    assert match["title"] == "Team Sync"
    rendered = json.dumps(match)
    assert "2025-03-10" in rendered
    assert "10:00" in rendered


def test_search_is_case_insensitive(client, one_off_payload):
    """REQ-013: an upper-case query still matches a mixed-case title."""
    _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )
    _create_event(
        client,
        one_off_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        ),
    )

    results = _search(client, "TEAM")

    assert [item["title"] for item in results] == ["Team Sync"]


def test_search_matches_a_title_substring_not_only_a_prefix(
    client, one_off_payload
):
    """REQ-013: the query is matched anywhere inside the title."""
    _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )

    results = _search(client, "sync")

    assert [item["title"] for item in results] == ["Team Sync"]


def test_search_without_matches_returns_empty_list(client, one_off_payload):
    """REQ-013: a query matching nothing yields an empty result list."""
    _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )
    _create_event(
        client,
        one_off_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        ),
    )

    results = _search(client, "zzz")

    assert results == []


def test_search_results_are_ordered_by_start_ascending(client, one_off_payload):
    """REQ-013: several matches are listed with the earliest start first."""
    _create_event(
        client,
        one_off_payload(
            title="Meeting Notes",
            start="2025-03-12T09:00:00",
            end="2025-03-12T10:00:00",
        ),
    )
    _create_event(
        client,
        one_off_payload(
            title="Meeting Plan",
            start="2025-03-10T08:00:00",
            end="2025-03-10T09:00:00",
        ),
    )

    results = _search(client, "meeting")

    assert [item["title"] for item in results] == ["Meeting Plan", "Meeting Notes"]
    starts = [_first_iso(item) for item in results]
    assert starts[0].startswith("2025-03-10")
    assert starts[1].startswith("2025-03-12")


def test_search_does_not_match_the_event_description(client, one_off_payload):
    """REQ-013: search covers the title only and ignores descriptions."""
    _create_event(
        client,
        one_off_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
            description="team lunch planning",
        ),
    )

    assert _search(client, "team") == []
    assert [item["title"] for item in _search(client, "lunch")] == ["Lunch"]


# ---------------------------------------------------------------------------
# REQ-014 - show event details
# ---------------------------------------------------------------------------


def test_event_details_show_title_date_times_and_description(
    client, event_url, one_off_payload
):
    """REQ-014: the detail payload carries title, date, 10:00-11:00 and description."""
    event_id = _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
            description="Weekly planning",
        ),
    )

    response = client.get(event_url(event_id))

    assert response.status_code == 200
    detail = response.get_json()
    assert isinstance(detail, dict)
    assert detail["title"] == "Team Sync"
    assert detail["description"] == "Weekly planning"
    rendered = json.dumps(detail)
    assert "2025-03-10" in rendered
    assert "10:00" in rendered
    assert "11:00" in rendered


def test_timed_event_details_are_not_marked_all_day(
    client, event_url, one_off_payload
):
    """REQ-014: a timed event's detail view is not flagged as all day."""
    event_id = _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )

    detail = client.get(event_url(event_id)).get_json()

    assert not detail.get("all_day")


def test_all_day_event_details_show_the_all_day_flag(
    client, event_url, all_day_payload
):
    """REQ-014: an all-day event's detail view shows its date and the all-day flag."""
    event_id = _create_event(
        client, all_day_payload(title="Holiday", day="2025-03-10")
    )

    response = client.get(event_url(event_id))

    assert response.status_code == 200
    detail = response.get_json()
    assert detail["title"] == "Holiday"
    assert detail.get("all_day")
    assert "2025-03-10" in json.dumps(detail)


def test_one_off_event_details_have_no_recurrence_rule(
    client, event_url, one_off_payload
):
    """REQ-014: a one-off event's detail view shows no recurrence rule."""
    event_id = _create_event(
        client,
        one_off_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )

    detail = client.get(event_url(event_id)).get_json()

    assert not detail.get("recurrence")


def test_recurring_event_details_include_the_recurrence_rule(
    client, event_url, weekly_until_payload
):
    """REQ-014: a weekly series' detail view shows its recurrence rule."""
    event_id = _create_event(
        client,
        weekly_until_payload(
            title="Team Sync",
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            until_date="2025-04-07",
        ),
    )

    response = client.get(event_url(event_id))

    assert response.status_code == 200
    detail = response.get_json()
    rule = detail.get("recurrence")
    assert isinstance(rule, dict), detail
    assert rule.get("frequency") == "weekly"
    assert "2025-04-07" in json.dumps(rule)


def test_details_of_an_unknown_event_return_404_json(client, event_url):
    """REQ-014: requesting details of a missing event returns a 404 JSON error."""
    response = client.get(event_url(9999))

    assert response.status_code == 404
    assert response.mimetype == "application/json"
    payload = response.get_json()
    assert isinstance(payload, dict)
    assert payload
    assert _error_text(payload)
