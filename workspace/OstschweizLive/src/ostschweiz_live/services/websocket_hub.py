"""WebSocket fan-out for live departure updates.

The hub keeps exactly one Redis subscription per station, no matter how many
browsers are connected to that station.  On connect the API route asks the hub
to send the REST-built snapshot as the first message; afterwards every Redis
update is forwarded to all ready clients of the station.

Requirements implemented here:
- REQ-017: snapshot is sent before any live update.
- REQ-018: Redis updates are pushed to all connected clients.
- REQ-019: unknown-station handling is done by the WebSocket route through
  ``DepartureBoardService.station_exists`` before calling ``connect``.
- REQ-020: subscriptions are refcounted and removed when the last client leaves.
- NFR-001: at most one Redis subscription per station and concurrent sends.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import WebSocket

from ostschweiz_live.services.board_service import DepartureBoardService
from ostschweiz_live.services.redis_bus import RedisBus

logger = logging.getLogger(__name__)

__all__ = ["WebSocketHub"]


class WebSocketHub:
    """Manage WebSocket clients and station-scoped Redis subscriptions.

    ``connections`` maps a unique client id to its WebSocket.  A client is
    registered for exactly one station.  ``clients_by_station`` maps a
    station id to the set of client ids connected to it, while
    ``subscription_refcounts`` records how many clients use the station's
    single Redis subscription.

    Updates that arrive before the snapshot has been sent are queued per
    client.  This keeps the snapshot as the first message (REQ-017) without
    losing a change that was published in the small window between the
    WebSocket connect and the snapshot send (REQ-018).
    """

    def __init__(
        self,
        board_service: DepartureBoardService,
        redis_bus: RedisBus,
        *,
        max_pending_updates: int = 100,
    ) -> None:
        self.board_service = board_service
        self.redis_bus = redis_bus

        # Public state described by the design/UML.
        self.connections: dict[str, WebSocket] = {}
        self.clients_by_station: dict[str, set[str]] = {}
        self.subscription_refcounts: dict[str, int] = {}

        # Internal bookkeeping.
        self._client_station: dict[str, str] = {}
        self._ready_clients: set[str] = set()
        self._pending_updates: dict[str, list[dict[str, Any]]] = {}
        self._max_pending_updates = max(1, int(max_pending_updates))
        self._lock = asyncio.Lock()

    async def connect(
        self,
        client_id: str,
        station_id: str,
        websocket: WebSocket,
    ) -> None:
        """Register a client and ensure the station has a Redis subscription.

        The first client of a station creates exactly one subscription through
        ``RedisBus.subscribe_station`` (REQ-020, NFR-001).  A subsequent client
        for the same station only increments the refcount.  If the same client
        id is reused on another station, the old registration is cleaned up
        first so no stale connection or subscription remains.
        """
        async with self._lock:
            existing_station = self._client_station.get(client_id)
            if existing_station is not None:
                if existing_station == station_id:
                    # Reconnect/rebind on the same station: replace the socket
                    # and require a fresh snapshot before live updates.
                    self.connections[client_id] = websocket
                    self._ready_clients.discard(client_id)
                    self._pending_updates.pop(client_id, None)
                    return

                self._detach_locked(client_id)
                if self.subscription_refcounts.get(existing_station, 0) == 0:
                    self.subscription_refcounts.pop(existing_station, None)
                    try:
                        await self.redis_bus.unsubscribe_station(existing_station)
                    except Exception:  # pragma: no cover - defensive cleanup
                        logger.exception(
                            "Failed to unsubscribe station %s while rebinding client %s",
                            existing_station,
                            client_id,
                        )

            self.connections[client_id] = websocket
            self._client_station[client_id] = station_id
            self.clients_by_station.setdefault(station_id, set()).add(client_id)
            self._ready_clients.discard(client_id)
            self._pending_updates.pop(client_id, None)

            count = self.subscription_refcounts.get(station_id, 0) + 1
            self.subscription_refcounts[station_id] = count

            if count == 1:
                try:
                    await self.redis_bus.subscribe_station(
                        station_id,
                        self.on_redis_message,
                    )
                except Exception:
                    # Roll back the registration so a failed subscription does
                    # not leave a phantom client behind.
                    self.connections.pop(client_id, None)
                    self._client_station.pop(client_id, None)
                    self._ready_clients.discard(client_id)
                    self._pending_updates.pop(client_id, None)
                    clients = self.clients_by_station.get(station_id)
                    if clients is not None:
                        clients.discard(client_id)
                        if not clients:
                            self.clients_by_station.pop(station_id, None)
                    self.subscription_refcounts.pop(station_id, None)
                    raise

        logger.debug("WebSocket client %s connected to station %s", client_id, station_id)

    async def disconnect(self, client_id: str, station_id: str) -> None:
        """Remove a client and drop the station subscription if it was last.

        The operation is idempotent.  If the caller supplies a station id that
        no longer matches the internal registration, the internal one wins so
        that no client or subscription can leak.
        """
        async with self._lock:
            actual_station = self._client_station.get(client_id)
            if actual_station is None:
                self.connections.pop(client_id, None)
                self._ready_clients.discard(client_id)
                self._pending_updates.pop(client_id, None)
                return

            # Use the stored station id.  ``station_id`` is accepted to match
            # the route's call signature and for symmetry with connect().
            del station_id

            self._detach_locked(client_id)
            if self.subscription_refcounts.get(actual_station, 0) == 0:
                self.subscription_refcounts.pop(actual_station, None)
                try:
                    await self.redis_bus.unsubscribe_station(actual_station)
                except Exception:  # pragma: no cover - defensive cleanup
                    logger.exception(
                        "Failed to unsubscribe station %s after last client left",
                        actual_station,
                    )

        logger.debug("WebSocket client %s disconnected from station %s", client_id, actual_station)

    async def send_snapshot(self, client_id: str, board: dict[str, Any]) -> None:
        """Send the REST-built board as the first message to a client.

        The message is a JSON object with ``type = 'snapshot'`` plus the board
        fields, including the ``departures`` array (REQ-017).  Only after the
        snapshot has been sent is the client marked ready and any queued live
        update flushed, preserving snapshot-before-update ordering.
        """
        async with self._lock:
            websocket = self.connections.get(client_id)
            station_id = self._client_station.get(client_id)

        if websocket is None or station_id is None:
            return

        if isinstance(board, dict):
            message = dict(board)
        else:
            message = {"departures": board}
        message["type"] = "snapshot"
        message.setdefault("station_id", station_id)

        try:
            await websocket.send_json(message)
        except Exception:
            logger.debug("Sending snapshot to client %s failed", client_id, exc_info=True)
            await self.disconnect(client_id, station_id)
            return

        async with self._lock:
            if self._client_station.get(client_id) != station_id:
                # The client was replaced or disconnected while the snapshot
                # was being sent.
                return
            self._ready_clients.add(client_id)
            pending = self._pending_updates.pop(client_id, [])

        for update in pending:
            try:
                await websocket.send_json(update)
            except Exception:
                logger.debug(
                    "Flushing queued update to client %s failed",
                    client_id,
                    exc_info=True,
                )
                await self.disconnect(client_id, station_id)
                return

    async def broadcast_update(self, station_id: str, message: dict[str, Any]) -> None:
        """Fan a Redis update out to all clients of one station (REQ-018).

        Clients that have not received their snapshot yet get the update
        queued instead.  Sends happen concurrently so a large number of
        clients on the same station do not serialize behind each other
        (NFR-001).
        """
        payload = self._build_update_payload(station_id, message)

        async with self._lock:
            client_ids = list(self.clients_by_station.get(station_id, ()))
            ready: list[tuple[str, WebSocket]] = []
            for client_id in client_ids:
                websocket = self.connections.get(client_id)
                if websocket is None:
                    continue
                if client_id in self._ready_clients:
                    ready.append((client_id, websocket))
                else:
                    queue = self._pending_updates.setdefault(client_id, [])
                    queue.append(payload)
                    if len(queue) > self._max_pending_updates:
                        del queue[: len(queue) - self._max_pending_updates]

        if not ready:
            return

        results = await asyncio.gather(
            *(self._safe_send(websocket, payload) for _, websocket in ready),
            return_exceptions=True,
        )

        for (client_id, _), result in zip(ready, results):
            if result is not True:
                await self.disconnect(client_id, station_id)

    async def on_redis_message(
        self,
        station_id: str,
        message: dict[str, Any],
    ) -> None:
        """RedisBus handler: forward one station message to clients (REQ-018)."""
        await self.broadcast_update(station_id, message)

    async def _safe_send(self, websocket: WebSocket, payload: dict[str, Any]) -> bool:
        """Send one JSON message; return False instead of raising on failure."""
        try:
            await websocket.send_json(payload)
            return True
        except Exception:
            logger.debug("WebSocket send failed", exc_info=True)
            return False

    def _detach_locked(self, client_id: str) -> str | None:
        """Remove a client and decrement its station refcount while locked."""
        station_id = self._client_station.pop(client_id, None)
        self.connections.pop(client_id, None)
        self._ready_clients.discard(client_id)
        self._pending_updates.pop(client_id, None)

        if station_id is None:
            return None

        clients = self.clients_by_station.get(station_id)
        if clients is not None:
            clients.discard(client_id)
            if not clients:
                self.clients_by_station.pop(station_id, None)

        count = self.subscription_refcounts.get(station_id, 0) - 1
        if count > 0:
            self.subscription_refcounts[station_id] = count
        else:
            self.subscription_refcounts.pop(station_id, None)

        return station_id

    @staticmethod
    def _build_update_payload(
        station_id: str,
        message: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the wire payload for a live update.

        Ingest publishes departure dictionaries.  Some producers may wrap the
        departure in a ``departure`` key; both shapes are flattened so clients
        always find ``departure_id`` and ``delay_seconds`` at the top level.
        """
        payload: dict[str, Any] = {"station_id": station_id}

        if isinstance(message, dict):
            nested = message.get("departure")
            if isinstance(nested, dict):
                payload.update(nested)
            payload.update(
                {
                    key: value
                    for key, value in message.items()
                    if key != "departure"
                }
            )
        else:
            payload["payload"] = message

        payload["station_id"] = station_id
        payload["type"] = "update"
        return payload
