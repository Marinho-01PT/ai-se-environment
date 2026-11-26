"""Shared fixtures for the ``todo`` CLI test-suite.

Every test that drives the command line gets its own isolated task file inside
``tmp_path``.  ``HOME`` is redirected to a temporary directory and ``TODO_FILE``
is removed, so the real ``~/.todo.json`` of the machine running the tests is
never read, created or modified.

The fixtures intentionally accept both plausible on-disk layouts of the task
file (a bare JSON array of tasks, or a JSON object carrying the tasks plus the
next id) and pick the one the application's repository can actually load, so
the suite stays stable regardless of which variant the implementation chose.
"""

from __future__ import annotations

import json
import os
import shlex
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Sequence

import pytest

from todo.app import create_app

DEFAULT_CREATED = "2030-01-07T12:00:00Z"
TODO_FILE_ENV_VAR = "TODO_FILE"
DEFAULT_TASK_FILE_NAME = ".todo.json"

_MISSING = object()


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _resolve(container: Any, *names: str, default: Any = _MISSING) -> Any:
    """Return the first non-``None`` attribute of ``container`` named in ``names``."""
    if container is not None:
        for name in names:
            if hasattr(container, name):
                value = getattr(container, name)
                if value is not None:
                    return value
    if default is not _MISSING:
        return default
    raise AttributeError(f"none of {names!r} found on {container!r}")


def _coerce_task(task: Any, make_task: Any) -> Dict[str, Any]:
    """Normalise a fixture argument into a plain task record."""
    if isinstance(task, dict):
        record = dict(task)
        record.setdefault("done", False)
        record.setdefault("created", DEFAULT_CREATED)
        return record
    if isinstance(task, (tuple, list)):
        return make_task(*task)
    to_dict = getattr(task, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise TypeError(f"cannot turn {task!r} into a task record")


def _document_loads(store: Path, items: Iterable[Dict[str, Any]]) -> bool:
    """Tell whether the file currently on disk is loadable by a fresh app."""
    expected = sorted(int(item["id"]) for item in items)
    try:
        probe = create_app(task_file=store)
    except Exception:
        return False

    rows = None
    repository = _resolve(
        probe, "repository", "repo", "task_repository", default=None
    )
    if repository is not None and hasattr(repository, "load"):
        try:
            rows = repository.load()
        except Exception:
            rows = None

    if rows is None:
        service = _resolve(probe, "service", "task_service", default=None)
        if service is None or not hasattr(service, "list_tasks"):
            return False
        try:
            rows = service.list_tasks()
        except TypeError:
            try:
                rows = service.list_tasks(None)
            except Exception:
                return False
        except Exception:
            return False

    try:
        found = sorted(int(row.id) for row in rows)
    except Exception:
        return False
    return found == expected


def _write_document(store: Path, items: List[Dict[str, Any]]) -> None:
    """Write ``items`` in whichever document shape the repository understands."""
    store.parent.mkdir(parents=True, exist_ok=True)
    highest = max((int(item["id"]) for item in items), default=0)
    candidates: List[Any] = [
        [dict(item) for item in items],
        {"tasks": [dict(item) for item in items], "next_id": highest + 1},
        {"tasks": [dict(item) for item in items]},
        {"next_id": highest + 1, "tasks": [dict(item) for item in items]},
    ]
    for candidate in candidates:
        store.write_text(json.dumps(candidate, indent=2) + "\n", encoding="utf-8")
        if _document_loads(store, items):
            return
    # Nothing loaded cleanly: leave the last attempt in place so the test fails
    # with the storage error the implementation actually produces.


# --------------------------------------------------------------------------- #
# result / runner objects
# --------------------------------------------------------------------------- #
class CliResult:
    """Outcome of a single ``Cli.run(argv)`` call."""

    def __init__(self, code: int, out: str, err: str) -> None:
        self.code = code
        self.returncode = code
        self.exit_code = code
        self.out = out
        self.stdout = out
        self.err = err
        self.stderr = err

    @property
    def output(self) -> str:
        """Everything the command printed (stdout followed by stderr)."""
        return self.out + self.err

    @property
    def lines(self) -> List[str]:
        """The stdout lines, without their trailing newlines."""
        return self.out.splitlines()

    @property
    def ok(self) -> bool:
        return self.code == 0

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return f"CliResult(code={self.code}, out={self.out!r}, err={self.err!r})"


class CliRunner:
    """Callable wrapper around the application ``Cli`` that captures output."""

    def __init__(
        self,
        cli: Any,
        *,
        app: Any = None,
        service: Any = None,
        repository: Any = None,
        task_file: Path | None = None,
    ) -> None:
        self.cli = cli
        self._cli = cli
        self.app = app
        self.service = service
        self.repository = repository
        self.task_file = task_file

    def run(self, argv: Sequence[str] | str = ()) -> CliResult:
        """Run ``argv`` in-process and return code, stdout and stderr."""
        if isinstance(argv, str):
            argv = shlex.split(argv)
        argv = list(argv)

        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = self._cli.run(argv)
            except SystemExit as exc:  # pragma: no cover - argparse fallback
                raw = exc.code
                code = raw if isinstance(raw, int) else (0 if raw is None else 1)

        if code is None:
            code = 0
        return CliResult(int(code), out.getvalue(), err.getvalue())


# --------------------------------------------------------------------------- #
# environment / wiring
# --------------------------------------------------------------------------- #
@pytest.fixture
def env(monkeypatch, tmp_path) -> SimpleNamespace:
    """REQ-013: clear ``TODO_FILE`` and point ``HOME`` at a throw-away directory."""
    monkeypatch.delenv(TODO_FILE_ENV_VAR, raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows equivalent

    return SimpleNamespace(
        home=home,
        default_task_file=home / DEFAULT_TASK_FILE_NAME,
        task_file_env_var=TODO_FILE_ENV_VAR,
        environ=os.environ,
    )


@pytest.fixture
def task_file(env, tmp_path) -> Path:
    """The isolated JSON file this test's application talks to."""
    return tmp_path / "tasks.json"


@pytest.fixture
def store(task_file) -> Path:
    """The on-disk JSON document holding the tasks (alias of ``task_file``)."""
    return task_file


@pytest.fixture
def app(env, task_file) -> Any:
    """REQ-014: the wired application container, built on the temporary store."""
    return create_app(task_file=task_file)


@pytest.fixture
def service(app) -> Any:
    """The ``TaskService`` used by the wired application."""
    return _resolve(app, "service", "task_service", default=None)


@pytest.fixture
def repository(app) -> Any:
    """The ``JsonTaskRepository`` used by the wired application."""
    return _resolve(app, "repository", "repo", "task_repository", default=None)


@pytest.fixture
def cli(app, service, repository, task_file) -> CliRunner:
    """The CLI equivalent of a test client: ``cli.run(["add", "Buy milk"])``."""
    cli_object = _resolve(app, "cli", "CLI", default=None)
    if cli_object is None and service is not None:
        from todo.api.cli import Cli  # local import keeps collection cheap

        cli_object = Cli(service)
    if cli_object is None:
        raise AssertionError("could not obtain a Cli instance from create_app()")

    return CliRunner(
        cli_object,
        app=app,
        service=service,
        repository=repository,
        task_file=task_file,
    )


# --------------------------------------------------------------------------- #
# store reading / seeding helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def read_raw(store):
    """Return the raw text currently stored in the task file."""

    def _read_raw() -> str:
        return store.read_text(encoding="utf-8")

    return _read_raw


@pytest.fixture
def read_store(store, read_raw):
    """Return the parsed JSON document currently stored in the task file."""

    def _read_store() -> Any:
        return json.loads(read_raw())

    return _read_store


@pytest.fixture
def stored_tasks(read_store):
    """Return just the list of task records, whatever the document layout is."""

    def _stored_tasks() -> List[Dict[str, Any]]:
        document = read_store()
        if isinstance(document, dict):
            for key in ("tasks", "items", "records"):
                value = document.get(key)
                if isinstance(value, list):
                    return list(value)
            return []
        if isinstance(document, list):
            return list(document)
        return []

    return _stored_tasks


@pytest.fixture
def write_raw(store):
    """Seed the task file with arbitrary text (corrupt files, legacy formats...)."""

    def _write_raw(text: str) -> Path:
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(text, encoding="utf-8")
        return store

    return _write_raw


# --------------------------------------------------------------------------- #
# data factories
# --------------------------------------------------------------------------- #
@pytest.fixture
def make_task():
    """Build a valid task record: ``make_task(1, "Buy milk", done=True)``."""

    def _make_task(
        task_id: int,
        title: str,
        done: bool = False,
        created: str | None = None,
    ) -> Dict[str, Any]:
        return {
            "id": int(task_id),
            "title": str(title),
            "done": bool(done),
            "created": DEFAULT_CREATED if created is None else str(created),
        }

    return _make_task


@pytest.fixture
def seed_tasks(store, make_task):
    """Write valid task records straight into the store before the test runs."""

    def _seed_tasks(*tasks: Any) -> List[Dict[str, Any]]:
        records = [_coerce_task(task, make_task) for task in tasks]
        if records:
            _write_document(store, records)
        else:
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text("[]\n", encoding="utf-8")
        return records

    return _seed_tasks


@pytest.fixture
def long_title():
    """Build titles of an exact length: ``long_title(200)`` / ``long_title(201)``."""

    def _long_title(length: int = 200) -> str:
        length = int(length)
        if length <= 0:
            return ""
        unit = "abcdefghij"
        return (unit * (length // len(unit) + 1))[:length]

    return _long_title
