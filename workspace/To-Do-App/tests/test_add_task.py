"""Acceptance tests for adding tasks (REQ-001, REQ-011, REQ-014, REQ-017, REQ-018)."""

from __future__ import annotations

import contextlib
import io
import re

from todo.app import create_app

# ISO 8601 date-time in UTC, e.g. "2030-01-07T12:00:00Z" or "...+00:00".
_CREATED_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]00:?00)$"
)


def _from_container(container, *names):
    """Return the first non-``None`` attribute of ``container`` named in ``names``."""
    for name in names:
        value = getattr(container, name, None)
        if value is not None:
            return value
    raise AssertionError(f"none of {names!r} found on {container!r}")


def _assert_no_tasks_stored(task_file, stored_tasks):
    """Fail when at least one task record is present in the store."""
    if not task_file.exists():
        return
    text = task_file.read_text(encoding="utf-8").strip()
    if not text:
        return
    assert stored_tasks() == []


def test_add_first_task_to_missing_file(cli, task_file, stored_tasks):
    """REQ-001: the first add exits 0, confirms id 1 and stores title/done=false."""
    assert not task_file.exists()
    result = cli.run(["add", "Buy milk"])
    assert result.code == 0
    assert "1" in result.out

    tasks = stored_tasks()
    assert len(tasks) == 1
    record = tasks[0]
    assert record["id"] == 1
    assert record["title"] == "Buy milk"
    assert record["done"] is False


def test_second_add_gets_the_next_id(cli, stored_tasks):
    """REQ-001: with task 1 already stored, a second add is stored with id 2."""
    first = cli.run(["add", "Buy milk"])
    assert first.code == 0

    second = cli.run(["add", "Write report"])
    assert second.code == 0
    assert "2" in second.out

    by_id = {task["id"]: task for task in stored_tasks()}
    assert sorted(by_id) == [1, 2]
    assert by_id[1]["title"] == "Buy milk"
    assert by_id[2]["title"] == "Write report"
    assert by_id[2]["done"] is False


def test_accepts_title_of_exactly_200_characters(cli, stored_tasks, long_title):
    """REQ-001: a 200-character title is accepted and stored verbatim."""
    title = long_title(200)
    assert len(title) == 200

    result = cli.run(["add", title])
    assert result.code == 0

    tasks = stored_tasks()
    assert len(tasks) == 1
    assert tasks[0]["title"] == title


def test_rejects_empty_title(cli, task_file, stored_tasks):
    """REQ-011: an empty title exits 1 with 'Title is required' and stores nothing."""
    result = cli.run(["add", ""])
    assert result.code == 1
    assert "Title is required" in result.output
    _assert_no_tasks_stored(task_file, stored_tasks)


def test_rejects_whitespace_only_title(cli, task_file, stored_tasks):
    """REQ-011: a whitespace-only title exits 1 with 'Title is required'."""
    result = cli.run(["add", "   "])
    assert result.code == 1
    assert "Title is required" in result.output
    _assert_no_tasks_stored(task_file, stored_tasks)


def test_rejects_title_longer_than_200_characters(cli, task_file, stored_tasks, long_title):
    """REQ-011: a 201-character title exits 1 mentioning the 200-character limit."""
    title = long_title(201)
    assert len(title) == 201

    result = cli.run(["add", title])
    assert result.code == 1
    assert "200" in result.output
    _assert_no_tasks_stored(task_file, stored_tasks)


def test_stored_task_has_utc_iso_created_timestamp(cli, stored_tasks):
    """REQ-017: the stored 'created' field is an ISO 8601 UTC timestamp."""
    assert cli.run(["add", "Buy milk"]).code == 0

    tasks = stored_tasks()
    assert len(tasks) == 1
    created = tasks[0]["created"]
    assert isinstance(created, str)
    assert _CREATED_PATTERN.match(created), created


def test_added_task_is_visible_to_a_second_app_instance(cli, task_file):
    """REQ-014: the new task is written to disk before exit and reloads later."""
    assert cli.run(["add", "Buy milk"]).code == 0

    fresh = create_app(task_file=task_file)

    service = _from_container(fresh, "service", "task_service")
    titles = [task.title for task in service.list_tasks()]
    assert titles == ["Buy milk"]

    fresh_cli = _from_container(fresh, "cli", "CLI")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fresh_cli.run(["list"])
    assert code == 0
    assert "Buy milk" in out.getvalue()


def test_deleted_id_is_never_reused(cli, seed_tasks, stored_tasks):
    """REQ-018: after deleting task 2, the next added task is stored with id 3."""
    seed_tasks((1, "Buy milk"), (2, "Write report"))

    delete = cli.run(["delete", "2", "--yes"])
    assert delete.code == 0

    added = cli.run(["add", "New task"])
    assert added.code == 0

    by_id = {task["id"]: task for task in stored_tasks()}
    assert sorted(by_id) == [1, 3]
    assert by_id[3]["title"] == "New task"
