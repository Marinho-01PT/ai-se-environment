"""Unit tests for the Flask front end :class:`calendar_app.api.api_server.ApiServer`.

The tests cover three areas:

* the mapping of domain errors onto HTTP responses (validation -> 400 JSON,
  unknown events -> 404 JSON),
* the parsing of request parameters (dates, scopes, occurrence dates),
* the thin wrappers that delegate to the event service.

Every test is independent and uses fixed dates in March 2025.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from calendar_app.api.api_server import ApiServer
from calendar_app.domain.errors import ValidationError


TITLE_REQUIRED = "Title is required"
TITLE_TOO_LONG = "Title must be at most 120 characters"
END_AFTER_START = "End must be after start"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _client(server: ApiServer) -> Any:
    """Return a Flask test client for *server*."""
    application = getattr(server, "app", None)
    if application is None:  # pragma: no cover - defensive, app is normally built
        application = server._build_app()
    application.config.update(TESTING=True)
    return application.test_client()


def _message(payload: Any) -> str:
    """Extract the user-facing message from an error payload."""
    if isinstance(payload, str):
        return payload
    assert isinstance(payload, dict), f"unexpected error payload: {payload!r}"
    for key in ("error", "message", "detail", "reason"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    for value in payload.values():
        if isinstance(value, str):
            return value
    raise AssertionError(f"no message found in error payload: {payload!r}")


def _event_id(payload: dict[str, Any]) -> int:
    """Return the identifier of a serialised event."""
    for key in ("id", "event_id"):
        if key in payload:
            return payload[key]
    raise AssertionError(f"serialised event has no id: {payload!r}")


def _timed(
    title: str = "Team Sync",
    start: str = "2025-03-10T10:00:00",
    end: str = "2025-03-10T11:00:00",
    *,
    all_day: bool = False,
    description: str = "",
    recurrence: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a JSON event payload."""
    payload: dict[str, Any] = {
        "title": title,
        "start": start,
        "end": end,
        "all_day": all_day,
        "description": description,
        "recurrence": recurrence,
    }
    payload.update(overrides)
    return payload


def _create(client: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Create an event over HTTP and return the serialised result."""
    response = client.post("/api/events", json=payload)
    assert response.status_code in (200, 201), response.get_data(as_text=True)
    return response.get_json()


# ---------------------------------------------------------------------------
# Fake event service used by the wrapper tests
# ---------------------------------------------------------------------------


class _FakeEvent:
    """Minimal stand-in for a domain ``Event`` with ``to_dict``."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class _RecordingEventService:
    """Event service double that records every call it receives."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.event = _FakeEvent({"id": 5, "title": "Team Sync"})
        self.occurrences: list[Any] = ["occurrence-1"]
        self.events: list[Any] = [_FakeEvent({"id": 6, "title": "Lunch"})]

    def create_event(self, data: Any) -> _FakeEvent:
        self.calls.append(("create_event", {"data": data}))
        return self.event

    def update_event(
        self,
        event_id: int,
        data: Any,
        scope: str = "series",
        occurrence_date: Any = None,
    ) -> _FakeEvent:
        self.calls.append(
            (
                "update_event",
                {
                    "event_id": event_id,
                    "data": data,
                    "scope": scope,
                    "occurrence_date": occurrence_date,
                },
            )
        )
        return self.event

    def delete_event(
        self,
        event_id: int,
        scope: str = "series",
        occurrence_date: Any = None,
    ) -> None:
        self.calls.append(
            (
                "delete_event",
                {
                    "event_id": event_id,
                    "scope": scope,
                    "occurrence_date": occurrence_date,
                },
            )
        )

    def get_event(self, event_id: int) -> _FakeEvent:
        self.calls.append(("get_event", {"event_id": event_id}))
        return self.event

    def list_occurrences(self, range_start: Any, range_end: Any) -> list[Any]:
        self.calls.append(
            (
                "list_occurrences",
                {"range_start": range_start, "range_end": range_end},
            )
        )
        return self.occurrences

    def search_events(self, query: Any) -> list[Any]:
        self.calls.append(("search_events", {"query": query}))
        return self.events


# ---------------------------------------------------------------------------
# REQ-002 - title validation is mapped to HTTP 400 with the user message
# ---------------------------------------------------------------------------


def test_post_event_with_empty_title_returns_400_and_required_message(
    api_server: ApiServer,
) -> None:
    """REQ-002: an empty title is rejected with "Title is required"."""
    client = _client(api_server)
    response = client.post("/api/events", json=_timed(title=""))

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")
    assert _message(response.get_json()) == TITLE_REQUIRED


def test_post_event_with_121_character_title_returns_400(
    api_server: ApiServer,
) -> None:
    """REQ-002: a title of 121 characters is rejected with the length message."""
    client = _client(api_server)
    response = client.post("/api/events", json=_timed(title="x" * 121))

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")
    assert _message(response.get_json()) == TITLE_TOO_LONG


def test_post_event_accepts_title_of_exactly_120_characters(
    api_server: ApiServer,
) -> None:
    """REQ-002: a title of exactly 120 characters is accepted."""
    client = _client(api_server)
    title = "y" * 120
    response = client.post("/api/events", json=_timed(title=title))

    assert response.status_code == 201
    assert response.get_json()["title"] == title


def test_post_event_with_missing_title_returns_400(
    api_server: ApiServer,
) -> None:
    """REQ-002: an absent title is treated like an empty one."""
    client = _client(api_server)
    payload = _timed()
    payload.pop("title")
    response = client.post("/api/events", json=payload)

    assert response.status_code == 400
    assert _message(response.get_json()) == TITLE_REQUIRED


def test_rejected_event_is_not_stored(api_server: ApiServer) -> None:
    """REQ-002: no event is stored when title validation fails."""
    client = _client(api_server)

    assert client.post("/api/events", json=_timed(title="")).status_code == 400
    assert client.post("/api/events", json=_timed(title="z" * 121)).status_code == 400

    occurrences = api_server.get_events(date(2025, 3, 1), date(2025, 3, 31))
    assert occurrences == []


def test_put_event_with_empty_title_returns_400_and_keeps_original(
    api_server: ApiServer,
) -> None:
    """REQ-002: an update with an empty title is rejected and changes nothing."""
    client = _client(api_server)
    created = _create(client, _timed(title="Team Sync", description="Weekly planning"))
    event_id = _event_id(created)

    response = client.put(f"/api/events/{event_id}", json=_timed(title=""))

    assert response.status_code == 400
    assert _message(response.get_json()) == TITLE_REQUIRED
    assert client.get(f"/api/events/{event_id}").get_json()["title"] == "Team Sync"


# ---------------------------------------------------------------------------
# REQ-003 - time-range validation is mapped to HTTP 400
# ---------------------------------------------------------------------------


def test_post_event_with_end_before_start_returns_400(
    api_server: ApiServer,
) -> None:
    """REQ-003: end before start is rejected with "End must be after start"."""
    client = _client(api_server)
    response = client.post(
        "/api/events",
        json=_timed(start="2025-03-10T11:00:00", end="2025-03-10T10:00:00"),
    )

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")
    assert _message(response.get_json()) == END_AFTER_START


def test_post_event_with_equal_start_and_end_returns_400(
    api_server: ApiServer,
) -> None:
    """REQ-003: end equal to start is rejected with "End must be after start"."""
    client = _client(api_server)
    response = client.post(
        "/api/events",
        json=_timed(start="2025-03-10T10:00:00", end="2025-03-10T10:00:00"),
    )

    assert response.status_code == 400
    assert _message(response.get_json()) == END_AFTER_START


def test_invalid_time_range_event_is_not_stored(api_server: ApiServer) -> None:
    """REQ-003: no event is stored when the time range is invalid."""
    client = _client(api_server)

    response = client.post(
        "/api/events",
        json=_timed(start="2025-03-10T10:00:00", end="2025-03-10T09:00:00"),
    )
    assert response.status_code == 400
    assert api_server.get_events(date(2025, 3, 1), date(2025, 3, 31)) == []


# ---------------------------------------------------------------------------
# REQ-011 / REQ-017 - JSON success responses and the event list endpoint
# ---------------------------------------------------------------------------


def test_post_event_returns_201_with_json_body(api_server: ApiServer) -> None:
    """REQ-011: a valid event is created and returned as JSON with HTTP 201."""
    client = _client(api_server)

    response = client.post("/api/events", json=_timed(title="Team Sync"))

    assert response.status_code == 201
    assert response.headers["Content-Type"].startswith("application/json")
    body = response.get_json()
    assert body["title"] == "Team Sync"
    assert body["all_day"] is False
    assert _event_id(body) is not None


def test_get_events_returns_200_and_json_list(api_server: ApiServer) -> None:
    """REQ-017: GET /api/events answers with HTTP 200 and a JSON list."""
    client = _client(api_server)

    response = client.get("/api/events")

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert isinstance(response.get_json(), list)


def test_health_endpoint_returns_json_status(api_server: ApiServer) -> None:
    """REQ-017: the health endpoint reports readiness as JSON."""
    client = _client(api_server)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    assert isinstance(response.get_json(), dict)


def test_index_route_serves_the_html_page(api_server: ApiServer) -> None:
    """REQ-017: the root URL serves the browser frontend."""
    client = _client(api_server)

    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["Content-Type"]


# ---------------------------------------------------------------------------
# REQ-014 - event detail endpoint and unknown identifiers
# ---------------------------------------------------------------------------


def test_get_event_returns_detail_fields(api_server: ApiServer) -> None:
    """REQ-014: the detail endpoint returns title, times and description."""
    client = _client(api_server)
    created = _create(
        client,
        _timed(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
            description="Weekly planning",
        ),
    )

    response = client.get(f"/api/events/{_event_id(created)}")

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    body = response.get_json()
    assert body["title"] == "Team Sync"
    assert body["start"].startswith("2025-03-10T10:00")
    assert body["end"].startswith("2025-03-10T11:00")
    assert body["description"] == "Weekly planning"
    assert not body["all_day"]


def test_get_all_day_event_reports_all_day_flag(api_server: ApiServer) -> None:
    """REQ-014: an all-day event is flagged as all day in its detail view."""
    client = _client(api_server)
    created = _create(
        client,
        _timed(
            title="Holiday",
            start="2025-03-10",
            end="2025-03-10",
            all_day=True,
        ),
    )

    body = client.get(f"/api/events/{_event_id(created)}").get_json()

    assert body["title"] == "Holiday"
    assert body["all_day"]


def test_get_unknown_event_returns_404_json(api_server: ApiServer) -> None:
    """REQ-014: an unknown event id yields HTTP 404 with a JSON error body."""
    client = _client(api_server)

    response = client.get("/api/events/987654")

    assert response.status_code == 404
    assert response.headers["Content-Type"].startswith("application/json")
    assert "not found" in _message(response.get_json()).lower()


def test_put_unknown_event_returns_404(api_server: ApiServer) -> None:
    """REQ-014: updating an unknown event id yields HTTP 404."""
    client = _client(api_server)

    response = client.put("/api/events/987654", json=_timed(title="Ghost"))

    assert response.status_code == 404
    assert response.headers["Content-Type"].startswith("application/json")


def test_delete_unknown_event_returns_404(api_server: ApiServer) -> None:
    """REQ-005: deleting an unknown event id yields HTTP 404."""
    client = _client(api_server)

    response = client.delete("/api/events/987654")

    assert response.status_code == 404
    assert response.headers["Content-Type"].startswith("application/json")


# ---------------------------------------------------------------------------
# Parameter parsing: dates, scopes and occurrence dates
# ---------------------------------------------------------------------------


def test_parse_date_accepts_iso_date(api_server: ApiServer) -> None:
    """REQ-017: ISO date parameters are parsed into ``date`` objects."""
    assert api_server._parse_date("2025-03-10", "start") == date(2025, 3, 10)


def test_parse_date_rejects_invalid_iso_value(api_server: ApiServer) -> None:
    """REQ-017: an unparseable date parameter raises a validation error."""
    with pytest.raises(ValidationError):
        api_server._parse_date("10/03/2025", "start")


def test_get_events_rejects_invalid_start_date(api_server: ApiServer) -> None:
    """REQ-017: an invalid range start date is answered with HTTP 400."""
    client = _client(api_server)

    response = client.get(
        "/api/events",
        query_string={"start": "not-a-date", "end": "2025-03-31"},
    )

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")


def test_get_events_rejects_invalid_end_date(api_server: ApiServer) -> None:
    """REQ-017: an invalid range end date is answered with HTTP 400."""
    client = _client(api_server)

    response = client.get(
        "/api/events",
        query_string={"start": "2025-03-01", "end": "31-03-2025"},
    )

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")


def test_delete_single_occurrence_with_invalid_date_returns_400(
    api_server: ApiServer,
) -> None:
    """REQ-005: deleting one occurrence needs a parseable occurrence date."""
    client = _client(api_server)
    created = _create(
        client,
        _timed(title="Lunch", start="2025-03-12T12:00:00", end="2025-03-12T13:00:00"),
    )
    event_id = _event_id(created)

    response = client.delete(
        f"/api/events/{event_id}",
        query_string={"scope": "single", "occurrence_date": "12/03/2025"},
    )

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")
    assert client.get(f"/api/events/{event_id}").status_code == 200


def test_put_event_rejects_unknown_scope(api_server: ApiServer) -> None:
    """REQ-005: an unknown update scope is rejected with HTTP 400."""
    client = _client(api_server)
    created = _create(client, _timed(title="Team Sync"))
    event_id = _event_id(created)

    response = client.put(
        f"/api/events/{event_id}",
        query_string={"scope": "fortnightly"},
        json={**_timed(title="Team Sync"), "scope": "fortnightly"},
    )

    assert response.status_code == 400
    assert response.headers["Content-Type"].startswith("application/json")


# ---------------------------------------------------------------------------
# REQ-005 - delete through the REST API
# ---------------------------------------------------------------------------


def test_delete_event_removes_it_from_the_calendar(api_server: ApiServer) -> None:
    """REQ-005: a confirmed delete removes the event permanently."""
    client = _client(api_server)
    created = _create(
        client,
        _timed(title="Lunch", start="2025-03-12T12:00:00", end="2025-03-12T13:00:00"),
    )
    event_id = _event_id(created)

    response = client.delete(f"/api/events/{event_id}")

    assert response.status_code in (200, 204)
    assert client.get(f"/api/events/{event_id}").status_code == 404
    assert api_server.get_events(date(2025, 3, 1), date(2025, 3, 31)) == []


def test_put_event_returns_updated_event(api_server: ApiServer) -> None:
    """REQ-014: an update returns the changed event fields as JSON."""
    client = _client(api_server)
    created = _create(client, _timed(title="Team Sync"))
    event_id = _event_id(created)

    response = client.put(
        f"/api/events/{event_id}",
        json=_timed(title="Team Sync (moved)", start="2025-03-11T09:00:00", end="2025-03-11T10:00:00"),
    )

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    body = response.get_json()
    assert body["title"] == "Team Sync (moved)"
    assert body["start"].startswith("2025-03-11T09:00")


# ---------------------------------------------------------------------------
# REQ-013 - search endpoint
# ---------------------------------------------------------------------------


def test_search_route_matches_title_case_insensitively(
    api_server: ApiServer,
) -> None:
    """REQ-013: searching "team" finds only "Team Sync" with its date and time."""
    client = _client(api_server)
    _create(
        client,
        _timed(title="Team Sync", start="2025-03-10T10:00:00", end="2025-03-10T11:00:00"),
    )
    _create(
        client,
        _timed(title="Lunch", start="2025-03-12T12:00:00", end="2025-03-12T13:00:00"),
    )

    response = client.get("/api/search", query_string={"q": "team"})

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    body = response.get_json()
    assert isinstance(body, list)
    assert [item["title"] for item in body] == ["Team Sync"]
    assert body[0]["start"].startswith("2025-03-10T10:00")


def test_search_route_returns_empty_list_without_matches(
    api_server: ApiServer,
) -> None:
    """REQ-013: a search without matches returns an empty list."""
    client = _client(api_server)
    _create(client, _timed(title="Team Sync"))
    _create(
        client,
        _timed(title="Lunch", start="2025-03-12T12:00:00", end="2025-03-12T13:00:00"),
    )

    response = client.get("/api/search", query_string={"q": "zzz"})

    assert response.status_code == 200
    assert response.get_json() == []


def test_search_route_orders_results_by_start(api_server: ApiServer) -> None:
    """REQ-013: matches are ordered by start date-time ascending."""
    client = _client(api_server)
    _create(
        client,
        _timed(title="Team Sync", start="2025-03-10T10:00:00", end="2025-03-10T11:00:00"),
    )
    _create(
        client,
        _timed(title="Team Retro", start="2025-03-05T09:00:00", end="2025-03-05T10:00:00"),
    )

    body = client.get("/api/search", query_string={"q": "TEAM"}).get_json()

    assert [item["title"] for item in body] == ["Team Retro", "Team Sync"]


# ---------------------------------------------------------------------------
# Service wrappers
# ---------------------------------------------------------------------------


def test_get_events_wrapper_delegates_range_to_service() -> None:
    """REQ-017: the get_events wrapper asks the service for the given range."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    result = server.get_events(date(2025, 3, 1), date(2025, 3, 31))

    assert result == fake.occurrences
    assert len(fake.calls) == 1
    name, arguments = fake.calls[0]
    assert name == "list_occurrences"
    assert str(arguments["range_start"]) == "2025-03-01"
    assert str(arguments["range_end"]) == "2025-03-31"


def test_get_event_wrapper_serialises_service_event() -> None:
    """REQ-014: the get_event wrapper returns the service event as a dict."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    result = server.get_event(5)

    assert result == {"id": 5, "title": "Team Sync"}
    assert fake.calls == [("get_event", {"event_id": 5})]


def test_post_event_wrapper_serialises_service_event() -> None:
    """REQ-011: the post_event wrapper passes the payload and serialises the result."""
    fake = _RecordingEventService()
    server = ApiServer(fake)
    payload = _timed(title="Team Sync")

    result = server.post_event(payload)

    assert result == {"id": 5, "title": "Team Sync"}
    assert fake.calls == [("create_event", {"data": payload})]


def test_put_event_wrapper_defaults_to_series_scope() -> None:
    """REQ-014: put_event forwards the default series scope to the service."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    server.put_event(5, {"title": "Team Sync"})

    name, arguments = fake.calls[0]
    assert name == "update_event"
    assert arguments["event_id"] == 5
    assert arguments["scope"] == "series"
    assert arguments["occurrence_date"] is None


def test_put_event_wrapper_forwards_single_scope_and_occurrence_date() -> None:
    """REQ-014: put_event forwards the single-occurrence scope and its date."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    server.put_event(5, {"title": "Team Sync"}, scope="single", occurrence_date=date(2025, 3, 17))

    name, arguments = fake.calls[0]
    assert name == "update_event"
    assert arguments["scope"] == "single"
    assert str(arguments["occurrence_date"]) == "2025-03-17"


def test_delete_event_wrapper_forwards_scope_and_occurrence_date() -> None:
    """REQ-005: delete_event forwards the single-occurrence scope and its date."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    server.delete_event(5, scope="single", occurrence_date="2025-03-17")

    name, arguments = fake.calls[0]
    assert name == "delete_event"
    assert arguments["event_id"] == 5
    assert arguments["scope"] == "single"
    assert str(arguments["occurrence_date"]) == "2025-03-17"


def test_get_search_wrapper_delegates_query_to_service() -> None:
    """REQ-013: the search wrapper passes the query string to the service."""
    fake = _RecordingEventService()
    server = ApiServer(fake)

    result = server.get_search("team")

    assert fake.calls == [("search_events", {"query": "team"})]
    assert len(result) == 1
