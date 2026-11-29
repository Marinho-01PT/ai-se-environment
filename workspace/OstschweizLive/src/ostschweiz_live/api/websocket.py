from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ostschweiz_live.services.board_service import DepartureBoardService
from ostschweiz_live.services.websocket_hub import WebSocketHub

logger = logging.getLogger(__name__)

__all__ = [
    "WS_CLOSE_UNKNOWN_STATION",
    "WS_CLOSE_INTERNAL_ERROR",
    "configure_websocket_router",
    "create_websocket_router",
    "router",
    "websocket_router",
    "build_websocket_router",
]

# Close code required by REQ-019 for unknown station ids.
WS_CLOSE_UNKNOWN_STATION = 4404
WS_CLOSE_INTERNAL_ERROR = 1011

_hub_override: WebSocketHub | None = None
_board_service_override: DepartureBoardService | None = None


def _get_state_attr(obj: Any, names: tuple[str, ...]) -> Any:
    """Return the first non-None attribute from *names* on *obj*."""
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _resolve_hub(websocket: WebSocket) -> WebSocketHub:
    """Locate the application's WebSocketHub.

    The preferred wiring is ``app.state.websocket_hub``.  A few aliases and a
    ``app.state.core`` container are also accepted to keep the router easy to
    include from either the API or test application factories.
    """
    state = websocket.app.state
    hub = _get_state_attr(state, ("websocket_hub", "ws_hub", "hub", "websockets"))
    if hub is None:
        core = getattr(state, "core", None)
        if core is not None:
            hub = _get_state_attr(
                core, ("websocket_hub", "ws_hub", "hub", "websockets")
            )
    if hub is None:
        hub = _hub_override
    if hub is None:
        raise RuntimeError(
            "WebSocketHub is not configured on the application state; "
            "use create_websocket_router() or set app.state.websocket_hub"
        )
    return hub


def _resolve_board_service(websocket: WebSocket) -> DepartureBoardService:
    """Locate the application's DepartureBoardService."""
    state = websocket.app.state
    board_service = _get_state_attr(
        state, ("board_service", "departure_board_service", "board")
    )
    if board_service is None:
        core = getattr(state, "core", None)
        if core is not None:
            board_service = _get_state_attr(
                core, ("board_service", "departure_board_service", "board")
            )
    if board_service is None:
        board_service = _board_service_override
    if board_service is None:
        raise RuntimeError(
            "DepartureBoardService is not configured on the application state; "
            "use create_websocket_router() or set app.state.board_service"
        )
    return board_service


def configure_websocket_router(
    hub: WebSocketHub, board_service: DepartureBoardService
) -> None:
    """Bind dependencies for the module-level ``router``.

    This is an optional escape hatch for application factories that include
    ``router`` directly instead of building one with
    :func:`create_websocket_router`.
    """
    global _hub_override, _board_service_override
    _hub_override = hub
    _board_service_override = board_service


async def _build_snapshot(
    board_service: DepartureBoardService, station_id: str
) -> dict[str, Any]:
    """Build the REST-shaped departure board snapshot for one station (REQ-017).

    ``DepartureBoardService.get_departures`` is synchronous and performs
    blocking database work, so it is executed in a worker thread to keep the
    event loop responsive for all other WebSocket clients (NFR-001).
    """
    return await asyncio.to_thread(board_service.get_departures, station_id)


async def _serve_websocket(
    websocket: WebSocket,
    station_id: str,
    hub: WebSocketHub,
    board_service: DepartureBoardService,
) -> None:
    """Serve one station WebSocket connection.

    The flow for a configured station is:

    1. accept the ASGI WebSocket handshake,
    2. register the client with :class:`WebSocketHub`, which subscribes the
       station's Redis channel on the first client (REQ-018),
    3. build the current board through the REST read model and send it as the
       first message (REQ-017),
    4. keep the connection open, consuming the receive channel so that
       disconnects are noticed promptly, and finally remove the client
       (REQ-020).

    Unknown stations are rejected with close code 4404 (REQ-019).
    """
    # Reject unknown stations with the required close code (REQ-019).
    if not board_service.station_exists(station_id):
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_UNKNOWN_STATION)
        logger.info(
            "Rejected WebSocket connection for unknown station %s with close code %s",
            station_id,
            WS_CLOSE_UNKNOWN_STATION,
        )
        return

    client_id = uuid.uuid4().hex
    registered = False
    try:
        # The handshake must be completed by this coroutine: WebSocketHub.connect
        # only registers the client and manages the Redis subscription.
        await websocket.accept()

        # Register the client; the hub subscribes to the station channel on the
        # first client and refcounts further clients (REQ-018, NFR-001).
        await hub.connect(client_id, station_id, websocket)
        registered = True

        # Send the current board as the very first message (REQ-017).  The
        # snapshot is built from Postgres so it keeps working while the
        # upstream API is down (REQ-012).
        board = await _build_snapshot(board_service, station_id)
        await hub.send_snapshot(client_id, board)

        # Keep the connection open until the peer disconnects.  The browser SPA
        # does not need to send application messages, but we must consume the
        # ASGI receive channel to notice disconnects promptly (REQ-020).
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        logger.debug(
            "WebSocket client %s disconnected from station %s",
            client_id,
            station_id,
        )
    except Exception:
        logger.exception(
            "Unexpected WebSocket error for client %s on station %s",
            client_id,
            station_id,
        )
        if registered:
            try:
                await websocket.close(code=WS_CLOSE_INTERNAL_ERROR)
            except Exception:  # pragma: no cover - best-effort close
                logger.debug(
                    "Failed to close WebSocket for client %s",
                    client_id,
                    exc_info=True,
                )
    finally:
        # Always remove the client so refcounts and Redis subscriptions are
        # cleaned up, even when connect() or the snapshot failed part-way
        # (REQ-020).
        try:
            await hub.disconnect(client_id, station_id)
        except Exception:  # pragma: no cover - cleanup must never raise
            logger.exception(
                "Failed to clean up WebSocket client %s on station %s",
                client_id,
                station_id,
            )
        logger.debug(
            "WebSocket client %s removed from station %s",
            client_id,
            station_id,
        )


router = APIRouter()


@router.websocket("/ws/stations/{station_id}")
async def station_websocket(websocket: WebSocket, station_id: str) -> None:
    """WebSocket endpoint for the live departure board of one station.

    Unknown station ids are closed with 4404 (REQ-019).  For configured
    stations the first message is the current board snapshot (REQ-017) and
    subsequent Redis updates are pushed by the hub (REQ-018).
    """
    try:
        hub = _resolve_hub(websocket)
        board_service = _resolve_board_service(websocket)
    except Exception:
        logger.exception("WebSocket dependencies are not configured")
        await websocket.accept()
        await websocket.close(code=WS_CLOSE_INTERNAL_ERROR)
        return

    await _serve_websocket(websocket, station_id, hub, board_service)


def create_websocket_router(
    hub: WebSocketHub,
    board_service: DepartureBoardService,
    *,
    path: str = "/ws/stations/{station_id}",
) -> APIRouter:
    """Build a WebSocket router bound to explicit hub and board service.

    This is the preferred integration point for application factories that
    want to inject the wired components directly instead of relying on
    ``app.state`` lookups.
    """
    websocket_router_ = APIRouter()

    @websocket_router_.websocket(path)
    async def station_websocket_route(
        websocket: WebSocket, station_id: str
    ) -> None:
        """Serve the live departure board WebSocket for one station."""
        await _serve_websocket(websocket, station_id, hub, board_service)

    return websocket_router_


# Aliases kept intentionally small and stable for the application factory.
websocket_router = router
build_websocket_router = create_websocket_router
