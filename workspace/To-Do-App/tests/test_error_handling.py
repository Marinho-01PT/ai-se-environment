"""Acceptance tests for the shared failure paths of the task commands.

Covers REQ-010 (unknown task id) and REQ-012 (missing or non-numeric task id),
plus the CLI's handling of unknown commands and malformed arguments.
"""

from __future__ import annotations

import pytest


def _stored_ids(tasks):
    """Return the ids of the stored task records in order."""
    return [int(task["id"]) for task in tasks]


def test_done_unknown_id_reports_id_and_keeps_store(
    cli, seed_tasks, make_task, stored_tasks
):
    """REQ-010: 'done 99' exits 1, names id 99 and leaves task 1 unchanged."""
    seed_tasks(make_task(1, "Buy milk", done=False))
    before = stored_tasks()

    result = cli.run(["done", "99"])

    assert result.code == 1
    assert "99" in result.output
    assert stored_tasks() == before
    assert _stored_ids(stored_tasks()) == [1]
    assert stored_tasks()[0]["done"] is False


def test_delete_unknown_id_reports_id_and_keeps_store(
    cli, seed_tasks, make_task, stored_tasks
):
    """REQ-010: 'delete 42 --yes' exits 1, names id 42 and leaves task 1 stored."""
    seed_tasks(make_task(1, "Keep me", done=False))
    before = stored_tasks()

    result = cli.run(["delete", "42", "--yes"])

    assert result.code == 1
    assert "42" in result.output
    assert stored_tasks() == before
    assert _stored_ids(stored_tasks()) == [1]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["done", "abc"], id="done-abc"),
        pytest.param(["undo", "abc"], id="undo-abc"),
        pytest.param(["edit", "abc", "New title"], id="edit-abc"),
        pytest.param(["delete", "abc", "--yes"], id="delete-abc"),
    ],
)
def test_non_numeric_id_is_rejected(
    cli, seed_tasks, make_task, stored_tasks, argv
):
    """REQ-012: a non-numeric id exits 1 saying the id must be an integer."""
    seed_tasks(make_task(1, "Existing", done=False))
    before = stored_tasks()

    result = cli.run(argv)

    assert result.code == 1
    assert "integer" in result.output.lower()
    assert stored_tasks() == before
    assert _stored_ids(stored_tasks()) == [1]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["done"], id="done-missing-id"),
        pytest.param(["undo"], id="undo-missing-id"),
        pytest.param(["edit"], id="edit-missing-id"),
        pytest.param(["delete", "--yes"], id="delete-missing-id"),
    ],
)
def test_missing_task_id_is_rejected(
    cli, seed_tasks, make_task, stored_tasks, argv
):
    """REQ-012: a missing task id exits 1 saying a task id is required."""
    seed_tasks(make_task(1, "Existing", done=False))
    before = stored_tasks()

    result = cli.run(argv)

    assert result.code == 1
    lower = result.output.lower()
    assert "required" in lower
    assert "id" in lower
    assert stored_tasks() == before
    assert _stored_ids(stored_tasks()) == [1]


def test_unknown_subcommand_exits_one_without_traceback(
    cli, seed_tasks, make_task, stored_tasks
):
    """REQ-012: an unknown command exits 1 with an error message, not a traceback."""
    seed_tasks(make_task(1, "Existing", done=False))
    before = stored_tasks()

    result = cli.run(["frobnicate"])

    assert result.code == 1
    assert result.output.strip() != ""
    assert "Traceback" not in result.output
    assert stored_tasks() == before


def test_garbage_arguments_exit_one_without_traceback(
    cli, seed_tasks, make_task, stored_tasks
):
    """REQ-012: unrecognised arguments exit 1 with an error message, not a traceback."""
    seed_tasks(make_task(1, "Existing", done=False))
    before = stored_tasks()

    result = cli.run(["--not-a-real-option"])

    assert result.code == 1
    assert result.output.strip() != ""
    assert "Traceback" not in result.output
    assert stored_tasks() == before
