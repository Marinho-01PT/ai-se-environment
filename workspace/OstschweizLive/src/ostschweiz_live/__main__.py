"""Module entrypoint for the OstschweizLive service containers.

``python -m ostschweiz_live api`` starts the read-only REST/WebSocket API
container and ``python -m ostschweiz_live ingest`` starts the ingest container
that polls the upstream stationboard API. Both containers share this package but
run as separate processes, so the compose file only has to change the single
positional argument (REQ-026).

The module performs no work at import time: everything happens inside
:func:`main`, which keeps container start-up fast (NFR-007) and lets the same
image run both services. The health endpoint of each container (REQ-033) is
registered by the app factories (:func:`create_app` /
:func:`create_ingest_app`); this entrypoint only selects and starts them.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import TYPE_CHECKING, Sequence

import uvicorn

from ostschweiz_live.app import create_app
from ostschweiz_live.config import (
    DEFAULT_API_PORT,
    DEFAULT_INGEST_PORT,
    VALID_MODES,
    Settings,
    get_settings,
)
from ostschweiz_live.ingest_app import create_ingest_app

if TYPE_CHECKING:  # pragma: no cover - typing only
    from fastapi import FastAPI

__all__ = ["main"]

LOGGER = logging.getLogger("ostschweiz_live")
PROGRAM_NAME = "python -m ostschweiz_live"
DEFAULT_LOG_LEVEL = "info"
LOG_LEVELS: tuple[str, ...] = ("critical", "error", "warning", "info", "debug", "trace")
PORT_ENV_VAR = "PORT"

# uvicorn understands "trace" as well, but Python's logging module does not.
_LOG_LEVEL_VALUES: dict[str, int] = {
    "critical": logging.CRITICAL,
    "error": logging.ERROR,
    "warning": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
    "trace": logging.DEBUG,
}


def _configure_logging(level: str) -> None:
    """Configure the process-wide log format once for either container."""
    logging.basicConfig(
        level=_LOG_LEVEL_VALUES.get(level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )


def _default_port(mode: str) -> int:
    """Return the conventional port of the requested container."""
    return DEFAULT_API_PORT if mode == "api" else DEFAULT_INGEST_PORT


def _resolve_port(mode: str, settings: Settings, override: int | None) -> int:
    """Pick the bind port: CLI flag > explicit environment value > default.

    The API container listens on ``DEFAULT_API_PORT`` and the ingest container on
    ``DEFAULT_INGEST_PORT`` unless the operator overrides the port through the
    ``PORT`` environment variable or the ``--port`` flag.
    """
    if override is not None:
        return override
    if os.environ.get(PORT_ENV_VAR) or settings.port != DEFAULT_API_PORT:
        return settings.port
    return _default_port(mode)


def _redact(url: str) -> str:
    """Hide credentials of a database URL before it is written to the log."""
    if not url or "@" not in url:
        return url
    scheme_end = url.find("://")
    at_index = url.rfind("@")
    if scheme_end < 0 or at_index < scheme_end:
        return url
    return f"{url[: scheme_end + 3]}***{url[at_index:]}"


def _build_app(settings: Settings, mode: str) -> "FastAPI":
    """Build the ASGI application for the requested container (REQ-026).

    ``api`` builds the read model plus WebSocket hub and never starts the ingest
    poll loop; ``ingest`` builds the minimal app whose lifespan runs the poll
    loop and the scheduled retention job.
    """
    if mode == "api":
        return create_app(
            database_url=settings.database_url,
            station_config_path=settings.station_config_path,
            redis_url=settings.redis_url,
            upstream_base_url=settings.upstream_base_url,
            request_timeout_seconds=settings.request_timeout_seconds,
        )
    return create_ingest_app(
        database_url=settings.database_url,
        station_config_path=settings.station_config_path,
        redis_url=settings.redis_url,
    )


def _build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for the module entrypoint."""
    parser = argparse.ArgumentParser(
        prog=PROGRAM_NAME,
        description=(
            "Start one OstschweizLive service container. 'api' serves the "
            "read-only REST API, the WebSocket feed and the SPA; 'ingest' polls "
            "the upstream stationboard API and writes to Postgres."
        ),
        epilog=(
            "Configuration is read from the environment (DATABASE_URL, "
            "REDIS_URL, STATION_CONFIG_PATH, PORT, ...). The station list is "
            "loaded from the mounted configuration file (REQ-027)."
        ),
    )
    parser.add_argument(
        "mode",
        choices=list(VALID_MODES),
        help="Which service to run.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind address; defaults to HOST from the environment or 0.0.0.0.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "Bind port; defaults to PORT from the environment or 8000 for "
            "api and 8001 for ingest."
        ),
    )
    parser.add_argument(
        "--log-level",
        default=DEFAULT_LOG_LEVEL,
        choices=list(LOG_LEVELS),
        help="Log verbosity (default: %(default)s).",
    )
    parser.add_argument(
        "--no-access-log",
        action="store_true",
        help="Disable uvicorn's per-request access log.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested container and return the process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    mode: str = args.mode

    try:
        settings = get_settings(mode=mode)
    except Exception as exc:  # noqa: BLE001 - surfaced to the container operator
        LOGGER.error("Invalid configuration for mode %r: %s", mode, exc)
        return 2

    host = args.host or settings.host
    port = _resolve_port(mode, settings, args.port)

    try:
        app = _build_app(settings, mode)
    except Exception:  # noqa: BLE001 - fail fast with a readable log line
        LOGGER.exception("Failed to build the %s application", mode)
        return 1

    LOGGER.info(
        "Starting OstschweizLive %s service on http://%s:%d "
        "(database=%s, redis=%s, stations=%s)",
        mode,
        host,
        port,
        _redact(settings.database_url),
        "enabled" if settings.redis_enabled else "in-process",
        settings.station_config_path,
    )

    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level=args.log_level,
            access_log=not args.no_access_log,
        )
    except KeyboardInterrupt:  # pragma: no cover - interactive shutdown
        LOGGER.info("Received interrupt, stopping %s service", mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
