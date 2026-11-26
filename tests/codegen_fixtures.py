"""Scripted LLM replies for P4 tests (plan + one reply per file), matching design_reply()."""

from __future__ import annotations

import copy

PLAN_FILES = [
    {"path": "todo_app/domain/task.py", "purpose": "Task entity.", "classes": ["Task"],
     "req_ids": ["REQ-001"], "depends_on": []},
    {"path": "todo_app/persistence/task_repository.py", "purpose": "SQLite storage.",
     "classes": ["TaskRepository"], "req_ids": ["NFR-001"],
     "depends_on": ["todo_app/domain/task.py"]},
    {"path": "todo_app/services/task_service.py", "purpose": "Use cases.",
     "classes": ["TaskService"], "req_ids": ["REQ-001", "REQ-002", "REQ-003"],
     "depends_on": ["todo_app/domain/task.py", "todo_app/persistence/task_repository.py"]},
    {"path": "todo_app/app.py", "purpose": "App factory.", "classes": [], "req_ids": [],
     "depends_on": ["todo_app/services/task_service.py"]},
    {"path": "todo_app/__main__.py", "purpose": "Entrypoint.", "classes": [], "req_ids": [],
     "depends_on": ["todo_app/app.py"]},
    {"path": "todo_app/static/index.html", "purpose": "UI page.", "classes": [], "req_ids": [],
     "depends_on": []},
]


def plan_reply(**overrides) -> dict:
    reply = {
        "package": "todo_app", "framework": "flask", "entrypoint": "todo_app/__main__.py",
        "run_command": "python -m todo_app", "dependencies": ["flask>=3.0,<4"],
        "files": PLAN_FILES,
    }
    reply.update(overrides)
    return copy.deepcopy(reply)


FILES = {
    "todo_app/domain/task.py": '''"""Task entity (REQ-001)."""
from __future__ import annotations
from dataclasses import dataclass


@dataclass
class Task:
    id: int | None
    title: str
    done: bool = False

    def complete(self) -> None:
        """Mark the task as done (REQ-002)."""
        self.done = True
''',
    "todo_app/persistence/task_repository.py": '''"""SQLite storage (NFR-001)."""
from __future__ import annotations
from todo_app.domain.task import Task


class TaskRepository:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._tasks: dict[int, Task] = {}

    def save(self, task: Task) -> Task:
        task.id = task.id or len(self._tasks) + 1
        self._tasks[task.id] = task
        return task

    def delete(self, task_id: int) -> None:
        self._tasks.pop(task_id, None)
''',
    "todo_app/services/task_service.py": '''"""Task use cases."""
from __future__ import annotations
from todo_app.domain.task import Task
from todo_app.persistence.task_repository import TaskRepository


class TaskService:
    def __init__(self, repo: TaskRepository) -> None:
        self.repo = repo

    def create_task(self, title: str) -> Task:
        if not title:
            raise ValueError("Title is required")
        return self.repo.save(Task(None, title))
''',
    "todo_app/app.py": '''"""App factory."""
from __future__ import annotations
from todo_app.services.task_service import TaskService


def create_app(db_path: str):
    return TaskService
''',
    "todo_app/__main__.py": '''"""Entrypoint."""
from http.server import HTTPServer  # noqa: F401  (a web app: P6 detects the server import)
from todo_app.app import create_app

if __name__ == "__main__":
    create_app("tasks.db")
''',
    "todo_app/static/index.html": "<!doctype html>\n<html><body>Tasks</body></html>\n",
}


def fenced(path: str, content: str | None = None) -> str:
    lang = "python" if path.endswith(".py") else "html"
    return f"Here is the file:\n```{lang}\n{content if content is not None else FILES[path]}```\n"


def all_file_replies() -> list[str]:
    """Replies in the plan's dependency order."""
    order = ["todo_app/domain/task.py", "todo_app/static/index.html",
             "todo_app/persistence/task_repository.py", "todo_app/services/task_service.py",
             "todo_app/app.py", "todo_app/__main__.py"]
    return [fenced(p) for p in order]
