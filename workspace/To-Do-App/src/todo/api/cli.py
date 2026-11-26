"""Command-line front end for the todo application.

The :class:`Cli` parses ``argv`` with :class:`_ArgumentParser`, dispatches the
resulting command to :class:`todo.services.task_service.TaskService`, renders
task lines and error messages, and returns the process exit code.

Implements REQ-001, REQ-002, REQ-008, REQ-009, REQ-012, REQ-019, REQ-020 and
NFR-002 (standard library only, Python 3.9+).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, NoReturn

from todo.domain.errors import TodoError, ValidationError
from todo.domain.task import FILTER_ALL, FILTER_DONE, FILTER_OPEN, Task
from todo.services.task_service import TaskService

__all__ = ["Cli", "_ArgumentParser"]

#: Sub-command names accepted by the CLI.
_COMMANDS: tuple[str, ...] = ("add", "list", "done", "undo", "edit", "delete")

#: Message printed by a list command that finds no matching task (REQ-019).
_EMPTY_LIST_MESSAGE: str = "No tasks found."


class _ArgumentParser(argparse.ArgumentParser):
    """``argparse`` parser that reports every parse failure as an error.

    ``argparse`` normally terminates the process with :class:`SystemExit` for
    an unknown option, a missing value or a badly formed id.  Overriding
    :meth:`error` turns those failures into a :class:`ValidationError` so the
    CLI can print a message and exit with code 1 (REQ-009, REQ-012).
    """

    def error(self, message: str) -> NoReturn:
        """Raise :class:`ValidationError` instead of exiting (REQ-009, REQ-012)."""
        raise ValidationError(message)


class Cli:
    """Parse command-line arguments, run commands and render the output.

    The instance keeps a reference to the :class:`TaskService` it delegates to
    and remembers the last normalised ``argv`` it worked on.
    """

    #: Program name used in ``--help`` output.
    PROG: str = "todo"

    def __init__(self, service: TaskService) -> None:
        self.service: TaskService = service
        self.argv: list[str] = []
        self._parser: _ArgumentParser = self._build_parser()

    # ------------------------------------------------------------------
    # Argument parsing
    # ------------------------------------------------------------------
    def parse_argv(self, argv: list[str]) -> dict[str, Any]:
        """Parse ``argv`` into a normalised command dictionary.

        The returned mapping always contains ``"command"`` and, depending on
        the command, ``"title"``, ``"id"``, ``"filter"`` or ``"confirmed"``.
        Any parsing problem raises :class:`ValidationError` (REQ-009, REQ-012).
        """
        self.argv = self._normalize_argv(argv)
        namespace = self._parser.parse_args(self.argv)
        command = namespace.command

        options: dict[str, Any] = {"command": command}

        if command == "add":
            options["title"] = self._title_or_empty(namespace)
        elif command == "list":
            options["filter"] = self._filter_flag(namespace)
        elif command in ("done", "undo", "delete", "edit"):
            options["id"] = self._parse_task_id(namespace.task_id)
            if command == "edit":
                options["title"] = self._title_or_empty(namespace)
            elif command == "delete":
                options["confirmed"] = bool(namespace.confirmed)

        return options

    def _build_parser(self) -> _ArgumentParser:
        """Build the top level parser with one sub-parser per command."""
        parser = _ArgumentParser(
            prog=self.PROG,
            description="A simple single-user to-do list.",
        )
        subparsers = parser.add_subparsers(
            dest="command",
            metavar="command",
            required=True,
        )

        # REQ-001 / REQ-011: add a task with a 1-200 character title.
        # ``nargs="*"`` keeps unquoted multi-word titles together.
        add_parser = subparsers.add_parser("add", help="Add a new task.")
        add_parser.add_argument(
            "title",
            nargs="*",
            default=[],
            metavar="title",
            help="Task title (1-200 characters).",
        )

        # REQ-002 / REQ-003 / REQ-004: list all, open or completed tasks.
        list_parser = subparsers.add_parser("list", help="List tasks.")
        filters = list_parser.add_mutually_exclusive_group()
        filters.add_argument(
            "--open",
            dest="open_only",
            action="store_true",
            help="Show only open tasks.",
        )
        filters.add_argument(
            "--done",
            dest="done_only",
            action="store_true",
            help="Show only completed tasks.",
        )

        # REQ-005: mark a task as done.
        done_parser = subparsers.add_parser("done", help="Mark a task as done.")
        done_parser.add_argument(
            "task_id",
            nargs="?",
            default=None,
            metavar="id",
            help="Id of the task.",
        )

        # REQ-006: mark a task as open again.
        undo_parser = subparsers.add_parser("undo", help="Mark a task as open again.")
        undo_parser.add_argument(
            "task_id",
            nargs="?",
            default=None,
            metavar="id",
            help="Id of the task.",
        )

        # REQ-007: replace the title of a task.
        edit_parser = subparsers.add_parser("edit", help="Change the title of a task.")
        edit_parser.add_argument(
            "task_id",
            nargs="?",
            default=None,
            metavar="id",
            help="Id of the task.",
        )
        edit_parser.add_argument(
            "title",
            nargs="*",
            default=[],
            metavar="title",
            help="New task title (1-200 characters).",
        )

        # REQ-008 / REQ-009: delete a task, but only with --yes.
        delete_parser = subparsers.add_parser("delete", help="Delete a task.")
        delete_parser.add_argument(
            "task_id",
            nargs="?",
            default=None,
            metavar="id",
            help="Id of the task.",
        )
        delete_parser.add_argument(
            "--yes",
            dest="confirmed",
            action="store_true",
            help="Confirm the deletion (required).",
        )

        return parser

    @staticmethod
    def _normalize_argv(argv: list[str]) -> list[str]:
        """Drop a leading program name and re-join multi-word titles."""
        args = [str(item) for item in argv]
        if not args:
            return args
        first = args[0]
        if not (first in _COMMANDS or first.startswith("-")):
            rest = args[1:]
            if rest and (rest[0] in _COMMANDS or rest[0] in ("-h", "--help")):
                args = rest
            elif first.endswith(".py") or "/" in first or "\\" in first:
                args = rest
        return Cli._join_title_arguments(args)

    @staticmethod
    def _join_title_arguments(args: list[str]) -> list[str]:
        """Join the separate words of an ``add`` / ``edit`` title.

        ``python -m todo add Buy milk`` arrives as three arguments; the title
        is the remainder joined with single spaces (REQ-001, REQ-007).
        """
        if not args:
            return list(args)
        if args[0] == "add" and len(args) > 2:
            return ["add", " ".join(args[1:])]
        if args[0] == "edit" and len(args) > 3:
            return ["edit", args[1], " ".join(args[2:])]
        return args

    @staticmethod
    def _title_or_empty(namespace: argparse.Namespace) -> str:
        """Return the raw ``title`` argument, normalising it to a string."""
        value = getattr(namespace, "title", None)
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return " ".join(str(part) for part in value)
        return str(value)

    @staticmethod
    def _filter_flag(namespace: argparse.Namespace) -> str:
        """Translate ``--open`` / ``--done`` into a filter constant."""
        if getattr(namespace, "open_only", False):
            return FILTER_OPEN
        if getattr(namespace, "done_only", False):
            return FILTER_DONE
        return FILTER_ALL

    @staticmethod
    def _parse_task_id(raw: str | None) -> int:
        """Convert the raw id argument to an ``int`` (REQ-012)."""
        if raw is None:
            raise ValidationError("A task id is required.")
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            raise ValidationError(f"Task id must be an integer: {raw}") from None

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def run(self, argv: list[str]) -> int:
        """Execute the command described by ``argv`` and return the exit code."""
        try:
            options = self.parse_argv(argv)
            self._dispatch(options)
        except TodoError as error:
            self.print_error(error)
            return error.exit_code
        except SystemExit as exc:  # ``--help`` finished the parser successfully
            code = exc.code
            return code if isinstance(code, int) else 0
        return 0

    def _dispatch(self, options: dict[str, Any]) -> None:
        """Call the matching :class:`TaskService` method and print the result."""
        command = options["command"]

        if command == "add":
            task = self.service.create_task(options["title"])
            print(f"Added task {task.id}: {task.title}")  # REQ-001

        elif command == "list":
            tasks = self.service.list_tasks(options["filter"])
            if not tasks:
                print(_EMPTY_LIST_MESSAGE)  # REQ-019
                return
            for task in tasks:  # REQ-002, REQ-003, REQ-004
                print(self.format_task(task))  # REQ-020

        elif command == "done":
            self.service.mark_done(options["id"])  # REQ-005
            print(f"Task {options['id']} marked as done.")

        elif command == "undo":
            self.service.mark_open(options["id"])  # REQ-006
            print(f"Task {options['id']} marked as open.")

        elif command == "edit":
            self.service.edit_title(options["id"], options["title"])  # REQ-007
            print(f"Task {options['id']} updated: {options['title']}")

        elif command == "delete":
            task_id = options["id"]
            self.service.delete_task(task_id, options["confirmed"])  # REQ-008/REQ-009
            print(f"Deleted task {task_id}.")

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    @staticmethod
    def format_task(task: Task) -> str:
        """Render one task as ``"<id> [ ] <title>"`` or ``"<id> [x] <title>"``.

        Implements the list format of REQ-020 with exactly one space between
        the id, the done indicator and the title (regression fix for CR-001).
        """
        indicator = "[x]" if task.done else "[ ]"
        return f"{task.id} {indicator} {task.title}"

    @staticmethod
    def print_error(error: TodoError) -> None:
        """Print the message of a failed command to standard error."""
        print(error.to_message(), file=sys.stderr)
