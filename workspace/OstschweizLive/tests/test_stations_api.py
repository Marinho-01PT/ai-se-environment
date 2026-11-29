"""HTTP acceptance tests for the configured station list and the public read-only contract.

Traces to REQ-013 (list configured stations), REQ-015 (reject unknown station ids),
REQ-027 (configurable station list) and NFR-008 (no authentication, no persisted user data).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi.testclient import TestClient

#: Keys that would reveal persisted end-user data (NFR-008); none may appear in payloads.
USER_IDENTIFIER_KEYS = frozenset(
    {
        "user",
        "user_id",
        "userId",
        "username",
        "session",
        "session_id",
        "sessionId",
        "cookie",
        "cookies",
        "client",
        "client_id",
        "client_ip",
        "clientIp",
        "ip",
        "identifier",
        "token",
        "auth",
    }
)


# ---------------------------------------------------------------------------
# REQ-013 - list configured stations
# ---------------------------------------------------------------------------


def test_list_stations_returns_200_and_five_objects(client: TestClient) -> None:
    """REQ-013: five configured stations yield HTTP 200 and a JSON array of five objects."""
    response = client.get("/stations")

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list)
    assert len(payload) == 5
    assert all(isinstance(station, dict) for station in payload)


def test_list_stations_is_served_as_json(client: TestClient) -> None:
    """REQ-013: GET /stations answers with a JSON body."""
    response = client.get("/stations")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")


def test_list_stations_objects_have_non_empty_id_and_name(client: TestClient) -> None:
    """REQ-013: every listed station carries a non-empty id and a non-empty name."""
    payload = client.get("/stations").json()

    for station in payload:
        assert "id" in station
        assert "name" in station
        assert isinstance(station["id"], str) and station["id"].strip()
        assert isinstance(station["name"], str) and station["name"].strip()


def test_list_stations_matches_the_configured_ids_and_names(
    client: TestClient, station_entries: list[dict[str, str]]
) -> None:
    """REQ-013/REQ-027: the listed ids and names are exactly the configured ones."""
    payload = client.get("/stations").json()

    listed = {(station["id"], station["name"]) for station in payload}
    configured = {(entry["id"], entry["name"]) for entry in station_entries}
    assert listed == configured


def test_empty_station_config_returns_empty_json_array(
    client_factory: Callable[..., TestClient], zero_station_config: Path
) -> None:
    """REQ-013: with no station configured, GET /stations returns HTTP 200 and []."""
    zero_client = client_factory(zero_station_config)

    response = zero_client.get("/stations")

    assert response.status_code == 200
    assert response.json() == []


# ---------------------------------------------------------------------------
# REQ-027 - configurable station list, no code change
# ---------------------------------------------------------------------------


def test_six_station_config_is_exposed_without_code_change(
    client_factory: Callable[..., TestClient], six_station_config: Path
) -> None:
    """REQ-027: a config file extended with 'Gossau SG' yields six listed stations."""
    six_client = client_factory(six_station_config)

    response = six_client.get("/stations")

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list)
    assert len(payload) == 6


def test_added_gossau_station_appears_with_its_configured_name(
    client_factory: Callable[..., TestClient], six_station_config: Path
) -> None:
    """REQ-027: the newly configured 'Gossau SG' station is listed with id and display name."""
    six_client = client_factory(six_station_config)

    payload = six_client.get("/stations").json()

    by_id = {station["id"]: station for station in payload}
    assert "gossau-sg" in by_id
    assert by_id["gossau-sg"]["name"] == "Gossau SG"


def test_five_and_six_station_apps_report_their_own_configuration(
    client_factory: Callable[..., TestClient],
    five_station_config: Path,
    six_station_config: Path,
) -> None:
    """REQ-027: two app instances built from different config files report 5 and 6 stations."""
    five_client = client_factory(five_station_config)
    six_client = client_factory(six_station_config)

    five_ids = {station["id"] for station in five_client.get("/stations").json()}
    six_ids = {station["id"] for station in six_client.get("/stations").json()}

    assert len(five_ids) == 5
    assert len(six_ids) == 6
    assert five_ids < six_ids
    assert "gossau-sg" in six_ids - five_ids


def test_station_missing_from_the_config_file_is_unknown(
    client_factory: Callable[..., TestClient], zero_station_config: Path
) -> None:
    """REQ-027/REQ-015: a station absent from the mounted config is reported as unknown (404)."""
    zero_client = client_factory(zero_station_config)

    response = zero_client.get("/stations/st-gallen/departures")

    assert response.status_code == 404
    assert response.json().get("error")


# ---------------------------------------------------------------------------
# REQ-015 - reject unknown station ids
# ---------------------------------------------------------------------------


def test_unknown_station_departures_returns_404_with_error(client: TestClient) -> None:
    """REQ-015: GET /stations/unknown/departures answers HTTP 404 with a non-empty error field."""
    response = client.get("/stations/unknown/departures")

    assert response.status_code == 404
    payload = response.json()
    assert isinstance(payload, dict)
    assert "error" in payload
    assert isinstance(payload["error"], str)
    assert payload["error"].strip()


def test_unknown_station_error_body_is_json(client: TestClient) -> None:
    """REQ-015: the 404 body of an unknown station is JSON, not HTML."""
    response = client.get("/stations/does-not-exist/departures")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"].strip()


def test_unknown_station_is_rejected_with_another_station_config(
    client_factory: Callable[..., TestClient], six_station_config: Path
) -> None:
    """REQ-015: unknown ids are rejected for any configuration, not only the default one."""
    six_client = client_factory(six_station_config)

    response = six_client.get("/stations/unknown/departures")

    assert response.status_code == 404
    assert response.json()["error"].strip()


def test_configured_station_departures_is_not_rejected(client: TestClient) -> None:
    """REQ-015: a configured station id is served (no 404), unlike an unknown one."""
    known = client.get("/stations/st-gallen/departures")
    unknown = client.get("/stations/unknown/departures")

    assert known.status_code == 200
    assert unknown.status_code == 404


# ---------------------------------------------------------------------------
# NFR-008 - public, read-only, no authentication and no persisted user data
# ---------------------------------------------------------------------------


def test_station_list_needs_no_authentication(client: TestClient) -> None:
    """NFR-008: GET /stations succeeds with no credentials, token or API key."""
    response = client.get("/stations")

    assert response.status_code == 200


def test_station_list_sets_no_cookies(client: TestClient) -> None:
    """NFR-008: serving the station list sets no cookie on the client."""
    response = client.get("/stations")

    assert response.status_code == 200
    assert "set-cookie" not in response.headers


def test_departures_and_error_responses_set_no_cookies(client: TestClient) -> None:
    """NFR-008: neither board nor error responses set a cookie."""
    known = client.get("/stations/st-gallen/departures")
    unknown = client.get("/stations/unknown/departures")

    assert "set-cookie" not in known.headers
    assert "set-cookie" not in unknown.headers


def test_station_payloads_contain_no_user_identifiers(client: TestClient) -> None:
    """NFR-008: station objects expose no user, session or client-identifier fields."""
    payload = client.get("/stations").json()

    for station in payload:
        assert USER_IDENTIFIER_KEYS.isdisjoint(station.keys())
        assert {"id", "name"} <= station.keys()
