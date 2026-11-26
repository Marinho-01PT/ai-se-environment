from __future__ import annotations

import logging
from typing import Any, Iterator

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from ostschweiz_live.services.board_service import (
    DEFAULT_STATS_HOURS,
    MAX_STATS_HOURS,
    DepartureBoardService,
)
from ostschweiz_live.services.health_service import HealthService

logger = logging.getLogger(__name__)

__all__ = ["router", "get_board_service", "get_health_service"]

router = APIRouter(tags=["public"])


def _iter_state_containers(state: Any) -> Iterator[Any]:
    """Yield the application state and common component containers."""
    yield state
    for attribute in ("components", "core", "container"):
        container = getattr(state, attribute, None)
        if container is not None:
            yield container


def _resolve_board_service(request: Request) -> DepartureBoardService:
    """Find the DepartureBoardService wired onto the application state."""
    for container in _iter_state_containers(request.app.state):
        for attribute in ("board_service", "departure_board_service", "board"):
            service = getattr(container, attribute, None)
            if service is not None and hasattr(service, "get_departures"):
                return service
    raise RuntimeError("DepartureBoardService is not configured on the application state")


def _resolve_health_service(request: Request) -> HealthService:
    """Find the HealthService wired onto the application state."""
    for container in _iter_state_containers(request.app.state):
        for attribute in ("health_service", "health"):
            service = getattr(container, attribute, None)
            if service is not None and hasattr(service, "check"):
                return service
    for container in _iter_state_containers(request.app.state):
        for attribute in ("probe", "dependency_probe", "health_service", "health"):
            probe = getattr(container, attribute, None)
            if (
                probe is not None
                and hasattr(probe, "ping_postgres")
                and hasattr(probe, "ping_redis")
            ):
                return HealthService(probe)
    raise RuntimeError("HealthService is not configured on the application state")


def get_board_service(request: Request) -> DepartureBoardService:
    """FastAPI dependency returning the read-model service."""
    return _resolve_board_service(request)


def get_health_service(request: Request) -> HealthService:
    """FastAPI dependency returning the health service."""
    return _resolve_health_service(request)


def _station_not_found(station_id: str) -> JSONResponse:
    """Build the 404 response for an unknown station id (REQ-015)."""
    return JSONResponse(
        status_code=404,
        content={"error": f"Unknown station id: {station_id}"},
    )


def _dependency_ok(value: Any) -> bool:
    """Interpret a dependency status value as healthy or unhealthy."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {
            "ok",
            "up",
            "healthy",
            "reachable",
            "true",
            "yes",
            "1",
        }
    if isinstance(value, dict):
        status = value.get("status", value.get("ok"))
        if isinstance(status, bool):
            return status
        if isinstance(status, str):
            return status.strip().lower() in {
                "ok",
                "up",
                "healthy",
                "reachable",
                "true",
                "yes",
                "1",
            }
        if value.get("error"):
            return False
        return True
    return True


def _health_status_code(payload: Any) -> int:
    """Map a health payload to HTTP 200 or 503 (REQ-033)."""
    if not isinstance(payload, dict):
        return 200
    if payload.get("error"):
        return 503
    dependencies = payload.get("dependencies")
    if isinstance(dependencies, dict):
        for value in dependencies.values():
            if not _dependency_ok(value):
                return 503
    for key in ("postgres", "redis"):
        value = payload.get(key)
        if value is not None and not _dependency_ok(value):
            return 503
    status = payload.get("status")
    if isinstance(status, str):
        if status.strip().lower() in {"ok", "healthy", "up"}:
            return 200
        return 503
    return 200


@router.get("/stations", response_model=list[dict[str, str]])
def list_stations(
    board: DepartureBoardService = Depends(get_board_service),
) -> list[dict[str, str]]:
    """List all configured stations (REQ-013)."""
    return [
        {"id": str(station.id), "name": str(station.name)}
        for station in board.list_stations()
    ]


@router.get("/stations/{station_id}/departures")
def get_departures(
    station_id: str,
    board: DepartureBoardService = Depends(get_board_service),
) -> Any:
    """Return the upcoming departure board for a station (REQ-012, REQ-014, REQ-015)."""
    if not board.station_exists(station_id):
        return _station_not_found(station_id)
    try:
        return board.get_departures(station_id)
    except (KeyError, LookupError):
        return _station_not_found(station_id)


@router.get("/stats/delays")
def get_delay_stats(
    station: str | None = Query(default=None, description="Optional station id filter"),
    hours: int = Query(
        default=DEFAULT_STATS_HOURS,
        ge=1,
        le=MAX_STATS_HOURS,
        description="Number of hours to include",
    ),
    board: DepartureBoardService = Depends(get_board_service),
) -> list[dict[str, Any]]:
    """Return hourly delay statistics (REQ-016)."""
    station_filter = station.strip() if station and station.strip() else None
    return board.get_delay_stats(station_filter, hours)


@router.get("/health")
def health(
    health_service: HealthService = Depends(get_health_service),
) -> JSONResponse:
    """Return dependency health for this container (REQ-033)."""
    try:
        payload = health_service.check()
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.exception("Health check failed")
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "error": str(exc)},
        )
    return JSONResponse(status_code=_health_status_code(payload), content=payload)
