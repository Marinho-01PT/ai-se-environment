"""Application factory wiring every backend component of the calendar app.

The factory is the single place where the object graph is assembled:

``EventRepository`` -> ``EventService`` / ``RecurrenceService`` -> ``ApiServer``
-> ``Flask`` application.

Requirement references:
- REQ-015: every start of the app opens the local SQLite database file through
  :class:`EventRepository` (and creates the schema on first use), so committed
  events survive page reloads, browser restarts and backend restarts.
- REQ-017: the very same factory is used by ``python -m calendar_app`` and by
  the Docker image started with ``docker compose up``; only the database path,
  host and port differ, and they are passed in (or read from the environment).
- NFR-006: the default host is the loopback address ``127.0.0.1`` so a directly
  started server is reachable from the local machine only. Inside the Docker
  container the host is overridden with ``0.0.0.0`` while the published port is
  still bound to ``127.0.0.1`` on the host by the compose file.
"""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from calendar_app.api.api_server import ApiServer
from calendar_app.persistence.event_repository import EventRepository
from calendar_app.services.event_service import EventService
from calendar_app.services.recurrence_service import RecurrenceService

__all__ = [
    "build_api_server",
    "create_app",
    "DEFAULT_DB_FILENAME",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "ENV_DB_PATH",
    "ENV_HOST",
    "ENV_PORT",
    "EXTENSION_KEY",
]

#: Default loopback binding used when the app runs directly (NFR-006).
DEFAULT_HOST: str = "127.0.0.1"

#: Default port of the local REST API and the static frontend.
DEFAULT_PORT: int = 8000

#: File name of the local SQLite database, relative to the working directory.
DEFAULT_DB_FILENAME: str = "calendar.db"

#: Environment variable holding the SQLite database file path (REQ-017).
ENV_DB_PATH: str = "CALENDAR_DB_PATH"

#: Environment variable overriding the bind host; Docker uses ``0.0.0.0``.
ENV_HOST: str = "CALENDAR_HOST"

#: Environment variable overriding the bind port.
ENV_PORT: str = "CALENDAR_PORT"

#: Key under which the wired components are published in ``app.extensions``.
EXTENSION_KEY: str = "calendar"


def _resolve_db_path(db_path: str | Path | None) -> Path:
    """Return the SQLite file path to use (REQ-015).

    An explicit ``db_path`` always wins; otherwise the ``CALENDAR_DB_PATH``
    environment variable is consulted and finally the default file name in the
    current working directory is used. No absolute path is ever hard-coded.
    """
    if db_path is not None:
        return Path(db_path).expanduser()

    env_value = os.environ.get(ENV_DB_PATH, "").strip()
    if env_value:
        return Path(env_value).expanduser()

    return Path(DEFAULT_DB_FILENAME)


def _resolve_host(host: str | None) -> str:
    """Return the bind host, defaulting to the loopback address (NFR-006)."""
    if host is not None and str(host).strip():
        return str(host).strip()

    env_value = os.environ.get(ENV_HOST, "").strip()
    if env_value:
        return env_value

    return DEFAULT_HOST


def _resolve_port(port: int | None) -> int:
    """Return the bind port, defaulting to 8000 (REQ-017)."""
    if port is not None:
        return int(port)

    env_value = os.environ.get(ENV_PORT, "").strip()
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            # An unusable value must not prevent the app from starting.
            return DEFAULT_PORT

    return DEFAULT_PORT


def _ensure_parent_directory(path: Path) -> None:
    """Create the database directory when it does not exist yet (REQ-015).

    Docker mounts the volume directory beforehand, but a directly started app
    with a nested path such as ``data/calendar.db`` needs the folder as well.
    The SQLite in-memory database has no parent directory.
    """
    if str(path) == ":memory:":
        return

    parent = path.parent
    if parent and str(parent) not in ("", ".") and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)


def _build_components(
    db_path: str | Path | None,
    host: str | None,
    port: int | None,
    static_folder: str | Path | None,
) -> tuple[EventRepository, EventService, ApiServer]:
    """Create the repository, the services and the API server (REQ-015)."""
    resolved_path = _resolve_db_path(db_path)
    _ensure_parent_directory(resolved_path)

    repository = EventRepository(resolved_path)
    # Create the schema on every start; the operation is idempotent and makes
    # an empty database file usable straight away (REQ-015).
    repository.init_schema()

    recurrence_service = RecurrenceService()
    event_service = EventService(repository, recurrence_service)

    api_server = ApiServer(
        event_service,
        host=_resolve_host(host),
        port=_resolve_port(port),
        static_folder=static_folder,
    )
    return repository, event_service, api_server


def build_api_server(
    db_path: str | Path | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    static_folder: str | Path | None = None,
) -> ApiServer:
    """Build a fully wired :class:`ApiServer` (REQ-017, NFR-006).

    Used by tests and by the entrypoint when it wants to call ``start()`` on
    the server object directly.
    """
    _repository, _event_service, api_server = _build_components(
        db_path, host, port, static_folder
    )
    return api_server


def create_app(
    db_path: str | Path | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    static_folder: str | Path | None = None,
) -> Flask:
    """Build the Flask application for tests and the entrypoint (REQ-015).

    The local SQLite database is opened through :class:`EventRepository`, the
    recurrence logic is provided by :class:`RecurrenceService` and the request
    handling lives in :class:`ApiServer`. The resulting Flask application is
    the same object the server serves, so tests can use ``app.test_client()``.

    The wired objects are published in ``app.extensions['calendar']`` (and the
    database path in ``app.config``) so the entrypoint and tests can inspect or
    reuse them.
    """
    repository, event_service, api_server = _build_components(
        db_path, host, port, static_folder
    )

    app = api_server._build_app()

    app.config["CALENDAR_DB_PATH"] = str(repository.db_path)
    app.config["CALENDAR_HOST"] = api_server.host
    app.config["CALENDAR_PORT"] = api_server.port
    app.extensions[EXTENSION_KEY] = {
        "repository": repository,
        "event_service": event_service,
        "api_server": api_server,
        "db_path": repository.db_path,
    }
    return app
