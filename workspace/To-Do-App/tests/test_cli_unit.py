"""Unit tests for the command-line layer (``todo.api.cli``).

The tests drive the ``Cli`` directly with a tiny stub service so that no real
storage is involved: they pin down argument parsing, list rendering, the empty
state message, error rendering and the process exit codes.

CR-001: REQ-020 requires exactly one space between the id, the done indicator
and the title ("1 [ ] Buy milk"), so the rendering assertions below are exact
string comparisons and a regression test drives ``list`` end-to-end.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import pytest

from todo.api.cli import Cli, _ArgumentParser
from todo.domain.errors import (
    StorageError,
    TaskNotFoundError,
    TodoError,
    ValidationError,
)
from todo.domain.task import Task

CREATED = "2030-01-07T12:00:00Z"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _StubService:
    """Stand-in for ``TaskService``: records calls and optionally raises."""

    def __init__(self, tasks=None, error=None):
        self.tasks = list(tasks or [])
        self.error = error
        self.calls = []

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.error is not None:
            raise self.error

    def create_task(self, *args, **kwargs):
        self._record("create_task", *args, **kwargs)
        return None

    def list_tasks(self, *args, **kwargs):
        self._record("list_tasks", *args, **kwargs)
        return list(self.tasks)

    def mark_done(self, *args, **kwargs):
        self._record("mark_done", *args, **kwargs)
        return None

    def mark_open(self, *args, **kwargs):
        self._record("mark_open", *args, **kwargs)
        return None

    def edit_title(self, *args, **kwargs):
        self._record("edit_title", *args, **kwargs)
        return None

    def delete_task(self, *args, **kwargs):
        self._record("delete_task", *args, **kwargs)
        return None


def _cli(service=None) -> Cli:
    """Build a ``Cli`` wired to the stub service (or the one given)."""
    return Cli(_StubService() if service is None else service)


def _make_task(task_id: int, title: str, done: bool = False) -> Task:
    """Build a ``Task`` entity without touching any storage."""
    record = {
        "id": int(task_id),
        "title": str(title),
        "done": bool(done),
        "created": CREATED,
    }
    try:
        return Task.from_dict(record)
    except TypeError:  # pragma: no cover - defensive for alternative signatures
        return Task(**record)


# --------------------------------------------------------------------------- #
# argv normalisation and title extraction
# --------------------------------------------------------------------------- #
def test_normalize_argv_joins_multi_word_title():
    """REQ-012: "add Buy milk" is normalised into a single title argument."""
    cli = _cli()
    assert cli._normalize_argv(["add", "Buy", "milk"]) == ["add", "Buy milk"]


def test_normalize_argv_keeps_other_commands_untouched():
    """REQ-012: commands and flags that carry no title are left as given."""
    cli = _cli()
    assert cli._normalize_argv(["list"]) == ["list"]
    assert cli._normalize_argv(["list", "--open"]) == ["list", "--open"]
    assert cli._normalize_argv(["add", "Milk"]) == ["add", "Milk"]


def test_title_or_empty_returns_the_joined_title():
    """REQ-012: the parsed add command yields the whole title as one string."""
    cli = _cli()
    namespace = cli._build_parser().parse_args(
        cli._normalize_argv(["add", "Buy", "milk"])
    )
    assert cli._title_or_empty(namespace) == "Buy milk"


def test_title_or_empty_returns_empty_string_when_no_title_is_given():
    """REQ-012: a command without a title yields an empty title, not an error."""
    cli = _cli()
    namespace = cli._build_parser().parse_args(["list"])
    assert cli._title_or_empty(namespace) == ""


# --------------------------------------------------------------------------- #
# list filter flag
# --------------------------------------------------------------------------- #
def test_filter_flag_maps_open_done_and_plain_list():
    """REQ-012: --open, --done and plain list map to their own filters."""
    cli = _cli()
    parser = cli._build_parser()
    assert cli._filter_flag(parser.parse_args(["list", "--open"])) == "open"
    assert cli._filter_flag(parser.parse_args(["list", "--done"])) == "done"
    assert cli._filter_flag(parser.parse_args(["list"])) in (None, "", "all")


# --------------------------------------------------------------------------- #
# task id parsing
# --------------------------------------------------------------------------- #
def test_parse_task_id_converts_a_numeric_string():
    """REQ-012: a numeric id argument is converted to an int."""
    cli = _cli()
    assert cli._parse_task_id("7") == 7


def test_parse_task_id_rejects_a_non_numeric_id():
    """REQ-012: a non-numeric id is rejected with an error mentioning an integer."""
    cli = _cli()
    with pytest.raises(ValidationError) as excinfo:
        cli._parse_task_id("abc")
    error = excinfo.value
    assert isinstance(error, TodoError)
    assert error.exit_code == 1
    assert "integer" in str(error).lower()


def test_parse_task_id_rejects_a_missing_id():
    """REQ-012: a missing id is rejected with an error saying an id is required."""
    cli = _cli()
    with pytest.raises(ValidationError) as excinfo:
        cli._parse_task_id(None)
    error = excinfo.value
    assert error.exit_code == 1
    message = str(error).lower()
    assert "id" in message
    assert "required" in message


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def test_format_task_renders_open_and_done_lines():
    """REQ-020 (CR-001): a task renders as "<id> [ ] <title>" / "<id> [x] <title>"."""
    cli = _cli()
    open_line = cli.format_task(_make_task(1, "Buy milk", done=False))
    done_line = cli.format_task(_make_task(2, "Write report", done=True))

    assert open_line == "1 [ ] Buy milk"
    assert done_line == "2 [x] Write report"
    # Regression for CR-001: no double space anywhere in the rendered line.
    assert "  " not in open_line
    assert "  " not in done_line


def test_list_renders_tasks_with_exactly_one_space_after_the_id(
    cli, seed_tasks, make_task
):
    """REQ-020 (CR-001): list prints "1 [ ] Buy milk" and "2 [x] Write report"."""
    seed_tasks(
        make_task(1, "Buy milk", done=False),
        make_task(2, "Write report", done=True),
    )

    result = cli.run(["list"])

    assert result.code == 0
    assert "1 [ ] Buy milk" in result.lines
    assert "2 [x] Write report" in result.lines
    assert result.lines == ["1 [ ] Buy milk", "2 [x] Write report"]
    for line in result.lines:
        assert "  " not in line


def test_list_with_no_tasks_prints_empty_state_message(capsys):
    """REQ-019: an empty task list prints "No tasks found." and exits 0."""
    cli = _cli(_StubService(tasks=[]))
    code = cli.run(["list"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.strip() == "No tasks found."


def test_list_done_with_no_matching_tasks_prints_empty_state_message(capsys):
    """REQ-019: --done without matching tasks prints "No tasks found." and exits 0."""
    cli = _cli(_StubService(tasks=[]))
    code = cli.run(["list", "--done"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.strip() == "No tasks found."


# --------------------------------------------------------------------------- #
# argument parser error behaviour
# --------------------------------------------------------------------------- #
def test_argument_parser_reports_failures_as_todo_error():
    """REQ-012: a parse failure raises a TodoError with exit code 1, not SystemExit."""
    parser = _cli()._build_parser()
    assert isinstance(parser, _ArgumentParser)
    assert isinstance(parser, argparse.ArgumentParser)
    with pytest.raises(TodoError) as excinfo:
        parser.error("something went wrong")
    assert excinfo.value.exit_code == 1
    assert "something went wrong" in str(excinfo.value)


def test_argument_parser_turns_unknown_command_into_todo_error():
    """REQ-012: an unknown command is reported as a TodoError with exit code 1."""
    parser = _cli()._build_parser()
    with pytest.raises(TodoError) as excinfo:
        parser.parse_args(["definitely-not-a-command"])
    assert excinfo.value.exit_code == 1


def test_run_returns_one_for_an_unparsable_command(capsys):
    """REQ-012: an unknown command exits 1 and prints an error message."""
    cli = _cli()
    code = cli.run(["definitely-not-a-command"])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() != ""


# --------------------------------------------------------------------------- #
# error rendering and exit codes
# --------------------------------------------------------------------------- #
def test_print_error_writes_the_message_to_stderr(capsys):
    """REQ-010: print_error writes the error message to stderr, not stdout."""
    cli = _cli()
    cli.print_error(TaskNotFoundError(99))
    captured = capsys.readouterr()
    assert "99" in captured.err
    assert captured.out == ""


def test_run_returns_zero_when_the_command_succeeds(capsys):
    """REQ-010: a command that completes normally returns exit code 0."""
    cli = _cli(_StubService())
    assert cli.run(["done", "7"]) == 0


def test_run_returns_one_and_names_the_unknown_id(capsys):
    """REQ-010: an unknown id exits 1 and the error message names the id."""
    cli = _cli(_StubService(error=TaskNotFoundError(99)))
    code = cli.run(["done", "99"])
    captured = capsys.readouterr()
    assert code == 1
    assert "99" in captured.err


def test_run_returns_one_for_a_corrupt_task_file(capsys):
    """REQ-016: a corrupt task file exits 1 and the error names the file path."""
    cli = _cli(_StubService(error=StorageError("/tmp/tasks.json")))
    code = cli.run(["add", "Buy milk"])
    captured = capsys.readouterr()
    assert code == 1
    assert "/tmp/tasks.json" in captured.err


# --------------------------------------------------------------------------- #
# standard-library-only import (NFR-002)
# --------------------------------------------------------------------------- #
def test_app_and_main_import_with_only_the_standard_library():
    """NFR-002: todo.app and todo.__main__ import with site-packages disabled."""
    import todo

    package_root = Path(todo.__file__).resolve().parent.parent
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(package_root)
    environment.pop("TODO_FILE", None)

    result = subprocess.run(
        [sys.executable, "-S", "-c", "import todo.app; import todo.__main__"],
        cwd=str(package_root),
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
