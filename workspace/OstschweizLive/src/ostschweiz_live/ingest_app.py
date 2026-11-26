"""FastAPI application factory for the OstschweizLive ingest-service container.

The ingest container has a deliberately small HTTP surface: only ``GET /health``
is exposed (REQ-033).  The real work happens in the lifespan handler, which
starts ``IngestService.run()`` as an asyncio task and cancels it on shutdown.
``IngestService.run()`` itself schedules the retention job, so no extra
container or scheduler process is required (NFR-009).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ostschweiz_live.wiring import CoreComponents, build_core

logger = logging.getLogger(__name__)

__all__ = ["create_ingest_app"]


def create_ingest_app(
    database_url: str,
    station_config_path: str | None = None,
    redis_url: str | None = None,
) -> FastAPI:
    """Build the ingest-service FastAPI application.

    The function wires all shared components through :func:`build_core`, so the
    ingest container uses exactly the same station configuration, normalizer,
    repositories and Redis bus as the API container.  The lifespan starts one
    long-running ingest task which polls every configured station every 30
    seconds (REQ-001), isolates per-station failures (REQ-011) and schedules
    retention (NFR-009).

    Args:
        database_url: Postgres or SQLite URL used for durable state.
        station_config_path: Optional path to the mounted station config file.
        redis_url: Optional Redis URL; an empty value selects the in-process bus.

    Returns:
        A configured :class:`fastapi.FastAPI` instance.
    """

    core: CoreComponents = build_core(
        database_url,
        station_config_path,
        redis_url,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Start and stop the ingest loop around the application lifetime.

        ``IngestService.run()`` creates one polling task per station and a
        retention task, so starting it here is enough for the whole ingest
        container.  Cancelling the parent task on shutdown lets the service
        release its per-station tasks cleanly.
        """

        ingest_task = asyncio.create_task(
            core.ingest_service.run(),
            name="ostschweiz-live-ingest",
        )
        logger.info("OstschweizLive ingest loop started")

        try:
            yield
        finally:
            if not ingest_task.done():
                ingest_task.cancel()

            try:
                await ingest_task
            except asyncio.CancelledError:
                logger.info("OstschweizLive ingest loop cancelled")
            except Exception:
                # A crash in the loop must not prevent resource cleanup, but it
                # should be visible in the container logs (NFR-005).
                logger.exception("OstschweizLive ingest loop terminated unexpectedly")

            with contextlib.suppress(Exception):
                await core.aclose()

            logger.info("OstschweizLive ingest resources released")

    app = FastAPI(
        title="OstschweizLive Ingest Service",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Expose the wired objects for tests, health checks and operational tooling.
    app.state.core = core
    app.state.ingest_service = core.ingest_service
    app.state.health_service = core.health_service

    @app.get("/health")
    async def health() -> JSONResponse:
        """Report Postgres and Redis reachability for the ingest container.

        Returns HTTP 200 with ``status = "ok"`` when both dependencies are
        reachable and HTTP 503 with ``status = "degraded"`` otherwise
        (REQ-033).  The probe deliberately uses the thin ``DependencyProbe``
        instead of the query repositories so health checks stay cheap and
        cannot be affected by repository state.
        """

        try:
            payload = core.health_service.check()
        except Exception:
            logger.exception("Health check failed")
            payload = {
                "status": "degraded",
                "dependencies": {
                    "postgres": "down",
                    "redis": "down",
                },
            }

        status_code = 200 if payload.get("status") == "ok" else 503
        return JSONResponse(status_code=status_code, content=payload)

    return app
