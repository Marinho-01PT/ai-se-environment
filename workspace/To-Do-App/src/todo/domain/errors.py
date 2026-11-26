"""Domain errors for the todo command-line application.

Every failed command is reported through a :class:`TodoError` (or one of its
subclasses).  The CLI turns such an error into a message on stderr and a
non-zero process exit code (REQ-009, REQ-010, REQ-011, REQ-012, REQ-016).
"""

from __future__ import annotations

__all__ = [
    "TodoError",
    "ValidationError",
    "TaskNotFoundError",
    "StorageError",
]

DEFAULT_EXIT_CODE: int = 1


class TodoError(Exception):
    """Base class for all errors raised by the todo application.

    Carries the human readable ``message`` printed to the user and the
    ``exit_code`` the process must terminate with (REQ-010, REQ-016).
    """

    def __init__(self, message: str, exit_code: int = DEFAULT_EXIT_CODE) -> None:
        """Store the error message and the exit code for the failed command."""
        super().__init__(message)
        self.message: str = message
        self.exit_code: int = exit_code

    def to_message(self) -> str:
        """Return the message rendered for the user (exit code 1 on failure)."""
        return self.message

    def __str__(self) -> str:  # pragma: no cover - trivial delegation
        return self.message


class ValidationError(TodoError):
    """Invalid user input: blank title, bad id or a delete without ``--yes``.

    Used for REQ-009 (missing confirmation flag), REQ-011 (invalid titles) and
    REQ-012 (missing or non-numeric task id).  Always exits with code 1.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, DEFAULT_EXIT_CODE)
        self.message = message


class TaskNotFoundError(TodoError):
    """A command addressed a task id that does not exist (REQ-010).

    The message always names the offending id so the user can correct the
    invocation, and the stored data is left untouched.
    """

    def __init__(self, task_id: int) -> None:
        self.task_id: int = task_id
        super().__init__(f"Task {task_id} not found", DEFAULT_EXIT_CODE)
        self.message = f"Task {task_id} not found"
        self.task_id = task_id


class StorageError(TodoError):
    """The task file is corrupt or could not be written (REQ-016, NFR-003).

    The message always names the task file ``path``.  Raising this error never
    modifies the existing file: a corrupt file is reported and left byte for
    byte unchanged, and a failed atomic write leaves the previous contents in
    place.
    """

    def __init__(self, path: str, message: str | None = None) -> None:
        self.path: str = path
        if message is None:
            rendered = f"Could not read task file: {path}"
        elif path and path not in message:
            rendered = f"{message}: {path}"
        else:
            rendered = message
        super().__init__(rendered, DEFAULT_EXIT_CODE)
        self.path = path
        self.message = rendered
