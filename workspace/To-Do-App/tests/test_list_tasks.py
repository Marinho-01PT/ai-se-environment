"""Acceptance tests for ``python -m todo list`` (UC-02).

The suite always starts from the same store: task 1 "Buy milk" (open) and
task 2 "Write report" (done), written straight into the JSON task file with
the ``seed_tasks`` fixture.  Every test drives the real ``Cli`` from the
wired application container, so the behaviour under test is exactly what a
user gets from the command line.

Requirements covered: REQ-002, REQ-003, REQ-004, REQ-014, REQ-019, REQ-020,
NFR-001.
"""

from __future__ import annotations

import re
import time
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from typing import Any, Sequence, Tuple

from todo.api.cli import Cli
from todo.app import create_app

OPEN_MILK_LINE = "1 [ ] Buy milk"
DONE_REPORT_LINE = "2 [x] Write report"
DONE_MILK_LINE = "1 [x] Buy milk"
OPEN_REPORT_LINE = "2 [ ] Write report"
EMPTY_MESSAGE = "No tasks found."
TASK_LINE_PATTERN = re.compile(r"^\d+ \[[ x]\] .+$")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _seed_open_milk_and_done_report(seed_tasks, make_task) -> None:
    """Store task 1 "Buy milk" (open) and task 2 "Write report" (done)."""
    seed_tasks(
        make_task(1, "Buy milk", done=False),
        make_task(2, "Write report", done=True),
    )


def _cli_object(app_container: Any) -> Any:
    """Return the ``Cli`` held by an application container."""
    cli_object = getattr(app_container, "cli", None)
    if cli_object is None:
        cli_object = getattr(app_container, "CLI", None)
    if cli_object is None:
        service = getattr(app_container, "service", None)
        if service is None:
            service = getattr(app_container, "task_service")
        cli_object = Cli(service)
    return cli_object


def _run(cli_object: Any, argv: Sequence[str]) -> Tuple[int, str, str]:
    """Run ``argv`` capturing stdout/stderr, for a freshly built app."""
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_object.run(list(argv))
    if code is None:
        code = 0
    return int(code), out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------- #
# REQ-002 - list everything
# --------------------------------------------------------------------------- #
def test_list_shows_open_and_done_tasks(cli, seed_tasks, make_task):
    """REQ-002: plain ``list`` shows every task, open and done, with exit code 0."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list"])

    assert result.code == 0
    assert OPEN_MILK_LINE in result.lines
    assert DONE_REPORT_LINE in result.lines
    assert len(result.lines) == 2


def test_list_does_not_hide_done_tasks(cli, seed_tasks, make_task):
    """REQ-002: a done task is still part of the plain ``list`` output."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list"])

    assert result.code == 0
    assert "Write report" in result.out
    assert "Buy milk" in result.out


# --------------------------------------------------------------------------- #
# REQ-003 - list only open tasks
# --------------------------------------------------------------------------- #
def test_list_open_shows_only_open_tasks(cli, seed_tasks, make_task):
    """REQ-003: ``list --open`` shows id 1 and hides the done task id 2."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list", "--open"])

    assert result.code == 0
    assert OPEN_MILK_LINE in result.lines
    assert "Buy milk" in result.out
    assert "Write report" not in result.out
    assert DONE_REPORT_LINE not in result.lines
    assert len(result.lines) == 1


# --------------------------------------------------------------------------- #
# REQ-004 - list only completed tasks
# --------------------------------------------------------------------------- #
def test_list_done_shows_only_completed_tasks(cli, seed_tasks, make_task):
    """REQ-004: ``list --done`` shows id 2 and hides the open task id 1."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list", "--done"])

    assert result.code == 0
    assert DONE_REPORT_LINE in result.lines
    assert "Write report" in result.out
    assert "Buy milk" not in result.out
    assert OPEN_MILK_LINE not in result.lines
    assert len(result.lines) == 1


# --------------------------------------------------------------------------- #
# REQ-020 - consistent list output format
# --------------------------------------------------------------------------- #
def test_list_renders_exact_line_format(cli, seed_tasks, make_task):
    """REQ-020: open tasks render as "1 [ ] Buy milk", done ones as "2 [x] Write report"."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list"])

    assert result.code == 0
    assert OPEN_MILK_LINE in result.lines
    assert DONE_REPORT_LINE in result.lines


def test_open_task_line_has_single_space_separators(cli, seed_tasks, make_task):
    """REQ-020: an open task renders exactly as "1 [ ] Buy milk" (regression for CR-001)."""
    seed_tasks(make_task(1, "Buy milk", done=False))

    result = cli.run(["list"])

    assert result.code == 0
    assert result.lines == [OPEN_MILK_LINE]


def test_done_task_line_has_single_space_separators(cli, seed_tasks, make_task):
    """REQ-020: a done task renders exactly as "2 [x] Write report" (regression for CR-001)."""
    seed_tasks(make_task(2, "Write report", done=True))

    result = cli.run(["list"])

    assert result.code == 0
    assert result.lines == [DONE_REPORT_LINE]


def test_every_listed_task_is_one_line_with_id_marker_and_title(cli, seed_tasks, make_task):
    """REQ-020: each task occupies exactly one line with id, done indicator and title."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)

    result = cli.run(["list"])

    assert result.code == 0
    assert result.lines, "list printed nothing for a store with two tasks"
    for line in result.lines:
        assert TASK_LINE_PATTERN.match(line), f"unexpected list line: {line!r}"


# --------------------------------------------------------------------------- #
# REQ-019 - empty list output
# --------------------------------------------------------------------------- #
def test_list_on_empty_store_prints_empty_message(cli):
    """REQ-019: ``list`` on an empty store prints "No tasks found." and exits 0."""
    result = cli.run(["list"])

    assert result.code == 0
    assert EMPTY_MESSAGE in result.out


def test_list_open_on_empty_store_prints_empty_message(cli):
    """REQ-019: ``list --open`` with no stored tasks prints "No tasks found." and exits 0."""
    result = cli.run(["list", "--open"])

    assert result.code == 0
    assert EMPTY_MESSAGE in result.out


def test_list_done_when_nothing_is_done_prints_empty_message(cli, seed_tasks, make_task):
    """REQ-019: ``list --done`` with only an open task prints "No tasks found." and exits 0."""
    seed_tasks(make_task(1, "Buy milk", done=False))

    result = cli.run(["list", "--done"])

    assert result.code == 0
    assert EMPTY_MESSAGE in result.out
    assert "Buy milk" not in result.out


def test_list_open_when_everything_is_done_prints_empty_message(cli, seed_tasks, make_task):
    """REQ-019: ``list --open`` when all tasks are done prints "No tasks found." and exits 0."""
    seed_tasks(make_task(1, "Buy milk", done=True))

    result = cli.run(["list", "--open"])

    assert result.code == 0
    assert EMPTY_MESSAGE in result.out
    assert "Buy milk" not in result.out


# --------------------------------------------------------------------------- #
# REQ-014 - persistence across process invocations
# --------------------------------------------------------------------------- #
def test_list_reads_tasks_created_and_completed_in_earlier_invocations(
    cli, task_file, stored_tasks
):
    """REQ-014: a fresh app instance on the same file still lists both tasks, task 1 done."""
    assert cli.run(["add", "Buy milk"]).code == 0
    assert cli.run(["add", "Write report"]).code == 0
    assert cli.run(["done", "1"]).code == 0

    fresh_app = create_app(task_file=task_file)
    code, out, err = _run(_cli_object(fresh_app), ["list"])

    assert code == 0, f"fresh process failed: {err!r}"
    lines = out.splitlines()
    assert DONE_MILK_LINE in lines
    assert OPEN_REPORT_LINE in lines
    assert len(lines) == 2

    records = {int(record["id"]): record for record in stored_tasks()}
    assert records[1]["done"] is True
    assert records[2]["done"] is False


def test_list_state_is_unchanged_by_a_read_only_invocation(cli, seed_tasks, make_task, stored_tasks):
    """REQ-014: listing does not alter the stored tasks, they stay available afterwards."""
    _seed_open_milk_and_done_report(seed_tasks, make_task)
    before = stored_tasks()

    assert cli.run(["list"]).code == 0
    assert cli.run(["list", "--open"]).code == 0
    assert cli.run(["list", "--done"]).code == 0

    assert stored_tasks() == before


# --------------------------------------------------------------------------- #
# NFR-001 - listing 1,000 tasks stays well inside one second
# --------------------------------------------------------------------------- #
def test_list_1000_tasks_finishes_within_one_second(cli, seed_tasks, make_task):
    """NFR-001: listing 1,000 stored tasks succeeds well inside a one second budget."""
    seed_tasks(
        *[
            make_task(task_id, f"Task number {task_id}", done=(task_id % 2 == 0))
            for task_id in range(1, 1001)
        ]
    )

    start = time.perf_counter()
    result = cli.run(["list"])
    elapsed = time.perf_counter() - start

    assert result.code == 0
    assert len(result.lines) == 1000
    assert elapsed < 1.0, f"listing 1,000 tasks took {elapsed:.3f}s"
