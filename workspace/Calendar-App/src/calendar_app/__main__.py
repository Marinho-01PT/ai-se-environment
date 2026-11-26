"""Module entrypoint for the local calendar application.

Run the whole app with ``python -m calendar_app``. The entrypoint reads the host,
port and SQLite database path from the environment (see
:mod:`calendar_app.config`), builds the Flask application through
:func:`calendar_app.app.create_app` and starts the built-in WSGI server.

Requirements:
    REQ-017: the very same entrypoint starts the complete app, either directly
        with ``python -m calendar_app`` or inside the Docker container started by
        ``docker compose up``.
    NFR-006: when run directly the server binds to 127.0.0.1 (the config
        default); in Docker ``CALENDAR_HOST`` is overridden to 0.0.0.0 inside the
        container while the port is published only on the host loopback
        127.0.0.1:8000, so the app is reachable only from the local machine.
"""

from __future__ import annotations

import sys
from typing import Final

from calendar_app.app import create_app
from calendar_app.config import load_config

_STARTUP_MESSAGE: Final[str] = (
    "Calendar app listening on http://{host}:{port} (database: {db_path})"
)
_STOP_MESSAGE: Final[str] = "Calendar app stopped."
_ERROR_MESSAGE: Final[str] = "Failed to start the calendar app on {host}:{port}: {error}"


def main() -> int:
    """Start the calendar web application and block until it is stopped.

    Configuration is taken exclusively from the environment through
    :func:`calendar_app.config.load_config`, which supplies the loopback host
    ``127.0.0.1``, the port ``8000`` and the local SQLite file path unless the
    ``CALENDAR_HOST``, ``CALENDAR_PORT`` and ``CALENDAR_DB_PATH`` environment
    variables override them (REQ-017, NFR-006).

    Returns:
        ``0`` when the server was stopped normally, ``1`` when it could not be
        started (for example because the port is already in use).
    """
    settings = load_config()
    host = settings["host"]
    port = settings["port"]
    db_path = settings["db_path"]

    app = create_app(db_path, host=host, port=port)

    print(
        _STARTUP_MESSAGE.format(host=host, port=port, db_path=db_path),
        file=sys.stderr,
        flush=True,
    )

    try:
        # The app is a single-user, single-process server (see the assumptions):
        # requests are handled sequentially and the reloader is disabled so that
        # exactly one process owns the SQLite database and the port.
        app.run(
            host=host,
            port=port,
            debug=False,
            use_reloader=False,
            threaded=False,
        )
    except KeyboardInterrupt:
        print(_STOP_MESSAGE, file=sys.stderr, flush=True)
        return 0
    except OSError as error:
        print(
            _ERROR_MESSAGE.format(host=host, port=port, error=error),
            file=sys.stderr,
            flush=True,
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
