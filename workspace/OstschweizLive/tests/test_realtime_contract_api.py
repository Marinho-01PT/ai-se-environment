"""Acceptance tests for the data contract consumed by the browser SPA.

Traces to REQ-021, REQ-022, REQ-023, REQ-024 and REQ-025.

The tests exercise only the public HTTP/WebSocket surface; no JavaScript is run.
They assert the payload shape the frontend relies on: station ids/names for the
picker, the sorted limit-30 board with in-place-update fields, the 90 second
staleness flag, hourly delay averages for the chart, and a fresh WebSocket
snapshot after reconnecting.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

UTC = timezone.utc

#: Frozen future instant used for all departure data (2030-01-07 is a Monday).
FIXED_NOW = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)

_STATION_NAMES = {
    "st-gallen": "St. Gallen",
    "wil-sg": "Wil SG",
    "rorschach": "Rorschach",
    "buchs-sg": "Buchs SG",
    "heerbrugg": "Heerbrugg",
}

_STAT_AVERAGE_KEYS = (
    "average_delay_seconds",
    "average_delay",
    "avg_delay_seconds",
    "avg_delay",
    "mean_delay_seconds",
    "mean_delay",
    "average",
    "delay_seconds",
)

_STAT_COUNT_KEYS = {
    "sample_count",
    "count",
    "samples",
    "n",
    "observations",
}


def _parse_ts(value: str) -> datetime:
    """Parse an ISO-8601 timestamp from the API into an aware UTC datetime."""
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _board_payload(payload: Any) -> dict[str, Any]:
    """Return the board mapping whether the API wraps it in ``board`` or not."""
    if isinstance(payload, dict) and isinstance(payload.get("board"), dict):
        return payload["board"]
    if isinstance(payload, dict):
        return payload
    raise AssertionError(f"expected a board object, got {type(payload)!r}")


def _board_departures(payload: Any) -> list[dict[str, Any]]:
    """Extract the departure rows from a board payload."""
    board = _board_payload(payload)
    departures = board.get("departures")
    if departures is None:
        raise AssertionError(f"board payload has no 'departures' field: {payload!r}")
    assert isinstance(departures, list)
    return departures


def _board_field(payload: Any, name: str) -> Any:
    """Read a board-level field, allowing an optional ``board`` wrapper."""
    board = _board_payload(payload)
    if name in board:
        return board[name]
    if isinstance(payload, dict) and name in payload:
        return payload[name]
    raise AssertionError(f"board payload has no {name!r} field: {payload!r}")


def _stat_average(entry: Any) -> float:
    """Extract the average delay value from one statistics entry."""
    assert isinstance(entry, dict), f"statistics entry is not an object: {entry!r}"
    for key in _STAT_AVERAGE_KEYS:
        if key in entry and entry[key] is not None:
            return float(entry[key])
    for key, value in entry.items():
        if key.lower() in _STAT_COUNT_KEYS:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    raise AssertionError(f"statistics entry has no numeric average: {entry!r}")


# ---------------------------------------------------------------------------
# REQ-021: station picker data
# ---------------------------------------------------------------------------


def test_stations_returns_exactly_the_five_configured_names(client):
    """REQ-021: GET /stations exposes exactly the five configured stations."""
    response = client.get("/stations")

    assert response.status_code == 200
    stations = response.json()
    assert isinstance(stations, list)
    assert len(stations) == 5

    mapping = {station["id"]: station["name"] for station in stations}
    assert mapping == _STATION_NAMES


def test_st_gallen_is_available_for_preselection(client):
    """REQ-021: 'St. Gallen' has a stable id the picker can preselect."""
    response = client.get("/stations")

    assert response.status_code == 200
    mapping = {station["id"]: station["name"] for station in response.json()}
    assert mapping["st-gallen"] == "St. Gallen"


def test_station_picker_includes_gossau_sg_from_configuration(
    client_factory, six_station_config
):
    """REQ-021: the configured Gossau SG station is listed with its id."""
    six_client = client_factory(six_station_config)

    response = six_client.get("/stations")

    assert response.status_code == 200
    stations = response.json()
    assert len(stations) == 6
    mapping = {station["id"]: station["name"] for station in stations}
    assert mapping["gossau-sg"] == "Gossau SG"
    assert mapping["st-gallen"] == "St. Gallen"


def test_switching_to_gossau_returns_that_stations_board(
    client_factory, six_station_config, seed_departures, departure_factory
):
    """REQ-021: selecting Gossau SG requests and returns the Gossau board."""
    seed_departures(
        [
            departure_factory(
                station_id="gossau-sg",
                line="S1",
                destination="St. Gallen",
                planned=FIXED_NOW + timedelta(minutes=10),
                delay_seconds=120,
            )
        ]
    )
    six_client = client_factory(six_station_config)

    response = six_client.get("/stations/gossau-sg/departures")

    assert response.status_code == 200
    departures = _board_departures(response.json())
    assert len(departures) == 1
    assert departures[0]["line"] == "S1"


# ---------------------------------------------------------------------------
# REQ-022: live board payload and in-place row updates
# ---------------------------------------------------------------------------


def test_board_returns_limit_30_sorted_by_planned_departure(
    client_factory, six_station_config, seed_departures, departure_series
):
    """REQ-022: the board is the 30 soonest departures in ascending time order."""
    seed_departures(
        departure_series(
            35,
            station_id="gossau-sg",
            line="IR 13",
            destination="Chur",
            start=FIXED_NOW + timedelta(minutes=1),
            step_minutes=1,
            delay_seconds=120,
        )
    )
    six_client = client_factory(six_station_config)

    response = six_client.get("/stations/gossau-sg/departures")

    assert response.status_code == 200
    departures = _board_departures(response.json())
    assert len(departures) == 30

    planned = [_parse_ts(row["planned_departure"]) for row in departures]
    assert planned == sorted(planned)
    assert planned[0] == FIXED_NOW + timedelta(minutes=1)
    assert planned[-1] == FIXED_NOW + timedelta(minutes=30)


def test_board_rows_contain_fields_needed_for_in_place_updates(
    client, seed_departures, departure_factory
):
    """REQ-022: a row exposes delay, expected time, real-time and cancel flags."""
    planned = FIXED_NOW + timedelta(minutes=10)
    expected = planned + timedelta(seconds=180)
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="S1",
                destination="St. Gallen",
                planned=planned,
                expected=expected,
                delay_seconds=180,
            )
        ]
    )

    response = client.get("/stations/st-gallen/departures")

    assert response.status_code == 200
    departures = _board_departures(response.json())
    assert len(departures) == 1
    row = departures[0]

    for field in (
        "line",
        "planned_departure",
        "expected_departure",
        "delay_seconds",
        "has_real_time",
        "cancelled",
    ):
        assert field in row

    assert row["line"] == "S1"
    assert int(row["delay_seconds"]) == 180
    assert row["has_real_time"] is True
    assert row["cancelled"] is False
    assert _parse_ts(row["expected_departure"]) == expected


def test_board_preserves_cancelled_flag(client, seed_departures, departure_factory):
    """REQ-022: a cancelled departure is marked so the UI can show it."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=FIXED_NOW + timedelta(minutes=10),
                delay_seconds=120,
                cancelled=True,
            )
        ]
    )

    response = client.get("/stations/st-gallen/departures")

    assert response.status_code == 200
    departures = _board_departures(response.json())
    assert len(departures) == 1
    assert departures[0]["cancelled"] is True


# ---------------------------------------------------------------------------
# REQ-023: data-stale threshold
# ---------------------------------------------------------------------------


def test_board_is_not_stale_after_a_recent_successful_poll(
    client, seed_departures, departure_factory, last_success_fresh
):
    """REQ-023: a last success within 90 seconds is reported as not stale."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                planned=FIXED_NOW + timedelta(minutes=10),
                last_success_at=last_success_fresh,
            )
        ]
    )

    response = client.get("/stations/st-gallen/departures")

    assert response.status_code == 200
    assert _board_field(response.json(), "is_stale") is False


def test_board_is_stale_after_90_seconds_without_a_successful_poll(
    client, seed_departures, departure_factory, last_success_stale
):
    """REQ-023: a last success older than 90 seconds is reported as stale."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                planned=FIXED_NOW + timedelta(minutes=10),
                last_success_at=last_success_stale,
            )
        ]
    )

    response = client.get("/stations/st-gallen/departures")

    assert response.status_code == 200
    assert _board_field(response.json(), "is_stale") is True


def test_staleness_clears_after_a_fresh_successful_poll(
    client,
    seed_departures,
    departure_factory,
    last_success_stale,
    last_success_fresh,
):
    """REQ-023: the stale flag clears when a newer successful poll exists."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=FIXED_NOW + timedelta(minutes=10),
                last_success_at=last_success_stale,
            )
        ]
    )

    stale_response = client.get("/stations/st-gallen/departures")
    assert stale_response.status_code == 200
    assert _board_field(stale_response.json(), "is_stale") is True

    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="S1",
                destination="St. Gallen",
                planned=FIXED_NOW + timedelta(minutes=15),
                last_success_at=last_success_fresh,
            )
        ]
    )

    fresh_response = client.get("/stations/st-gallen/departures")
    assert fresh_response.status_code == 200
    assert _board_field(fresh_response.json(), "is_stale") is False


# ---------------------------------------------------------------------------
# REQ-024: delay chart statistics
# ---------------------------------------------------------------------------


def test_stats_returns_empty_list_when_there_is_no_delay_data(client):
    """REQ-024: no samples means an empty array, so the chart shows no bars."""
    response = client.get(
        "/stats/delays", params={"station": "st-gallen", "hours": 24}
    )

    assert response.status_code == 200
    assert response.json() == []


def test_stats_returns_hourly_averages_including_zero_and_large_delays(
    client, seed_delay_samples, departure_factory
):
    """REQ-024: the chart data includes the values 160, 0 and 300 seconds."""
    real_now = datetime.now(UTC)
    samples = [
        departure_factory(
            station_id="st-gallen",
            line="IR 13",
            destination="Chur",
            planned=real_now - timedelta(hours=3),
            delay_seconds=160,
        ),
        departure_factory(
            station_id="st-gallen",
            line="S1",
            destination="St. Gallen",
            planned=real_now - timedelta(hours=2),
            expected=real_now - timedelta(hours=2),
            delay_seconds=0,
        ),
        departure_factory(
            station_id="st-gallen",
            line="S2",
            destination="Rorschach",
            planned=real_now - timedelta(hours=1),
            delay_seconds=300,
        ),
    ]
    seed_delay_samples(samples)

    response = client.get(
        "/stats/delays", params={"station": "st-gallen", "hours": 24}
    )

    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)
    assert len(data) >= 3

    averages = {round(_stat_average(entry), 3) for entry in data}
    assert averages == {0.0, 160.0, 300.0}


def test_stats_can_be_filtered_by_station(
    client, seed_delay_samples, departure_factory
):
    """REQ-024: per-station filtering supports the selected-station chart."""
    real_now = datetime.now(UTC)
    seed_delay_samples(
        [
            departure_factory(
                station_id="wil-sg",
                line="IR 13",
                destination="Chur",
                planned=real_now - timedelta(hours=1),
                delay_seconds=240,
            )
        ]
    )

    st_gallen_response = client.get(
        "/stats/delays", params={"station": "st-gallen", "hours": 24}
    )
    wil_response = client.get(
        "/stats/delays", params={"station": "wil-sg", "hours": 24}
    )

    assert st_gallen_response.status_code == 200
    assert st_gallen_response.json() == []
    assert wil_response.status_code == 200
    wil_averages = {round(_stat_average(entry), 3) for entry in wil_response.json()}
    assert wil_averages == {240.0}


# ---------------------------------------------------------------------------
# REQ-025: WebSocket reconnection / resynchronisation
# ---------------------------------------------------------------------------


def test_reconnecting_websocket_client_receives_a_fresh_snapshot(
    client, ws_connect, seed_departures, departure_factory
):
    """REQ-025: after a disconnect a reconnect gets a newly built board snapshot."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=FIXED_NOW + timedelta(minutes=10),
                delay_seconds=120,
            )
        ]
    )

    with ws_connect("st-gallen") as websocket:
        first_snapshot = websocket.receive_json()

    assert "IR 13" in json.dumps(first_snapshot)

    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="S1",
                destination="St. Gallen",
                planned=FIXED_NOW + timedelta(minutes=15),
                delay_seconds=180,
            )
        ]
    )

    with ws_connect("st-gallen") as websocket:
        second_snapshot = websocket.receive_json()

    rendered = json.dumps(second_snapshot)
    assert "S1" in rendered
    assert "IR 13" in rendered
