"""Command-line entrypoint for the ``todo`` application.

Running ``python -m todo <command>`` builds the application container, resolves
the storage location (REQ-013) and hands the process arguments to the CLI,
exiting with the code the CLI returns so every successful state change has
already been persisted before the process ends (REQ-014).

Only the Python standard library is used (NFR-002).
"""

from __future__ import annotations

import os
import sys

from todo.app import create_app

__all__ = ["DEFAULT_TASK_FILE", "TODO_FILE_ENV_VAR", "main", "resolve_task_file"]

#: Environment variable overriding the storage location (REQ-013).
TODO_FILE_ENV_VAR = "TODO_FILE"

#: Default storage location used when the environment variable is unset (REQ-013).
DEFAULT_TASK_FILE = "~/.todo.json"


def resolve_task_file(environ: dict[str, str] | None = None) -> str | None:
    """Return the task file path configured through the environment (REQ-013).

    ``TODO_FILE`` takes precedence when it is set to a non-empty value; the
    user home marker is expanded so ``~`` works on every platform.  ``None`` is
    returned when the variable is unset or blank, which tells the application
    factory to fall back to its own default (``~/.todo.json``).
    """
    values = os.environ if environ is None else environ
    raw = values.get(TODO_FILE_ENV_VAR)
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    return os.path.expanduser(raw)


def main(argv: list[str] | None = None) -> int:
    """Build the application and run the CLI for ``argv``.

    Returns the process exit code: ``0`` for a successful command and ``1`` for
    any validation, unknown-id or storage failure (REQ-013, REQ-014).
    """
    arguments = list(sys.argv[1:] if argv is None else argv)

    app = create_app(resolve_task_file())
    cli = getattr(app, "cli", None)
    if cli is None:  # pragma: no cover - the factory always wires the CLI
        print("todo: internal error: application is not wired with a CLI", file=sys.stderr)
        return 1
    return int(cli.run(arguments))


if __name__ == "__main__":
    sys.exit(main())
