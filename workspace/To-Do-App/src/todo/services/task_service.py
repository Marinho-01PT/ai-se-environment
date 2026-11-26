"""Task service for the todo application.

This module contains the command logic of the application: it validates user
input, enforces task-id and delete-confirmation rules, coordinates persistence
through :class:`JsonTaskRepository`, and returns domain objects to the CLI.
"""

from __future__ import annotations

from todo.domain.errors import TaskNotFoundError, ValidationError
from todo.domain.task import FILTER_ALL, FILTER_DONE, FILTER_OPEN, Task
from todo.persistence.json_repository import JsonTaskRepository

__all__ = ["TaskService"]


class TaskService:
    """Application service implementing the todo use cases.

    The service loads tasks from the repository for every command, applies the
    requested state change and writes the complete task list back before
    returning.  All validation errors and unknown-id errors are raised as
    :class:`TodoError` subclasses so the CLI can render them with exit code 1.
    """

    def __init__(self, repo: JsonTaskRepository) -> None:
        """Create the service around a JSON task repository."""
        self._repo = repo

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def create_task(self, title: str) -> Task:
        """Create and persist a new task (REQ-001, REQ-011, REQ-017, REQ-018).

        The title is validated before an id is consumed.  The repository is
        asked for the next never-reused id, and the complete list plus the
        updated counter is written before the task is returned.  A corrupt task
        file raises :class:`StorageError` from ``load`` and is left untouched.
        """
        tasks = self._repo.load()

        # Validate first so a rejected title does not consume an id (REQ-011).
        Task.validate_title(title)

        new_id = self._repo.allocate_id()
        task = Task(new_id, title)
        tasks.append(task)
        self._persist(tasks)
        return task

    def list_tasks(self, filter_flag: str = FILTER_ALL) -> list[Task]:
        """Return tasks matching ``filter_flag`` (REQ-002, REQ-003, REQ-004).

        ``all`` returns every task, ``open`` only tasks with ``done=False`` and
        ``done`` only completed tasks.  Filtering is linear in the number of
        stored tasks, which keeps listing 1,000 tasks well below the required
        one second (NFR-001).
        """
        if filter_flag not in (FILTER_ALL, FILTER_OPEN, FILTER_DONE):
            raise ValidationError(f"Unknown list filter: {filter_flag}")

        tasks = self._repo.load()
        return [task for task in tasks if task.matches(filter_flag)]

    def mark_done(self, task_id: int) -> Task:
        """Mark task ``task_id`` as done and persist it (REQ-005, REQ-010).

        Marking an already-done task is idempotent and still exits successfully.
        A missing id raises a :class:`ValidationError` stating that a task id is
        required, a non-integer id raises one stating the id must be an integer
        (REQ-012), and an unknown integer id raises :class:`TaskNotFoundError`
        (REQ-010); none of them writes data.
        """
        task_id = self._validate_task_id(task_id)
        tasks = self._repo.load()
        task = self._find_task(tasks, task_id)
        task.set_done(True)
        self._persist(tasks)
        return task

    def mark_open(self, task_id: int) -> Task:
        """Mark task ``task_id`` as open again (REQ-006, REQ-010, REQ-012).

        Marking an already-open task is idempotent.  A missing or non-integer id
        raises :class:`ValidationError` (REQ-012); an unknown integer id raises
        :class:`TaskNotFoundError` (REQ-010) without modifying the task file.
        """
        task_id = self._validate_task_id(task_id)
        tasks = self._repo.load()
        task = self._find_task(tasks, task_id)
        task.set_done(False)
        self._persist(tasks)
        return task

    def edit_title(self, task_id: int, new_title: str) -> Task:
        """Replace the title of task ``task_id`` (REQ-007, REQ-010, REQ-011).

        The id is validated, then the task is located before the title is
        validated, so an unknown id is reported as such.  ``Task.set_title``
        validates the new title; if it rejects the value the stored task and
        file remain unchanged.
        """
        task_id = self._validate_task_id(task_id)
        tasks = self._repo.load()
        task = self._find_task(tasks, task_id)
        task.set_title(new_title)
        self._persist(tasks)
        return task

    def delete_task(self, task_id: int, confirmed: bool) -> None:
        """Permanently delete task ``task_id`` (REQ-008, REQ-009, REQ-010).

        Deletion is refused unless ``confirmed`` is true, leaving the task file
        untouched.  The persisted next-id counter is saved with the remaining
        tasks so the deleted id is never reused (REQ-018).
        """
        task_id = self._validate_task_id(task_id)

        if not confirmed:
            raise ValidationError(
                f"Deleting task {task_id} requires the --yes flag"
            )

        tasks = self._repo.load()
        task = self._find_task(tasks, task_id)
        tasks.remove(task)
        self._persist(tasks)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_task_id(task_id: object) -> int:
        """Normalise ``task_id`` into an integer (REQ-010, REQ-012).

        A missing argument (``None`` or an empty/whitespace-only string) is
        reported first, with a message stating that a task id is required.  A
        value that cannot be interpreted as an integer is then rejected with a
        message stating that the id must be an integer.  A well-formed integer
        id is returned unchanged; whether it exists is checked separately.
        """
        if task_id is None:
            raise ValidationError("Task id is required")

        if isinstance(task_id, bool):
            raise ValidationError(f"Task id must be an integer: {task_id}")

        if isinstance(task_id, int):
            return task_id

        text = str(task_id).strip()
        if not text:
            raise ValidationError("Task id is required")

        try:
            return int(text)
        except (TypeError, ValueError):
            raise ValidationError(
                f"Task id must be an integer: {task_id}"
            ) from None

    @staticmethod
    def _find_task(tasks: list[Task], task_id: int) -> Task:
        """Return the task with ``task_id`` or raise (REQ-010).

        A well-formed integer id that matches no stored task raises
        :class:`TaskNotFoundError` naming that id.
        """
        for task in tasks:
            if task.id == task_id:
                return task
        raise TaskNotFoundError(task_id)

    def _persist(self, tasks: list[Task]) -> None:
        """Write the complete task list and the repository's next id (REQ-014)."""
        self._repo.save(tasks, self._repo.get_next_id())
