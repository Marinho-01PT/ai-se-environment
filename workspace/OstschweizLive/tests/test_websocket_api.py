"""Acceptance tests for the WebSocket API (REQ-017, REQ-018, REQ-019, REQ-020, NFR-001)."""

import json

import pytest
from starlette.websockets import WebSocketDisconnect


def _write_station_config(tmp_path, station_id="gss", name="Gossau SG", upstream_id="8506215"):
    """Write a station configuration file with a single station."""
    path = tmp_path / "stations.json"
    path.write_text(
        json.dumps({"stations": [{"id": station_id, "name": name, "upstream_id": upstream_id}]}),
        encoding="utf-8",
    )
    return path


def _get_redis_bus(client):
    """Return the RedisBus instance used by the app behind ``client``."""
    state = client.app.state
    core = getattr(state, "core", None)
    if core is not None and hasattr(core, "redis_bus"):
        return core.redis_bus
    if hasattr(state, "redis_bus"):
        return state.redis_bus
    raise AttributeError("redis_bus not found in app state")


def _wait_for_no_subscriptions(client, bus, max_yields=100):
    """Yield to the event loop until the bus has no active subscriptions."""
    for _ in range(max_yields):
        if bus.active_subscriptions == 0:
            return
        client.portal.call(lambda: None)
    assert bus.active_subscriptions == 0


def _close_all(sessions):
    """Close every still-open WebSocket session; never raises, never leaks.

    Closing is done in LIFO order and each session is removed from the list
    before its ``__exit__`` runs, so the helper can safely be called twice
    (once from the test body and once from its ``finally`` block).
    """
    while sessions:
        session = sessions.pop()
        try:
            session.__exit__(None, None, None)
        except Exception:  # pragma: no cover - defensive: teardown must never fail
            pass


def test_websocket_snapshot_on_connect(
    tmp_path, client_factory, seed_departures, departure_series
):
    """REQ-017: the first WebSocket message is a snapshot with 12 departures."""
    config_path = _write_station_config(tmp_path)
    departures = departure_series(count=12, station_id="gss")
    seed_departures(departures)
    client = client_factory(config_path)
    sessions = []
    try:
        session = client.websocket_connect("/ws/stations/gss")
        sessions.append(session)
        session.__enter__()
        message = session.receive_json()
    finally:
        _close_all(sessions)
    assert message["type"] == "snapshot"
    assert len(message["departures"]) == 12


def test_websocket_receives_update(
    tmp_path, client_factory, seed_departures, departure_series
):
    """REQ-018: a Redis update is pushed to the WebSocket client."""
    config_path = _write_station_config(tmp_path)
    departures = departure_series(count=1, station_id="gss")
    seed_departures(departures)
    client = client_factory(config_path)
    sessions = []
    try:
        session = client.websocket_connect("/ws/stations/gss")
        sessions.append(session)
        session.__enter__()
        snapshot = session.receive_json()
        assert snapshot["type"] == "snapshot"
        bus = _get_redis_bus(client)
        payload = {"departure_id": "test-departure-123", "line": "IR 13", "delay_seconds": 120}
        client.portal.call(bus.publish_change, "gss", payload)
        message = session.receive_json()
    finally:
        _close_all(sessions)
    assert message["type"] == "update"
    assert "test-departure-123" in json.dumps(message)


def test_websocket_unknown_station_closes_4404(client):
    """REQ-019: an unknown station closes the WebSocket with code 4404."""
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/stations/unknown") as ws:
            ws.receive_json()
    assert exc_info.value.code == 4404


def test_websocket_disconnect_cleans_up_subscription(
    tmp_path, client_factory, seed_departures, departure_series
):
    """REQ-020: after 10 clients disconnect, the Redis subscription count is 0."""
    config_path = _write_station_config(tmp_path)
    departures = departure_series(count=1, station_id="gss")
    seed_departures(departures)
    client = client_factory(config_path)
    bus = _get_redis_bus(client)
    sessions = []
    try:
        for _ in range(10):
            session = client.websocket_connect("/ws/stations/gss")
            sessions.append(session)
            session.__enter__()
            session.receive_json()
        assert bus.active_subscriptions == 1
        _close_all(sessions)
        _wait_for_no_subscriptions(client, bus)
        assert bus.active_subscriptions == 0
    finally:
        _close_all(sessions)


def test_websocket_many_clients_single_subscription(
    tmp_path, client_factory, seed_departures, departure_series
):
    """NFR-001: many simultaneous clients on one station hold at most one Redis subscription."""
    config_path = _write_station_config(tmp_path)
    departures = departure_series(count=1, station_id="gss")
    seed_departures(departures)
    client = client_factory(config_path)
    bus = _get_redis_bus(client)
    sessions = []
    try:
        for _ in range(20):
            session = client.websocket_connect("/ws/stations/gss")
            sessions.append(session)
            session.__enter__()
            session.receive_json()
        assert bus.active_subscriptions == 1
        _close_all(sessions)
        _wait_for_no_subscriptions(client, bus)
        assert bus.active_subscriptions == 0
    finally:
        _close_all(sessions)
