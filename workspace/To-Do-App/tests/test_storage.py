"""Acceptance tests for the storage behaviour of the ``todo`` command line.

Every test drives the public factory (``todo.app.create_app``) and the public
command entry point (``Cli.run``); nothing here reaches into private helpers.
"""

from __future__ import annotations

import json
import os
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, List, Sequence

from todo.app import create_app
from todo.domain.errors import TodoError

EMPTY_LIST_MESSAGE = "No tasks found."
CORRUPT_TEXT = "not json{"


# --------------------------------------------------------------------------- #
# local helpers (the application-level versions of the conftest helpers)
# --------------------------------------------------------------------------- #
def _cli_object(container: Any) -> Any:
    """Return the ``Cli`` wired into an application container."""
    cli = getattr(container, "cli", None)
    if cli is None:
        cli = getattr(container, "CLI", None)
    if cli is None:
        service = getattr(container, "service", None)
        if service is None:
            service = getattr(container, "task_service", None)
        from todo.api.cli import Cli  # local import keeps module import cheap

        cli = Cli(service)
    return cli


def _run(container: Any, argv: Sequence[str]) -> tuple[int, str, str]:
    """Run ``argv`` against ``container`` and capture code, stdout and stderr."""
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = _cli_object(container).run(list(argv))
        except SystemExit as exc:  # pragma: no cover - argparse fallback
            raw = exc.code
            code = raw if isinstance(raw, int) else (0 if raw is None else 1)
    if code is None:
        code = 0
    return int(code), out.getvalue(), err.getvalue()


def _records(path: Path) -> List[dict]:
    """Return the task records stored in ``path`` whatever the document layout."""
    document = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(document, dict):
        for key in ("tasks", "items", "records"):
            value = document.get(key)
            if isinstance(value, list):
                return list(value)
        return []
    if isinstance(document, list):
        return list(document)
    return []


def _raise_os_error(*args: Any, **kwargs: Any) -> None:
    raise OSError("simulated crash during the atomic rename")


def _raise_path_replace(self: Path, target: Any) -> None:
    raise OSError("simulated crash during the atomic rename")


# --------------------------------------------------------------------------- #
# REQ-013 - configurable JSON storage location
# --------------------------------------------------------------------------- #
def test_add_without_todo_file_creates_default_file_in_home(env):
    """REQ-013: with TODO_FILE unset, an add creates ~/.todo.json with the task."""
    container = create_app()

    code, out, err = _run(container, ["add", "Buy milk"])

    assert code == 0, f"stdout={out!r} stderr={err!r}"
    default_file = env.default_task_file
    assert default_file.exists(), "the default task file was not created"
    records = _records(default_file)
    assert len(records) == 1
    assert records[0]["title"] == "Buy milk"


def test_todo_file_env_var_redirects_all_writes(env, tmp_path, monkeypatch):
    """REQ-013: TODO_FILE set means writes go there and the home file stays absent."""
    custom = tmp_path / "custom-tasks.json"
    monkeypatch.setenv(env.task_file_env_var, str(custom))

    container = create_app()
    code, out, err = _run(container, ["add", "Buy milk"])

    assert code == 0, f"stdout={out!r} stderr={err!r}"
    assert custom.exists(), "TODO_FILE path was not used for storage"
    records = _records(custom)
    assert len(records) == 1
    assert records[0]["title"] == "Buy milk"
    assert not env.default_task_file.exists(), "~/.todo.json must not be touched"


# --------------------------------------------------------------------------- #
# REQ-015 - a missing task file is an empty list
# --------------------------------------------------------------------------- #
def test_list_on_missing_file_exits_zero_with_empty_message(cli, task_file):
    """REQ-015: listing a nonexistent task file succeeds with the empty message."""
    assert not task_file.exists()

    result = cli.run(["list"])

    assert result.code == 0
    assert EMPTY_LIST_MESSAGE in result.out


def test_add_on_missing_file_creates_it_with_exactly_one_task(
    cli, task_file, stored_tasks
):
    """REQ-015: the first add creates the missing file holding exactly one task."""
    assert not task_file.exists()

    result = cli.run(["add", "Buy milk"])

    assert result.code == 0
    assert task_file.exists()
    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["title"] == "Buy milk"


# --------------------------------------------------------------------------- #
# REQ-016 - refuse to operate on a corrupt task file
# --------------------------------------------------------------------------- #
def test_add_on_corrupt_file_fails_and_leaves_bytes_unchanged(
    cli, task_file, write_raw, read_raw
):
    """REQ-016: a corrupt file aborts an add with exit 1 and keeps the exact bytes."""
    write_raw(CORRUPT_TEXT)

    result = cli.run(["add", "Buy milk"])

    assert result.code == 1
    assert str(task_file) in result.output, "the error must name the file path"
    assert read_raw() == CORRUPT_TEXT


def test_list_on_corrupt_file_fails_and_leaves_bytes_unchanged(
    cli, write_raw, read_raw, task_file
):
    """REQ-016: a corrupt file also aborts a read-only command without rewriting it."""
    write_raw(CORRUPT_TEXT)

    result = cli.run(["list"])

    assert result.code == 1
    assert str(task_file) in result.output, "the error must name the file path"
    assert read_raw() == CORRUPT_TEXT


# --------------------------------------------------------------------------- #
# REQ-014 - changes persist across process invocations
# --------------------------------------------------------------------------- #
def test_state_written_by_one_instance_is_read_by_a_later_instance(env, task_file):
    """REQ-014: a second app on the same path sees both tasks and task 1 as done."""
    first = create_app(task_file=task_file)
    assert _run(first, ["add", "Buy milk"])[0] == 0
    assert _run(first, ["add", "Write report"])[0] == 0
    assert _run(first, ["done", "1"])[0] == 0

    second = create_app(task_file=task_file)
    code, out, err = _run(second, ["list"])

    assert code == 0, f"stdout={out!r} stderr={err!r}"
    assert "[x] Buy milk" in out
    assert "[ ] Write report" in out


# --------------------------------------------------------------------------- #
# REQ-018 - ids are never reused after a deletion
# --------------------------------------------------------------------------- #
def test_delete_then_add_across_instances_assigns_next_id(env, task_file):
    """REQ-018: after deleting task 2, a later add gets id 3 rather than id 2."""
    first = create_app(task_file=task_file)
    assert _run(first, ["add", "First task"])[0] == 0
    assert _run(first, ["add", "Second task"])[0] == 0

    delete_code, out, err = _run(first, ["delete", "2", "--yes"])
    assert delete_code == 0, f"stdout={out!r} stderr={err!r}"

    second = create_app(task_file=task_file)
    add_code, out, err = _run(second, ["add", "New task"])
    assert add_code == 0, f"stdout={out!r} stderr={err!r}"

    records = _records(task_file)
    assert sorted(record["id"] for record in records) == [1, 3]
    added = [record for record in records if record["title"] == "New task"]
    assert len(added) == 1
    assert added[0]["id"] == 3


# --------------------------------------------------------------------------- #
# NFR-003 - a failed write never corrupts the stored tasks
# --------------------------------------------------------------------------- #
def test_failed_atomic_write_keeps_previous_file_valid(env, task_file, monkeypatch):
    """NFR-003: a crash during the atomic rename leaves the previous document intact."""
    first = create_app(task_file=task_file)
    assert _run(first, ["add", "Buy milk"])[0] == 0
    assert _run(first, ["add", "Write report"])[0] == 0
    before = task_file.read_text(encoding="utf-8")

    monkeypatch.setattr(os, "replace", _raise_os_error)
    monkeypatch.setattr(os, "rename", _raise_os_error)
    monkeypatch.setattr(Path, "replace", _raise_path_replace, raising=False)

    second = create_app(task_file=task_file)
    try:
        code, out, err = _run(second, ["add", "Third task"])
    except TodoError as exc:  # the failed write may surface as the domain error
        code, err = 1, str(exc)

    assert code == 1
    assert task_file.read_text(encoding="utf-8") == before, (
        "a failed write must not modify the stored document"
    )
    records = _records(task_file)
    assert [record["title"] for record in records] == ["Buy milk", "Write report"]
    assert all("Third task" != record["title"] for record in records)
