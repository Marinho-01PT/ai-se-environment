"""Acceptance tests for the ``done`` and ``undo`` commands.

Covers REQ-005 (mark done), REQ-006 (mark open again) and REQ-014
(changes survive a restart on the same task file).
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from todo.api.cli import Cli
from todo.persistence.json_repository import JsonTaskRepository
from todo.services.task_service import TaskService


def _run_cli(cli: Cli, argv: list[str]) -> tuple[int, str, str]:
    """Run ``cli.run(argv)`` and capture its exit code, stdout and stderr."""
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.run(list(argv))
    return (0 if code is None else int(code), out.getvalue(), err.getvalue())


def _restarted_cli(task_file) -> Cli:
    """Build a fresh CLI wired to the same task file, simulating a new process."""
    repository = JsonTaskRepository(task_file=str(task_file))
    return Cli(TaskService(repository))


def test_done_marks_open_task_as_done(cli, seed_tasks, stored_tasks, make_task):
    """REQ-005: running ``done 1`` exits 0 and stores task 1 with done=true."""
    seed_tasks(make_task(1, "Buy milk", done=False))

    result = cli.run(["done", "1"])

    assert result.code == 0
    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["id"] == 1
    assert tasks[0]["title"] == "Buy milk"
    assert tasks[0]["done"] is True


def test_done_on_already_done_task_is_idempotent(
    cli, seed_tasks, stored_tasks, make_task
):
    """REQ-005: ``done 1`` on an already-done task exits 0 and keeps one done task."""
    seed_tasks(make_task(1, "Buy milk", done=True))

    result = cli.run(["done", "1"])

    assert result.code == 0
    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["id"] == 1
    assert tasks[0]["title"] == "Buy milk"
    assert tasks[0]["done"] is True


def test_undo_marks_done_task_as_open(cli, seed_tasks, stored_tasks, make_task):
    """REQ-006: running ``undo 1`` exits 0 and stores task 1 with done=false."""
    seed_tasks(make_task(1, "Buy milk", done=True))

    result = cli.run(["undo", "1"])

    assert result.code == 0
    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["id"] == 1
    assert tasks[0]["title"] == "Buy milk"
    assert tasks[0]["done"] is False


def test_undo_on_already_open_task_is_idempotent(
    cli, seed_tasks, stored_tasks, make_task
):
    """REQ-006: ``undo 1`` on an already-open task exits 0 and keeps it open."""
    seed_tasks(make_task(1, "Buy milk", done=False))

    result = cli.run(["undo", "1"])

    assert result.code == 0
    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["id"] == 1
    assert tasks[0]["title"] == "Buy milk"
    assert tasks[0]["done"] is False


def test_done_flag_persists_across_restart(cli, task_file):
    """REQ-014: done changes are visible after a new app instance reads the file."""
    assert cli.run(["add", "Buy milk"]).code == 0
    assert cli.run(["add", "Write report"]).code == 0
    assert cli.run(["done", "1"]).code == 0

    restarted = _restarted_cli(task_file)
    code, out, err = _run_cli(restarted, ["list"])

    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert len(lines) == 2
    assert "1  [x] Buy milk" in lines
    assert "2  [ ] Write report" in lines
