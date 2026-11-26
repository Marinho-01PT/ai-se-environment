"""Acceptance tests for UC-06 (delete a task) — REQ-008, REQ-009, REQ-014, REQ-018.

The tests drive the real command line in-process via the ``cli`` fixture from
``tests/conftest.py`` and verify the effect on the isolated JSON task file.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

from todo.api.cli import Cli
from todo.app import create_app


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _cli_of(app) -> object:
    """Return the ``Cli`` wired into an application container."""
    cli = getattr(app, "cli", None)
    if cli is None:
        service = getattr(app, "service", None)
        if service is None:
            service = getattr(app, "task_service", None)
        cli = Cli(service)
    return cli


def _run(app, argv):
    """Run ``argv`` on ``app`` in a brand-new invocation, capturing output."""
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = _cli_of(app).run(list(argv))
    return code, out.getvalue(), err.getvalue()


def _ids(records) -> list[int]:
    return sorted(int(record["id"]) for record in records)


# --------------------------------------------------------------------------- #
# REQ-008 — delete with confirmation flag
# --------------------------------------------------------------------------- #
def test_delete_with_yes_exits_zero_and_removes_only_that_task(cli, seed_tasks, stored_tasks):
    """REQ-008: 'delete 1 --yes' exits 0, removes task 1 and keeps task 2."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": False},
        {"id": 2, "title": "Write report", "done": False},
    )

    result = cli.run(["delete", "1", "--yes"])

    assert result.code == 0
    remaining = stored_tasks()
    assert _ids(remaining) == [2]
    assert remaining[0]["title"] == "Write report"


def test_delete_with_yes_leaves_the_surviving_task_record_intact(cli, seed_tasks, stored_tasks):
    """REQ-008: the task that was not deleted keeps its id, title and done flag."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": True},
        {"id": 2, "title": "Write report", "done": False},
    )

    assert cli.run(["delete", "1", "--yes"]).code == 0

    remaining = stored_tasks()
    assert len(remaining) == 1
    survivor = remaining[0]
    assert int(survivor["id"]) == 2
    assert survivor["title"] == "Write report"
    assert survivor["done"] is False


# --------------------------------------------------------------------------- #
# REQ-009 — deletion refused without the --yes flag
# --------------------------------------------------------------------------- #
def test_delete_without_yes_exits_one_and_mentions_yes_flag(cli, seed_tasks):
    """REQ-009: 'delete 1' without --yes exits 1 and reports the missing flag."""
    seed_tasks({"id": 1, "title": "Buy milk", "done": False})

    result = cli.run(["delete", "1"])

    assert result.code == 1
    assert "--yes" in result.output


def test_delete_without_yes_leaves_the_stored_task_unchanged(cli, seed_tasks, stored_tasks):
    """REQ-009: a refused deletion leaves the stored data untouched."""
    records = seed_tasks({"id": 1, "title": "Buy milk", "done": False})

    result = cli.run(["delete", "1"])

    assert result.code == 1
    assert stored_tasks() == records
    listed = cli.run(["list"])
    assert listed.code == 0
    assert "Buy milk" in listed.output


# --------------------------------------------------------------------------- #
# REQ-018 — ids are never reused after a deletion
# --------------------------------------------------------------------------- #
def test_delete_then_add_assigns_id_three_not_two(cli, seed_tasks, stored_tasks):
    """REQ-018: after deleting task 2 the next added task gets id 3."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": False},
        {"id": 2, "title": "Write report", "done": False},
    )

    assert cli.run(["delete", "2", "--yes"]).code == 0
    added = cli.run(["add", "New task"])

    assert added.code == 0
    assert _ids(stored_tasks()) == [1, 3]


def test_deleted_id_is_not_reused_by_a_new_app_instance(cli, seed_tasks, task_file, stored_tasks):
    """REQ-018: a fresh app on the same file still allocates id 3 after deleting 2."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": False},
        {"id": 2, "title": "Write report", "done": False},
    )
    assert cli.run(["delete", "2", "--yes"]).code == 0

    fresh_app = create_app(task_file=task_file)
    code, _out, _err = _run(fresh_app, ["add", "New task"])

    assert code == 0
    assert _ids(stored_tasks()) == [1, 3]


# --------------------------------------------------------------------------- #
# REQ-014 — the deletion is persisted for later invocations
# --------------------------------------------------------------------------- #
def test_deletion_is_visible_to_a_new_app_instance(cli, seed_tasks, task_file):
    """REQ-014: after 'delete 1 --yes' a new process lists only the surviving task."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": False},
        {"id": 2, "title": "Write report", "done": False},
    )
    assert cli.run(["delete", "1", "--yes"]).code == 0

    fresh_app = create_app(task_file=task_file)
    code, out, _err = _run(fresh_app, ["list"])

    assert code == 0
    assert "Buy milk" not in out
    assert "2 [ ] Write report" in out
    assert "No tasks found." not in out


def test_deleting_a_task_is_still_gone_in_a_second_new_instance(
    cli, seed_tasks, task_file, stored_tasks
):
    """REQ-014: the removal written by delete survives repeated fresh invocations."""
    seed_tasks(
        {"id": 1, "title": "Buy milk", "done": False},
        {"id": 2, "title": "Write report", "done": False},
    )
    assert cli.run(["delete", "2", "--yes"]).code == 0

    first = create_app(task_file=task_file)
    assert _run(first, ["list"])[0] == 0

    second = create_app(task_file=task_file)
    code, out, _err = _run(second, ["list"])

    assert code == 0
    assert "Write report" not in out
    assert "1 [ ] Buy milk" in out
    assert _ids(stored_tasks()) == [1]
