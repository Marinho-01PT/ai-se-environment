"""Acceptance tests for app startup, configuration and local persistence.

Covers REQ-017 (start the app and reach the JSON API), REQ-015 (every saved
event survives a reload and a backend restart), NFR-003 (a 1,000-event
round-trip loses or alters no records) and NFR-006 (the backend is reachable
from the local machine only, i.e. it binds to the loopback interface).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from calendar_app.app import build_api_server, create_app
from calendar_app.config import (
    DEFAULT_DB_PATH,
    DEFAULT_HOST,
    DEFAULT_PORT,
    ENV_DB_PATH,
    ENV_HOST,
    ENV_PORT,
    get_db_path,
    get_host,
    get_port,
    load_config,
)
from calendar_app.persistence.event_repository import EventRepository


JANUARY_2030_START = date(2030, 1, 1)
JANUARY_2030_END = date(2030, 1, 31)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_event(client: Any, payload: dict[str, Any]) -> int:
    """POST a new event through the API and return its id."""
    response = client.post("/api/events", json=payload)
    assert response.status_code in (200, 201), response.get_data(as_text=True)
    body = response.get_json()
    assert isinstance(body, dict)
    assert "id" in body
    return body["id"]


def _list_occurrences(client: Any, range_start: date, range_end: date) -> list[dict[str, Any]]:
    """GET the occurrences of a date range and return the decoded JSON list."""
    response = client.get(
        "/api/events",
        query_string={
            "start": range_start.isoformat(),
            "end": range_end.isoformat(),
        },
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    assert isinstance(body, list)
    return body


# ---------------------------------------------------------------------------
# REQ-017 - the running app exposes the JSON API and the frontend
# ---------------------------------------------------------------------------


def test_health_endpoint_returns_ok_json(client):
    """REQ-017: a started app answers GET /api/health with HTTP 200 JSON."""
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.get_json()
    assert isinstance(body, dict)


def test_events_endpoint_returns_json_list(client):
    """REQ-017: GET /api/events returns HTTP 200 with a JSON list of events."""
    response = client.get("/api/events")
    assert response.status_code == 200
    body = response.get_json()
    assert isinstance(body, list)
    assert body == []


def test_index_page_is_served(client):
    """REQ-017: the app serves the browser frontend at the root URL."""
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("Content-Type", "")


def test_config_reads_environment_overrides_for_docker(monkeypatch, tmp_path):
    """REQ-017: host, port and database path are overridable via environment variables."""
    mounted_db = tmp_path / "volume" / "calendar.db"
    monkeypatch.setenv(ENV_HOST, "0.0.0.0")
    monkeypatch.setenv(ENV_PORT, "8080")
    monkeypatch.setenv(ENV_DB_PATH, str(mounted_db))

    assert get_host() == "0.0.0.0"
    assert get_port() == 8080
    assert "volume" in str(Path(get_db_path()))

    config = load_config()
    assert config["host"] == "0.0.0.0"
    assert config["port"] == 8080
    assert "volume" in config["db_path"]


def test_api_server_accepts_container_binding(tmp_db_path):
    """REQ-017: the server can bind 0.0.0.0 inside the container with a mounted database."""
    server = build_api_server(str(tmp_db_path), host="0.0.0.0", port=9000)
    assert server.host == "0.0.0.0"
    assert server.port == 9000


# ---------------------------------------------------------------------------
# NFR-006 - the app is reachable from the local machine only
# ---------------------------------------------------------------------------


def test_config_defaults_bind_to_loopback(monkeypatch):
    """NFR-006: without overrides the backend binds to 127.0.0.1 on port 8000."""
    monkeypatch.delenv(ENV_HOST, raising=False)
    monkeypatch.delenv(ENV_PORT, raising=False)

    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 8000
    assert get_host() == "127.0.0.1"
    assert get_port() == 8000


def test_api_server_defaults_to_loopback_binding(api_server):
    """NFR-006: a server built without arguments listens on the local loopback only."""
    assert api_server.host == "127.0.0.1"
    assert api_server.port == 8000


# ---------------------------------------------------------------------------
# REQ-015 - events are stored in the supplied local SQLite database
# ---------------------------------------------------------------------------


def test_config_default_database_path_is_local(monkeypatch):
    """REQ-015: without overrides the app uses its bundled local SQLite file."""
    monkeypatch.delenv(ENV_DB_PATH, raising=False)
    assert Path(get_db_path()) == DEFAULT_DB_PATH


def test_create_app_uses_supplied_database_file(app_factory, tmp_path, one_off_payload):
    """REQ-015: create_app stores events in the SQLite file it is given."""
    db_file = tmp_path / "custom-calendar.db"
    client = app_factory(db_file).test_client()

    event_id = _create_event(
        client,
        one_off_payload(
            title="Custom DB",
            start="2030-01-07T09:00:00",
            end="2030-01-07T10:00:00",
        ),
    )
    assert db_file.exists()

    reopened = create_app(str(db_file))
    reopened.config.update(TESTING=True)
    reopened_client = reopened.test_client()

    occurrences = _list_occurrences(reopened_client, JANUARY_2030_START, JANUARY_2030_END)
    assert len(occurrences) == 1

    detail = reopened_client.get(f"/api/events/{event_id}")
    assert detail.status_code == 200
    assert detail.get_json()["title"] == "Custom DB"


def test_events_persist_across_backend_restart(client, restart_client, one_off_payload, month_range):
    """REQ-015: all created events are listed unchanged after the backend restarts."""
    range_start, range_end = month_range(2030, 3)

    created: list[tuple[int, str, str, str]] = []
    for index in range(10):
        day = 4 + index
        title = f"Persisted Event {index}"
        start = f"2030-03-{day:02d}T09:00:00"
        end = f"2030-03-{day:02d}T10:00:00"
        event_id = _create_event(
            client,
            one_off_payload(title=title, start=start, end=end),
        )
        created.append((event_id, title, start, end))

    occurrences = _list_occurrences(restart_client, range_start, range_end)
    assert len(occurrences) == 10

    for event_id, title, start, end in created:
        detail = restart_client.get(f"/api/events/{event_id}")
        assert detail.status_code == 200
        body = detail.get_json()
        assert body["title"] == title
        assert body["start"] == start
        assert body["end"] == end


# ---------------------------------------------------------------------------
# NFR-003 - no committed event is lost or altered by a restart
# ---------------------------------------------------------------------------


def test_thousand_events_survive_restart_without_loss(client, restart_client, tmp_db_path):
    """NFR-003: a 1,000-event round-trip loses or alters no records."""
    expected_titles: set[str] = set()

    for index in range(1000):
        day = 1 + index % 28
        title = f"Bulk Event {index:04d}"
        expected_titles.add(title)
        _create_event(
            client,
            {
                "title": title,
                "start": f"2030-01-{day:02d}T09:00:00",
                "end": f"2030-01-{day:02d}T10:00:00",
                "all_day": False,
                "description": "",
                "recurrence": None,
            },
        )

    # Re-open the very same SQLite file with a fresh repository (backend restart).
    stored = EventRepository(str(tmp_db_path))
    events = stored.find_in_range(JANUARY_2030_START, JANUARY_2030_END)
    assert len(events) == 1000
    assert {event.title for event in events} == expected_titles

    # ... and the restarted HTTP backend lists every one of them again.
    occurrences = _list_occurrences(restart_client, JANUARY_2030_START, JANUARY_2030_END)
    assert len(occurrences) == 1000
