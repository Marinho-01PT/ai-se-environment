from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from todo.domain.errors import StorageError, ValidationError
from todo.domain.task import Task

__all__ = ["JsonTaskRepository"]

DEFAULT_TASK_FILE = "~/.todo.json"
TASK_FILE_ENV_VAR = "TODO_FILE"

#: Key of the persisted, monotonically increasing id counter inside the document.
NEXT_ID_KEY = "next_id"
TASKS_KEY = "tasks"


class JsonTaskRepository:
    """Persist tasks in a single JSON document.

    The document has the shape::

        {
            "tasks": [{"id": 1, "title": "...", "done": false, "created": "..."}],
            "next_id": 2
        }

    The repository resolves the storage path from ``TODO_FILE`` or defaults to
    ``~/.todo.json`` (REQ-013). A missing file is treated as an empty task list
    (REQ-015), while an existing corrupt file is rejected without being modified
    (REQ-016). The persisted ``next_id`` guarantees strictly increasing,
    never-reused task ids even after a deletion (REQ-018). Writes are atomic:
    the complete document is written to a temporary file in the same directory
    and then moved into place with ``os.replace`` (NFR-003).
    """

    def __init__(self, task_file: str | None = None, *, path: str | None = None) -> None:
        """Create a repository for ``task_file``/``path`` or the configured path.

        ``task_file`` is provided by ``create_app`` so tests can pass a temporary
        path. ``path`` is accepted as a keyword alias for convenience. When both
        are omitted, ``TODO_FILE`` or ``~/.todo.json`` is used (REQ-013).
        """
        if task_file is not None and path is not None:
            raise ValueError("Provide either task_file or path, not both")

        self._task_file = task_file if task_file is not None else path
        self.path: str = self.resolve_path()
        #: Cached id counter; only meaningful once ``_loaded`` is true.
        self._next_id: int = 1
        self._loaded: bool = False

    # ------------------------------------------------------------------
    # Path handling
    # ------------------------------------------------------------------
    def resolve_path(self) -> str:
        """Resolve the task file path (REQ-013).

        The explicit constructor path takes precedence, then the ``TODO_FILE``
        environment variable, then ``~/.todo.json``. ``~`` is expanded for the
        current user.
        """
        candidate = self._task_file
        if candidate is None or candidate == "":
            candidate = os.environ.get(TASK_FILE_ENV_VAR)
        if not candidate:
            candidate = DEFAULT_TASK_FILE
        return str(Path(candidate).expanduser())

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    def load(self) -> list[Task]:
        """Load all tasks from disk and restore the persisted next id.

        A missing file is an empty list with a next id of 1 (REQ-015). Invalid
        JSON or a document that does not match the task format raises
        ``StorageError`` and leaves the file byte-for-byte untouched (REQ-016).
        The persisted ``next_id`` is restored into ``self._next_id``; only when
        that field is absent is it derived from the maximum task id plus one
        (REQ-018).
        """
        path = Path(self.path)

        if not path.exists():
            self._next_id = 1
            self._loaded = True
            return []

        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # The file disappeared between the existence check and the read.
            self._next_id = 1
            self._loaded = True
            return []
        except (OSError, UnicodeError) as exc:
            raise StorageError(
                self.path, f"Could not read task file: {self.path}"
            ) from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise StorageError(
                self.path, f"Task file is not valid JSON: {self.path}"
            ) from exc

        tasks, stored_next_id = self._parse_document(data)

        max_id = max((task.id for task in tasks), default=0)
        if stored_next_id is not None:
            next_id = stored_next_id
        else:
            # Older/foreign documents without a counter: derive it.
            next_id = max_id + 1
        if next_id <= max_id:
            # Never hand out an id that is already in use (REQ-018).
            next_id = max_id + 1
        if next_id < 1:
            next_id = 1

        self._next_id = next_id
        self._loaded = True
        return tasks

    def _parse_document(self, data: Any) -> tuple[list[Task], int | None]:
        """Validate a decoded JSON document and return its tasks and next id.

        A top-level list is accepted for compatibility with simple task lists.
        The canonical format is a mapping with a ``tasks`` list and an optional
        positive integer ``next_id``.
        """
        if isinstance(data, list):
            records = data
            stored_next_id: int | None = None
        elif isinstance(data, dict):
            if TASKS_KEY not in data:
                raise StorageError(
                    self.path,
                    f"Task file is missing the tasks list: {self.path}",
                )

            records = data[TASKS_KEY]
            raw_next_id = data.get(NEXT_ID_KEY)

            if raw_next_id is None:
                stored_next_id = None
            elif isinstance(raw_next_id, bool) or not isinstance(raw_next_id, int):
                raise StorageError(
                    self.path,
                    f"Task file has an invalid next_id: {self.path}",
                )
            elif raw_next_id < 1:
                raise StorageError(
                    self.path,
                    f"Task file has an invalid next_id: {self.path}",
                )
            else:
                stored_next_id = raw_next_id
        else:
            raise StorageError(
                self.path,
                f"Task file does not contain a task document: {self.path}",
            )

        if not isinstance(records, list):
            raise StorageError(
                self.path,
                f"Task file tasks value is not a list: {self.path}",
            )

        tasks: list[Task] = []
        seen_ids: set[int] = set()

        for record in records:
            if not isinstance(record, dict):
                raise StorageError(
                    self.path,
                    f"Task file contains a non-object task record: {self.path}",
                )

            try:
                task = Task.from_dict(record)
            except (ValidationError, KeyError, TypeError, ValueError, AttributeError) as exc:
                raise StorageError(
                    self.path,
                    f"Task file contains an invalid task record: {self.path}",
                ) from exc

            if task.id < 1:
                raise StorageError(
                    self.path,
                    f"Task file contains an invalid task id: {self.path}",
                )
            if task.id in seen_ids:
                raise StorageError(
                    self.path,
                    f"Task file contains duplicate task ids: {self.path}",
                )

            seen_ids.add(task.id)
            tasks.append(task)

        return tasks, stored_next_id

    # ------------------------------------------------------------------
    # Saving
    # ------------------------------------------------------------------
    def save(self, tasks: list[Task], next_id: int) -> None:
        """Persist all tasks and the next id atomically (REQ-014, NFR-003).

        The supplied ``next_id`` is written into the document so that later
        processes keep allocating strictly increasing ids even after a task has
        been deleted (REQ-018). A counter that would collide with an existing
        task id is advanced to ``max(id) + 1`` defensively.
        """
        if isinstance(next_id, bool) or not isinstance(next_id, int):
            raise StorageError(
                self.path, f"Invalid next id for task file: {self.path}"
            )

        max_id = max((task.id for task in tasks), default=0)

        if next_id < 1:
            next_id = 1
        if next_id <= max_id:
            next_id = max_id + 1

        payload = {
            TASKS_KEY: [task.to_dict() for task in tasks],
            NEXT_ID_KEY: next_id,
        }

        self.write_atomic(payload)
        self._next_id = next_id
        self._loaded = True

    def allocate_id(self) -> int:
        """Reserve and return the next available task id (REQ-018).

        The id is reserved immediately, so a subsequent call returns a larger
        value even if the reserved task is never saved. The counter always
        starts from the persisted next id (loaded lazily once).
        """
        value = self.get_next_id()
        self._next_id = value + 1
        self._loaded = True
        return value

    def get_next_id(self) -> int:
        """Return the id that will be assigned next (REQ-018).

        The counter is read from the task file the first time it is requested
        and then served from the cache; it is never recomputed from the current
        task list, so a deleted task's id is never reused.
        """
        if not self._loaded:
            self.load()
        return self._next_id

    # ------------------------------------------------------------------
    # Atomic writing
    # ------------------------------------------------------------------
    def write_atomic(self, payload: dict[str, Any]) -> None:
        """Write ``payload`` as JSON without ever leaving a partial file.

        The document is written to a temporary file in the target directory,
        flushed and fsynced, then atomically moved over the task file with
        ``os.replace`` (NFR-003). Any filesystem or serialization failure is
        converted to ``StorageError`` and the previous file remains unchanged.
        """
        path = Path(self.path)
        parent = path.parent
        tmp_path: str | None = None

        try:
            parent.mkdir(parents=True, exist_ok=True)

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = handle.name
                json.dump(
                    payload,
                    handle,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(tmp_path, path)
            tmp_path = None
        except (OSError, TypeError, ValueError) as exc:
            raise StorageError(
                self.path, f"Could not write task file: {self.path}"
            ) from exc
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
