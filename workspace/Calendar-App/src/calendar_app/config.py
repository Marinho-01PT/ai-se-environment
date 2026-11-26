"""Configuration for the local calendar app.

All settings are read from environment variables on every call so that the
app can be started directly with ``python -m calendar_app`` (loopback only,
default port 8000) or inside Docker (bind 0.0.0.0 inside the container with
the port published only on the host loopback), see REQ-017 and NFR-006.

The SQLite database file is resolved from ``CALENDAR_DB_PATH`` and defaults
to a ``calendar.db`` file next to the ``calendar_app`` package, so committed
events survive browser and backend restarts (REQ-015, NFR-003).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final, TypedDict

#: Default bind address: loopback only, so the app is unreachable from other
#: devices on the network when run directly (NFR-006).
DEFAULT_HOST: Final[str] = "127.0.0.1"

#: Default HTTP port used both directly and inside Docker (REQ-017).
DEFAULT_PORT: Final[int] = 8000

#: Default location of the local SQLite file. Derived from this file's path
#: instead of an absolute constant so the app works from any working
#: directory (REQ-015).
DEFAULT_DB_PATH: Final[Path] = Path(__file__).resolve().parent.parent / "calendar.db"

#: Environment variable holding the bind address (Docker overrides it with
#: ``0.0.0.0``, see NFR-006).
ENV_HOST: Final[str] = "CALENDAR_HOST"

#: Environment variable holding the HTTP port (REQ-017).
ENV_PORT: Final[str] = "CALENDAR_PORT"

#: Environment variable holding the path of the SQLite database file in the
#: mounted volume (REQ-015, REQ-017).
ENV_DB_PATH: Final[str] = "CALENDAR_DB_PATH"

_MIN_PORT: Final[int] = 1
_MAX_PORT: Final[int] = 65535


class AppConfig(TypedDict):
    """Plain mapping of the resolved runtime settings.

    Attributes:
        host: Bind address for the Flask server.
        port: TCP port for the Flask server.
        db_path: Filesystem path of the SQLite database file.
    """

    host: str
    port: int
    db_path: str


def get_host() -> str:
    """Return the bind address for the API server.

    The default is the loopback address so that a direct run with
    ``python -m calendar_app`` is only reachable locally; Docker sets
    ``CALENDAR_HOST=0.0.0.0`` inside the container while the published port
    stays bound to the host loopback (NFR-006, REQ-017).

    Returns:
        The configured host, or ``DEFAULT_HOST`` when unset or blank.
    """
    raw = os.environ.get(ENV_HOST, "").strip()
    return raw or DEFAULT_HOST


def get_port() -> int:
    """Return the TCP port for the API server.

    Returns:
        The configured port, or ``DEFAULT_PORT`` when the variable is unset
        or blank.

    Raises:
        ValueError: If the configured value is not an integer or is outside
            the valid TCP port range.
    """
    raw = os.environ.get(ENV_PORT, "").strip()
    if not raw:
        return DEFAULT_PORT

    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PORT} must be an integer, got {raw!r}") from exc

    if not _MIN_PORT <= port <= _MAX_PORT:
        raise ValueError(
            f"{ENV_PORT} must be between {_MIN_PORT} and {_MAX_PORT}, got {port}"
        )
    return port


def get_db_path() -> str:
    """Return the path of the local SQLite database file.

    The path is used by ``EventRepository`` for every read and write, so the
    stored events survive a page reload and a backend restart (REQ-015). In
    Docker the variable points into the mounted volume (REQ-017).

    Returns:
        The configured database path with ``~`` expanded, or
        ``DEFAULT_DB_PATH`` when the variable is unset or blank.
    """
    raw = os.environ.get(ENV_DB_PATH, "").strip()
    if not raw:
        return str(DEFAULT_DB_PATH)
    return str(Path(raw).expanduser())


def load_config() -> AppConfig:
    """Resolve every runtime setting in one call.

    Returns:
        A mapping with the ``host``, ``port`` and ``db_path`` settings.

    Raises:
        ValueError: If ``CALENDAR_PORT`` holds an invalid value.
    """
    return AppConfig(host=get_host(), port=get_port(), db_path=get_db_path())
