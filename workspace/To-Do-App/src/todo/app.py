"""Application wiring for the todo command-line tool.

This module builds the object graph used by the CLI entrypoint and by tests:
a :class:`~todo.persistence.json_repository.JsonTaskRepository` for storage,
a :class:`~todo.services.task_service.TaskService` for the use cases and a
:class:`~todo.api.cli.Cli` for argument parsing and rendering.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Union

from todo.api.cli import Cli
from todo.persistence.json_repository import JsonTaskRepository
from todo.services.task_service import TaskService

__all__ = ["create_app"]

PathLike = Union[str, "os.PathLike[str]"]


def create_app(task_file: PathLike | None = None) -> SimpleNamespace:
    """Build and return the wired application container.

    The storage location is resolved by :class:`JsonTaskRepository`:
    ``task_file`` takes precedence, otherwise the ``TODO_FILE`` environment
    variable is used and finally ``~/.todo.json`` (REQ-013).

    A nonexistent task file is treated as an empty task list by the
    repository, so creating the app never fails merely because the file has
    not been written yet (REQ-015).  Every successful command persists its
    state through the repository before the CLI returns, which keeps tasks
    available in later process invocations (REQ-014).

    Args:
        task_file: Optional explicit path to the JSON task file.  Tests use
            this to point the application at a temporary file.  When it is
            ``None`` the repository applies its normal resolution rules.

    Returns:
        A namespace containing the wired ``repo``, ``service`` and ``cli``
        objects, the resolved ``path`` and a convenience ``run`` callable
        bound to the CLI.
    """

    if task_file is None:
        resolved_task_file: str | None = None
    else:
        resolved_task_file = os.fspath(task_file)

    repo = JsonTaskRepository(task_file=resolved_task_file)
    path = repo.resolve_path()

    service = TaskService(repo)
    cli = Cli(service)

    app: Any = SimpleNamespace(
        path=path,
        repo=repo,
        service=service,
        cli=cli,
    )
    # Convenience alias so callers may use either ``app.cli.run(...)`` or
    # ``app.run(...)`` without constructing the CLI again.
    app.run = cli.run
    return app
