"""Acceptance tests for editing a task title (UC-05 / REQ-007, REQ-011, REQ-014)."""

from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from typing import Any, Dict, Iterable, List

from todo.api.cli import Cli
from todo.app import create_app


def _record_for(records: Iterable[Dict[str, Any]], task_id: int) -> Dict[str, Any]:
    """Return the stored record with ``task_id`` or fail with a useful message."""
    for record in records:
        if int(record["id"]) == task_id:
            return record
    raise AssertionError(f"task {task_id} not found in stored records: {list(records)!r}")


def _service_from(application: Any) -> Any:
    """Get the task service exposed by ``create_app()``."""
    service = getattr(application, "service", None)
    if service is None:
        service = getattr(application, "task_service", None)
    if service is None:
        raise AssertionError("create_app() did not expose a task service")
    return service


def _run_cli(cli_object: Any, argv: List[str]) -> tuple[int, str, str]:
    """Run a CLI object and capture its exit code, stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_object.run(list(argv))
    return int(code or 0), out.getvalue(), err.getvalue()


def test_edit_updates_title_and_exits_zero(cli, seed_tasks, stored_tasks, make_task):
    """REQ-007: editing a task replaces its title and exits with code 0."""
    seed_tasks(make_task(1, "Buy milk"))

    result = cli.run(["edit", "1", "Buy oat milk"])

    assert result.code == 0
    assert _record_for(stored_tasks(), 1)["title"] == "Buy oat milk"


def test_edit_preserves_id_done_flag_and_created_timestamp(
    cli, seed_tasks, stored_tasks, make_task
):
    """REQ-007: an edit leaves the id, done flag and created timestamp unchanged."""
    seed_tasks(make_task(1, "Buy milk", done=True))
    before = dict(_record_for(stored_tasks(), 1))

    result = cli.run(["edit", "1", "Buy oat milk"])

    assert result.code == 0
    after = _record_for(stored_tasks(), 1)
    assert after["title"] == "Buy oat milk"
    assert after["id"] == before["id"]
    assert after["done"] == before["done"]
    assert after["created"] == before["created"]


def test_edit_rejects_empty_title_and_keeps_old_title(
    cli, seed_tasks, stored_tasks, make_task
):
    """REQ-007, REQ-011: an empty replacement title is rejected and nothing changes."""
    seed_tasks(make_task(1, "Buy milk"))
    before = dict(_record_for(stored_tasks(), 1))

    result = cli.run(["edit", "1", ""])

    assert result.code == 1
    assert "Title is required" in result.output
    after = _record_for(stored_tasks(), 1)
    assert after["title"] == "Buy milk"
    assert after == before
    assert len(stored_tasks()) == 1


def test_edit_rejects_whitespace_only_title_without_modifying_store(
    cli, seed_tasks, stored_tasks, read_raw, make_task
):
    """REQ-011: a whitespace-only title is rejected and the task file is untouched."""
    seed_tasks(make_task(1, "Buy milk"))
    before_raw = read_raw()

    result = cli.run(["edit", "1", "   "])

    assert result.code == 1
    assert "Title is required" in result.output
    assert _record_for(stored_tasks(), 1)["title"] == "Buy milk"
    assert read_raw() == before_raw


def test_edit_rejects_title_longer_than_200_characters(
    cli, seed_tasks, stored_tasks, read_raw, make_task, long_title
):
    """REQ-011: a 201-character title is rejected with the 200-character limit."""
    seed_tasks(make_task(1, "Buy milk"))
    before_raw = read_raw()

    result = cli.run(["edit", "1", long_title(201)])

    assert result.code == 1
    assert "200" in result.output
    assert _record_for(stored_tasks(), 1)["title"] == "Buy milk"
    assert read_raw() == before_raw


def test_edit_accepts_title_of_exactly_200_characters(
    cli, seed_tasks, stored_tasks, make_task, long_title
):
    """REQ-011: a title of exactly 200 characters is accepted."""
    title = long_title(200)
    seed_tasks(make_task(1, "Buy milk"))

    result = cli.run(["edit", "1", title])

    assert result.code == 0
    assert _record_for(stored_tasks(), 1)["title"] == title


def test_edit_changes_only_the_target_task(cli, seed_tasks, stored_tasks, make_task):
    """REQ-007: editing one task leaves every other stored task unchanged."""
    seed_tasks(make_task(1, "Buy milk"), make_task(2, "Write report", done=True))
    before_first = dict(_record_for(stored_tasks(), 1))

    result = cli.run(["edit", "2", "Write final report"])

    assert result.code == 0
    assert _record_for(stored_tasks(), 1) == before_first
    assert _record_for(stored_tasks(), 2)["title"] == "Write final report"


def test_edit_persists_across_new_app_instance(cli, seed_tasks, task_file, make_task):
    """REQ-014: an edited title and its done flag are visible in a later invocation."""
    seed_tasks(make_task(1, "Buy milk", done=True))

    result = cli.run(["edit", "1", "Buy oat milk"])
    assert result.code == 0

    fresh_app = create_app(task_file=task_file)
    fresh_cli = Cli(_service_from(fresh_app))
    code, out, _err = _run_cli(fresh_cli, ["list"])

    assert code == 0
    matching = [line for line in out.splitlines() if "Buy oat milk" in line]
    assert matching, f"edited title not shown by a fresh process: {out!r}"
    assert "[x]" in matching[0]
    assert "Buy milk" not in out
