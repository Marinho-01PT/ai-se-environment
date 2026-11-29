"""FastAPI application factory for the OstschweizLive api-service container.

This module wires the read model (stations, departure boards, delay statistics,
health) and the WebSocket hub through :func:`ostschweiz_live.wiring.build_core`,
registers the public REST router (REQ-012, REQ-013, REQ-014, REQ-015, REQ-016,
REQ-033) and the per-station WebSocket router (REQ-017, REQ-019), and mounts the
static single-page app that the rider loads (REQ-021, REQ-026).

The api-service never starts ``IngestService.run()``: polling belongs to the
ingest-service container.  Because Postgres is the durable last-known-state
store, every REST endpoint keeps answering HTTP 200 while the upstream API is
down (REQ-012, NFR-004).
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ostschweiz_live.api.rest import router as rest_router
from ostschweiz_live.api.websocket import configure_websocket_router
from ostschweiz_live.api.websocket import router as websocket_router
from ostschweiz_live.wiring import CoreComponents, build_core

logger = logging.getLogger(__name__)

__all__ = ["create_app", "STATIC_DIR", "DEFAULT_SQLITE_URL"]

#: Directory holding the static single-page app (``index.html``, ``app.js``, ...).
#: Resolved relative to this module so the container needs no absolute paths.
STATIC_DIR: Path = Path(__file__).resolve().parent / "static"

#: Fallback database URL used only when neither the argument nor the environment
#: provides one (keeps local development and tests runnable without Postgres).
DEFAULT_SQLITE_URL: str = "sqlite:///ostschweiz_live.db"

#: Application metadata surfaced in the OpenAPI document.
APP_TITLE: str = "OstschweizLive API"
APP_VERSION: str = "1.0.0"


def _resolve_database_url(database_url: str | None) -> str:
    """Return the database URL to use, falling back to the environment."""
    if database_url:
        return database_url
    from_env = os.environ.get("DATABASE_URL")
    if from_env:
        return from_env
    return DEFAULT_SQLITE_URL


def _resolve_station_config_path(station_config_path: str | None) -> str | None:
    """Return the mounted station configuration path (REQ-027)."""
    if station_config_path:
        return station_config_path
    return os.environ.get("STATION_CONFIG_PATH") or None


def _resolve_redis_url(redis_url: str | None) -> str | None:
    """Return the Redis URL; ``None`` lets the bus fall back to the in-process bus."""
    if redis_url is not None:
        return redis_url
    return os.environ.get("REDIS_URL") or None


def _publish_state(app: FastAPI, core: CoreComponents) -> None:
    """Expose the wired components on ``app.state`` for the routers.

    ``ostschweiz_live.api.rest`` resolves its dependencies from the application
    state, so every attribute a route may ask for is published here.
    """
    app.state.core = core
    app.state.components = core
    app.state.database = core.database
    app.state.station_config = core.station_config
    app.state.stations = core.stations
    app.state.normalizer = core.normalizer
    app.state.departure_repository = core.departure_repository
    app.state.delay_stats_repository = core.delay_stats_repository
    app.state.redis_bus = core.redis_bus
    app.state.board_service = core.board_service
    app.state.departure_board_service = core.board_service
    app.state.websocket_hub = core.websocket_hub
    app.state.hub = core.hub
    app.state.health_service = core.health_service
    app.state.dependency_probe = core.dependency_probe
    app.state.breaker = core.breaker
    app.state.stationboard_client = core.stationboard_client


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Close the shared resources (database pool, Redis clients) on shutdown."""
    logger.info("api-service starting up")
    try:
        yield
    finally:
        core: CoreComponents | None = getattr(app.state, "core", None)
        if core is not None:
            try:
                await core.aclose()
            except Exception:  # pragma: no cover - shutdown must never raise
                logger.exception("error while closing api-service resources")
        logger.info("api-service stopped")


def create_app(
    database_url: str | None = None,
    station_config_path: str | None = None,
    redis_url: str | None = None,
    *,
    board_limit: int | None = None,
    stale_after_seconds: int | None = None,
    upstream_base_url: str | None = None,
    request_timeout_seconds: float | None = None,
) -> FastAPI:
    """Build the api-service FastAPI application.

    Parameters
    ----------
    database_url:
        Postgres (``postgresql://``) or SQLite (``sqlite:///``) URL.  When
        omitted the ``DATABASE_URL`` environment variable is used.
    station_config_path:
        Path of the mounted station configuration file (REQ-027).  When omitted
        the ``STATION_CONFIG_PATH`` environment variable is used and the
        built-in default station list applies when nothing is configured.
    redis_url:
        Redis URL used for pub/sub fan-out; empty/``None`` selects the
        in-process bus fallback.

    The returned app serves the read model only; it never starts the ingest
    poll loop (that is the ingest-service container's job).
    """
    resolved_database_url = _resolve_database_url(database_url)
    resolved_config_path = _resolve_station_config_path(station_config_path)
    resolved_redis_url = _resolve_redis_url(redis_url)

    build_kwargs: dict[str, Any] = {}
    if board_limit is not None:
        build_kwargs["board_limit"] = board_limit
    if stale_after_seconds is not None:
        build_kwargs["stale_after_seconds"] = stale_after_seconds
    if upstream_base_url is not None:
        build_kwargs["upstream_base_url"] = upstream_base_url
    if request_timeout_seconds is not None:
        build_kwargs["request_timeout_seconds"] = request_timeout_seconds

    core: CoreComponents = build_core(
        resolved_database_url,
        resolved_config_path,
        resolved_redis_url,
        **build_kwargs,
    )

    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        lifespan=_lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )
    _publish_state(app, core)

    # REST read model: GET /stations, /stations/{id}/departures, /stats/delays,
    # /health (REQ-012 .. REQ-016, REQ-033).  Registered before the static mount
    # so that API paths always win over the SPA catch-all.
    app.include_router(rest_router)

    # WebSocket fan-out for one station per connection (REQ-017, REQ-019).  The
    # router resolves its hub and board service through the configured overrides.
    configure_websocket_router(core.websocket_hub, core.board_service)
    app.include_router(websocket_router)

    # Static single-page app served from the package directory (REQ-021, REQ-026).
    if STATIC_DIR.is_dir():
        app.mount(
            "/",
            StaticFiles(directory=str(STATIC_DIR), html=True),
            name="static",
        )
        logger.info("mounted static SPA from %s", STATIC_DIR)
    else:  # pragma: no cover - only when the package is shipped without assets
        logger.warning("static directory %s is missing; SPA is not served", STATIC_DIR)

    logger.info(
        "api-service wired with %d configured station(s), database=%s, redis=%s",
        len(core.stations),
        _safe_url(resolved_database_url),
        _safe_url(resolved_redis_url) if resolved_redis_url else "in-process",
    )
    return app


def _safe_url(url: str | None) -> str:
    """Return a loggable URL with any password credentials masked."""
    if not url:
        return "<none>"
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    if not rest:
        return url
    credentials, _, host = rest.rpartition("@")
    if ":" in credentials:
        user, _, _password = credentials.partition(":")
        return f"{scheme}://{user}:***@{host}"
    return f"{scheme}://{credentials}@{host}"
