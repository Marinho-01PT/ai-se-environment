"""HTTP acceptance tests for editing and deleting events.

Covers REQ-004 (edit an existing event), REQ-005 (delete after confirmation),
REQ-002 / REQ-003 (invalid updates are rejected and change nothing) and
REQ-015 (changes and deletions survive an application restart).
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json(response: Any) -> Any:
    data = response.get_json(silent=True)
    assert data is not None, f"expected a JSON body, got {response.data!r}"
    return data


def _event_body(response: Any) -> dict[str, Any]:
    """Return the event dict from a single-event response."""
    data = _json(response)
    if isinstance(data, dict) and isinstance(data.get("event"), dict):
        return data["event"]
    assert isinstance(data, dict), f"expected an event object, got {data!r}"
    return data


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _assert_error_message(response: Any, expected: str) -> None:
    messages = list(_strings(_json(response)))
    assert expected in messages, f"expected {expected!r} in {messages!r}"


def _occurrence_list(response: Any) -> list[dict[str, Any]]:
    data = _json(response)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("events", "occurrences", "items", "results", "data"):
            if isinstance(data.get(key), list):
                return data[key]
    raise AssertionError(f"expected a list of occurrences, got {data!r}")


def _titles(occurrences: list[dict[str, Any]]) -> list[str]:
    return [occ.get("title") for occ in occurrences if isinstance(occ, dict)]


def _occurrence_date(occurrence: dict[str, Any]) -> str | None:
    for key in ("date", "occurrence_date", "start"):
        value = occurrence.get(key)
        if isinstance(value, str):
            return value[:10]
    return None


def _create(client: Any, payload: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/api/events", json=payload)
    assert response.status_code in (200, 201), response.data
    return _event_body(response)


def _list_range(client: Any, start: date, end: date) -> list[dict[str, Any]]:
    response = client.get(
        "/api/events",
        query_string={"start": start.isoformat(), "end": end.isoformat()},
    )
    assert response.status_code == 200, response.data
    return _occurrence_list(response)


def _put_payload(
    title: str,
    start: str,
    end: str,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": title,
        "start": start,
        "end": end,
        "all_day": False,
        "description": "",
        "recurrence": None,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# REQ-004 - editing an existing event
# ---------------------------------------------------------------------------


def test_put_event_changes_title_and_month_listing(client, event_url):
    """REQ-004: a renamed event shows its new title and the old title is gone."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync v2", "2025-03-10T10:00:00", "2025-03-10T11:00:00"
        ),
    )
    assert response.status_code == 200, response.data
    assert _event_body(response)["title"] == "Team Sync v2"

    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    titles = _titles(occurrences)
    assert "Team Sync v2" in titles
    assert "Team Sync" not in titles

    same_day = [
        occ for occ in occurrences if _occurrence_date(occ) == "2025-03-10"
    ]
    assert [occ["title"] for occ in same_day] == ["Team Sync v2"]


def test_put_event_changes_start_and_end(client, event_url):
    """REQ-004: the start and end date-times of an event can be changed."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync", "2025-03-11T14:00:00", "2025-03-11T15:30:00"
        ),
    )
    assert response.status_code == 200, response.data

    stored = _event_body(client.get(event_url(event_id)))
    assert stored["start"].startswith("2025-03-11T14:00")
    assert stored["end"].startswith("2025-03-11T15:30")

    assert _titles(_list_range(client, date(2025, 3, 10), date(2025, 3, 10))) == []
    moved = _list_range(client, date(2025, 3, 11), date(2025, 3, 11))
    assert _titles(moved) == ["Team Sync"]


def test_put_event_changes_all_day_flag(client, event_url):
    """REQ-004: a timed event can be turned into an all-day event."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync", "2025-03-11", "2025-03-11", all_day=True
        ),
    )
    assert response.status_code == 200, response.data
    stored = _event_body(client.get(event_url(event_id)))
    assert stored["all_day"] is True
    assert stored["start"].startswith("2025-03-11")

    occurrences = _list_range(client, date(2025, 3, 11), date(2025, 3, 11))
    assert _titles(occurrences) == ["Team Sync"]
    assert occurrences[0]["all_day"] is True


def test_put_event_changes_description(client, event_url):
    """REQ-004: the description of an event can be changed."""
    created = _create(
        client,
        _put_payload(
            "Team Sync",
            "2025-03-10T10:00:00",
            "2025-03-10T11:00:00",
            description="old agenda",
        ),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync",
            "2025-03-10T10:00:00",
            "2025-03-10T11:00:00",
            description="new agenda",
        ),
    )
    assert response.status_code == 200, response.data
    stored = _event_body(client.get(event_url(event_id)))
    assert stored["description"] == "new agenda"


def test_put_event_adds_weekly_recurrence(client, event_url, weekly_until_payload):
    """REQ-004: recurrence can be added to an existing event."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T09:00:00", "2025-03-10T10:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync",
            "2025-03-10T09:00:00",
            "2025-03-10T10:00:00",
            recurrence={"frequency": "weekly", "until_date": "2025-04-07"},
        ),
    )
    assert response.status_code == 200, response.data
    stored = _event_body(client.get(event_url(event_id)))
    assert stored["recurrence"] is not None
    assert stored["recurrence"]["frequency"] == "weekly"

    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    assert _titles(occurrences) == ["Team Sync"] * 4
    assert sorted(
        _occurrence_date(occ) for occ in occurrences
    ) == ["2025-03-10", "2025-03-17", "2025-03-24", "2025-03-31"]


def test_put_event_removes_weekly_recurrence(
    client, event_url, weekly_until_payload
):
    """REQ-004: recurrence can be removed from an existing series."""
    created = _create(
        client,
        weekly_until_payload(
            title="Team Sync",
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            until_date="2025-03-31",
        ),
    )
    event_id = created["id"]
    assert len(_list_range(client, date(2025, 3, 1), date(2025, 3, 31))) == 4

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync", "2025-03-10T09:00:00", "2025-03-10T10:00:00"
        ),
    )
    assert response.status_code == 200, response.data
    stored = _event_body(client.get(event_url(event_id)))
    assert stored["recurrence"] is None

    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    assert len(occurrences) == 1
    assert _occurrence_date(occurrences[0]) == "2025-03-10"


# ---------------------------------------------------------------------------
# REQ-002 / REQ-003 - invalid updates are rejected and change nothing
# ---------------------------------------------------------------------------


def test_put_event_rejects_empty_title(client, event_url):
    """REQ-002: an update with an empty title is rejected and stores nothing."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "", "2025-03-10T10:00:00", "2025-03-10T11:00:00"
        ),
    )
    assert response.status_code == 400, response.data
    _assert_error_message(response, "Title is required")

    stored = _event_body(client.get(event_url(event_id)))
    assert stored["title"] == "Team Sync"
    assert _titles(_list_range(client, date(2025, 3, 1), date(2025, 3, 31))) == [
        "Team Sync"
    ]


def test_put_event_rejects_title_longer_than_120_characters(client, event_url):
    """REQ-002: an update with a 121 character title is rejected."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "x" * 121, "2025-03-10T10:00:00", "2025-03-10T11:00:00"
        ),
    )
    assert response.status_code == 400, response.data
    _assert_error_message(response, "Title must be at most 120 characters")

    stored = _event_body(client.get(event_url(event_id)))
    assert stored["title"] == "Team Sync"


def test_put_event_accepts_title_of_exactly_120_characters(client, event_url):
    """REQ-002: a title of exactly 120 characters is accepted."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]
    title = "x" * 120

    response = client.put(
        event_url(event_id),
        json=_put_payload(title, "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    assert response.status_code == 200, response.data
    assert _event_body(response)["title"] == title


def test_put_event_rejects_end_before_start(client, event_url):
    """REQ-003: an update whose end is before its start is rejected."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync", "2025-03-10T11:00:00", "2025-03-10T10:00:00"
        ),
    )
    assert response.status_code == 400, response.data
    _assert_error_message(response, "End must be after start")

    stored = _event_body(client.get(event_url(event_id)))
    assert stored["start"].startswith("2025-03-10T10:00")
    assert stored["end"].startswith("2025-03-10T11:00")


def test_put_event_rejects_end_equal_to_start(client, event_url):
    """REQ-003: an update whose end equals its start is rejected."""
    created = _create(
        client,
        _put_payload(
            "Team Sync",
            "2025-03-10T10:00:00",
            "2025-03-10T11:00:00",
            all_day=False,
        ),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync",
            "2025-03-10T10:00:00",
            "2025-03-10T10:00:00",
            all_day=False,
        ),
    )
    assert response.status_code == 400, response.data
    _assert_error_message(response, "End must be after start")

    stored = _event_body(client.get(event_url(event_id)))
    assert stored["all_day"] is False
    assert stored["start"].startswith("2025-03-10T10:00")
    assert stored["end"].startswith("2025-03-10T11:00")

    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    assert _titles(occurrences) == ["Team Sync"]


# ---------------------------------------------------------------------------
# REQ-005 - deleting an event
# ---------------------------------------------------------------------------


def test_delete_event_removes_it_from_the_api(client, event_url):
    """REQ-005: after the confirmed delete call the event is gone."""
    created = _create(
        client,
        _put_payload("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"),
    )
    event_id = created["id"]

    response = client.delete(event_url(event_id))
    assert response.status_code in (200, 204), response.data

    assert client.get(event_url(event_id)).status_code == 404
    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    assert "Lunch" not in _titles(occurrences)


def test_delete_unknown_event_returns_404(client):
    """REQ-005: deleting an event that does not exist returns 404."""
    response = client.delete("/api/events/424242")
    assert response.status_code == 404, response.data


def test_delete_event_twice_returns_404_the_second_time(client, event_url):
    """REQ-005: deletion is permanent, a second delete finds nothing."""
    created = _create(
        client,
        _put_payload("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"),
    )
    event_id = created["id"]

    first = client.delete(event_url(event_id))
    assert first.status_code in (200, 204), first.data

    second = client.delete(event_url(event_id))
    assert second.status_code == 404, second.data


def test_delete_weekly_series_removes_all_occurrences(
    client, event_url, weekly_until_payload
):
    """REQ-005: deleting a series removes every occurrence of it."""
    created = _create(
        client,
        weekly_until_payload(
            title="Standup",
            start="2025-03-10T09:00:00",
            end="2025-03-10T09:15:00",
            until_date="2025-03-31",
        ),
    )
    event_id = created["id"]
    assert len(_list_range(client, date(2025, 3, 1), date(2025, 3, 31))) == 4

    response = client.delete(event_url(event_id))
    assert response.status_code in (200, 204), response.data

    assert client.get(event_url(event_id)).status_code == 404
    assert _list_range(client, date(2025, 3, 1), date(2025, 3, 31)) == []


def test_cancelled_delete_request_leaves_the_event_in_place(client, event_url):
    """REQ-005: without a confirmed DELETE call the event is still listed."""
    created = _create(
        client,
        _put_payload("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"),
    )
    event_id = created["id"]

    # The user cancels the confirmation prompt, so no DELETE request is sent.
    stored = client.get(event_url(event_id))
    assert stored.status_code == 200, stored.data
    assert _event_body(stored)["title"] == "Lunch"

    occurrences = _list_range(client, date(2025, 3, 1), date(2025, 3, 31))
    assert "Lunch" in _titles(occurrences)


# ---------------------------------------------------------------------------
# REQ-015 - edits and deletions survive a restart
# ---------------------------------------------------------------------------


def test_edited_title_survives_app_restart(client, event_url, restart_app):
    """REQ-015: a renamed event keeps its new title after a backend restart."""
    created = _create(
        client,
        _put_payload("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"),
    )
    event_id = created["id"]

    response = client.put(
        event_url(event_id),
        json=_put_payload(
            "Team Sync v2", "2025-03-10T10:00:00", "2025-03-10T11:00:00"
        ),
    )
    assert response.status_code == 200, response.data

    restarted = restart_app().test_client()
    stored = restarted.get(event_url(event_id))
    assert stored.status_code == 200, stored.data
    body = _event_body(stored)
    assert body["title"] == "Team Sync v2"
    assert body["start"].startswith("2025-03-10T10:00")
    assert body["end"].startswith("2025-03-10T11:00")

    restarted_titles = _titles(
        _list_range(restarted, date(2025, 3, 1), date(2025, 3, 31))
    )
    assert "Team Sync v2" in restarted_titles
    assert "Team Sync" not in restarted_titles


def test_deleted_event_stays_deleted_after_app_restart(client, event_url, restart_app):
    """REQ-015: a deleted event does not come back after a backend restart."""
    created = _create(
        client,
        _put_payload("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"),
    )
    event_id = created["id"]

    response = client.delete(event_url(event_id))
    assert response.status_code in (200, 204), response.data

    restarted = restart_app().test_client()
    assert restarted.get(event_url(event_id)).status_code == 404
    assert "Lunch" not in _titles(
        _list_range(restarted, date(2025, 3, 1), date(2025, 3, 31))
    )
