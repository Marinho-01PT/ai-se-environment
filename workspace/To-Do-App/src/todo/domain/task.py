"""Task domain entity for the todo application.

A :class:`Task` is the single domain object of the application: it carries an
auto-incremented ``id``, a validated ``title``, a ``done`` flag and the ISO 8601
UTC timestamp at which it was created.

Requirements implemented here:
    * REQ-007 - editing a title leaves id, done flag and created timestamp alone.
    * REQ-011 - a title must not be empty, whitespace only or longer than 200
      characters.
    * REQ-017 - every task records its creation time as an ISO 8601 UTC string.
    * REQ-020 - a task exposes the data (id, done flag, title) the list output
      is rendered from.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from todo.domain.errors import ValidationError

__all__ = ["MAX_TITLE_LENGTH", "FILTER_ALL", "FILTER_OPEN", "FILTER_DONE", "Task"]

#: Maximum number of characters a title may contain (REQ-011).
MAX_TITLE_LENGTH: int = 200

#: Filter flags understood by :meth:`Task.matches` (REQ-002, REQ-003, REQ-004).
FILTER_ALL: str = "all"
FILTER_OPEN: str = "open"
FILTER_DONE: str = "done"


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string (REQ-017).

    The value looks like ``2024-05-17T09:30:00+00:00``: seconds precision and an
    explicit UTC offset, so it is round-trippable with
    :func:`datetime.datetime.fromisoformat` on every supported Python version.
    """
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Task:
    """A single to-do item.

    Attributes:
        id: Unique, strictly increasing identifier of the task (REQ-018).
        title: The task title, 1-200 characters (REQ-011).
        done: ``True`` when the task is completed (REQ-005, REQ-006).
        created: ISO 8601 UTC timestamp of creation (REQ-017).
    """

    #: Exposed on the class as well for convenience when validating input.
    MAX_TITLE_LENGTH: int = MAX_TITLE_LENGTH

    def __init__(self, id: int, title: str, created: str | None = None) -> None:
        """Create a new, open task.

        Args:
            id: The identifier assigned by the repository (REQ-001, REQ-018).
            title: The task title; validated here (REQ-011).
            created: An existing ISO 8601 timestamp to preserve when the task is
                rebuilt from storage (REQ-017). When ``None`` the current UTC
                time is recorded.

        Raises:
            ValidationError: If ``title`` is blank, whitespace only or longer
                than 200 characters.
        """
        self.validate_title(title)
        self.id: int = id
        self.title: str = title
        self.done: bool = False
        # REQ-017: record the creation time; a stored value is preserved as-is.
        self.created: str = created if created is not None else utc_now_iso()

    # ------------------------------------------------------------------
    # Validation and mutation
    # ------------------------------------------------------------------
    @staticmethod
    def validate_title(title: str) -> None:
        """Validate a title (REQ-011).

        A title is required (it may not be empty or consist only of whitespace)
        and may not exceed :data:`MAX_TITLE_LENGTH` characters. Titles are
        otherwise stored verbatim, without trimming.

        Raises:
            ValidationError: With ``"Title is required"`` for a missing, blank
                or whitespace-only title, or with a message naming the
                200-character limit for an over-long title.
        """
        if not isinstance(title, str) or not title.strip():
            raise ValidationError("Title is required")
        if len(title) > MAX_TITLE_LENGTH:
            raise ValidationError(
                f"Title must be at most {MAX_TITLE_LENGTH} characters long"
            )

    def set_title(self, new_title: str) -> None:
        """Replace the title, keeping id, done flag and created timestamp.

        Implements REQ-007 and REQ-011.

        Raises:
            ValidationError: If the new title is not valid.
        """
        self.validate_title(new_title)
        self.title = new_title

    def set_done(self, value: bool) -> None:
        """Set the done flag to ``value`` (REQ-005, REQ-006)."""
        self.done = bool(value)

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def matches(self, filter_flag: str) -> bool:
        """Return whether this task belongs to the requested list (REQ-002-004).

        ``"open"`` selects tasks whose done flag is false, ``"done"`` selects
        completed tasks and anything else (including ``"all"``/``None``) selects
        every task.
        """
        if filter_flag == FILTER_OPEN:
            return not self.done
        if filter_flag == FILTER_DONE:
            return self.done
        return True

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-ready representation stored on disk (REQ-014)."""
        return {
            "id": self.id,
            "title": self.title,
            "done": self.done,
            "created": self.created,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        """Rebuild a task from its stored representation (REQ-014, REQ-017).

        The stored ``created`` value is preserved so that editing a task never
        changes its creation timestamp (REQ-007).

        Raises:
            ValueError: If ``data`` is not a mapping describing a valid task
                record. :class:`todo.persistence.json_repository.JsonTaskRepository`
                converts this into a :class:`todo.domain.errors.StorageError`
                so a corrupt task file is never overwritten (REQ-016).
        """
        if not isinstance(data, dict):
            raise ValueError("task record must be a JSON object")

        if "id" not in data:
            raise ValueError("task record is missing the 'id' field")
        if "title" not in data:
            raise ValueError("task record is missing the 'title' field")

        task_id = data["id"]
        title = data["title"]
        done = data.get("done", False)
        created = data.get("created")

        if isinstance(task_id, bool) or not isinstance(task_id, int):
            raise ValueError("task record has a non-integer 'id'")
        if not isinstance(title, str):
            raise ValueError("task record has a non-string 'title'")
        if not isinstance(done, bool):
            raise ValueError("task record has a non-boolean 'done' flag")
        if created is not None and not isinstance(created, str):
            raise ValueError("task record has a non-string 'created' timestamp")

        try:
            task = cls(id=task_id, title=title, created=created)
        except ValidationError as exc:
            raise ValueError(f"task record is invalid: {exc.to_message()}") from exc

        task.set_done(done)
        return task

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Task):
            return NotImplemented
        return (
            self.id == other.id
            and self.title == other.title
            and self.done == other.done
            and self.created == other.created
        )

    def __hash__(self) -> int:
        return hash((self.id, self.title, self.done, self.created))

    def __repr__(self) -> str:
        return (
            f"Task(id={self.id!r}, title={self.title!r}, "
            f"done={self.done!r}, created={self.created!r})"
        )
