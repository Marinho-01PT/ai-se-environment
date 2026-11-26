"""Unit tests for :class:`todo.services.task_service.TaskService`.

The service is exercised against a real :class:`JsonTaskRepository` writing to
the isolated ``task_file`` provided by the shared fixtures, so every test also
checks the persistence contract without going through the CLI.
"""

from __future__ import annotations

import pytest

from todo.domain.errors import TaskNotFoundError, ValidationError
from todo.persistence.json_repository import JsonTaskRepository
from todo.services.task_service import TaskService
import todo.services.task_service as _task_service


FILTER_OPEN = getattr(_task_service, "FILTER_OPEN", "open")
FILTER_DONE = getattr(_task_service, "FILTER_DONE", "done")


def _new_service(task_file) -> TaskService:
    """Build a second, independent service instance over the same file."""
    return TaskService(JsonTaskRepository(path=str(task_file)))


def _ids(tasks) -> list[int]:
    return [task.id for task in tasks]


def _invoke_with_id(service: TaskService, operation: str, task_id):
    """Call one id-addressed service operation with a valid remaining argument."""
    if operation == "edit_title":
        return service.edit_title(task_id, "New title")
    if operation == "delete_task":
        return service.delete_task(task_id, confirmed=True)
    return getattr(service, operation)(task_id)


# --------------------------------------------------------------------------- #
# REQ-001 / REQ-011 -- create_task
# --------------------------------------------------------------------------- #
def test_create_task_stores_first_task_with_id_one_and_done_false(service, task_file):
    """REQ-001: the first task gets id 1, the given title and done=false."""
    task = service.create_task("Buy milk")

    assert task.id == 1
    assert task.title == "Buy milk"
    assert task.done is False
    assert isinstance(task.created, str)
    assert "T" in task.created

    stored = _new_service(task_file).list_tasks()
    assert len(stored) == 1
    assert stored[0].id == 1
    assert stored[0].title == "Buy milk"
    assert stored[0].done is False


def test_create_task_allocates_strictly_increasing_ids(service):
    """REQ-001: creating a second task allocates the next id, 2."""
    first = service.create_task("Buy milk")
    second = service.create_task("Write report")

    assert first.id == 1
    assert second.id == 2
    assert _ids(service.list_tasks()) == [1, 2]


def test_create_task_accepts_title_of_exactly_200_characters(service, long_title):
    """REQ-001: a title of exactly 200 characters is accepted and stored fully."""
    title = long_title(200)
    assert len(title) == 200

    task = service.create_task(title)

    assert task.title == title
    assert len(service.list_tasks()[0].title) == 200


def test_create_task_rejects_empty_title(service):
    """REQ-011: an empty title raises ValidationError and stores nothing."""
    with pytest.raises(ValidationError) as exc:
        service.create_task("")

    assert "Title is required" in str(exc.value)
    assert service.list_tasks() == []


def test_create_task_rejects_whitespace_only_title(service):
    """REQ-011: a title consisting only of whitespace is rejected."""
    with pytest.raises(ValidationError) as exc:
        service.create_task("   ")

    assert "Title is required" in str(exc.value)
    assert service.list_tasks() == []


def test_create_task_rejects_title_longer_than_200_characters(service, long_title):
    """REQ-011: a 201-character title is rejected with the 200-character limit."""
    title = long_title(201)
    assert len(title) == 201

    with pytest.raises(ValidationError) as exc:
        service.create_task(title)

    assert "200" in str(exc.value)
    assert service.list_tasks() == []


def test_create_task_does_not_reuse_ids_after_deletion(service):
    """REQ-001: auto-incremented ids keep increasing after a deletion."""
    service.create_task("Buy milk")
    service.create_task("Write report")
    service.delete_task(2, confirmed=True)

    third = service.create_task("Call plumber")

    assert third.id == 3
    assert _ids(service.list_tasks()) == [1, 3]


# --------------------------------------------------------------------------- #
# REQ-002 / REQ-003 / REQ-004 / REQ-019 -- list_tasks
# --------------------------------------------------------------------------- #
def test_list_tasks_returns_all_tasks_in_insertion_order(service):
    """REQ-002: list_tasks returns both open and done tasks in insertion order."""
    service.create_task("Buy milk")
    service.create_task("Write report")
    service.mark_done(2)

    tasks = service.list_tasks()

    assert _ids(tasks) == [1, 2]
    assert tasks[0].title == "Buy milk"
    assert tasks[1].title == "Write report"


def test_list_tasks_open_filter_excludes_done_tasks(service):
    """REQ-003: list_tasks(FILTER_OPEN) returns only tasks with done=false."""
    service.create_task("Buy milk")
    service.create_task("Write report")
    service.mark_done(2)

    tasks = service.list_tasks(FILTER_OPEN)

    assert _ids(tasks) == [1]
    assert tasks[0].title == "Buy milk"


def test_list_tasks_done_filter_returns_only_completed_tasks(service):
    """REQ-004: list_tasks(FILTER_DONE) returns only tasks with done=true."""
    service.create_task("Buy milk")
    service.create_task("Write report")
    service.mark_done(2)

    tasks = service.list_tasks(FILTER_DONE)

    assert _ids(tasks) == [2]
    assert tasks[0].title == "Write report"


def test_list_tasks_returns_empty_list_for_no_tasks(service):
    """REQ-019: listing an empty store returns an empty list for every filter."""
    assert service.list_tasks() == []
    assert service.list_tasks(FILTER_OPEN) == []
    assert service.list_tasks(FILTER_DONE) == []


def test_list_tasks_returns_empty_list_when_no_task_matches_filter(service):
    """REQ-019: a filter with no matching tasks returns an empty list."""
    service.create_task("Buy milk")

    assert service.list_tasks(FILTER_DONE) == []


# --------------------------------------------------------------------------- #
# REQ-005 / REQ-006 -- mark_done and mark_open
# --------------------------------------------------------------------------- #
def test_mark_done_sets_done_true_and_is_idempotent(service):
    """REQ-005: marking a task done succeeds repeatedly and leaves one done task."""
    service.create_task("Buy milk")

    first = service.mark_done(1)
    second = service.mark_done(1)

    assert first.id == 1 and first.done is True
    assert second.id == 1 and second.done is True
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].done is True


def test_mark_open_sets_done_false_and_is_idempotent(service):
    """REQ-006: undo succeeds repeatedly, including on an already-open task."""
    service.create_task("Buy milk")
    service.mark_done(1)

    first = service.mark_open(1)
    second = service.mark_open(1)

    assert first.id == 1 and first.done is False
    assert second.id == 1 and second.done is False
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].done is False


# --------------------------------------------------------------------------- #
# REQ-007 / REQ-011 -- edit_title
# --------------------------------------------------------------------------- #
def test_edit_title_replaces_title_but_keeps_id_done_and_created(service, task_file):
    """REQ-007: editing changes only the title, leaving id, done and created intact."""
    service.create_task("Buy milk")
    service.mark_done(1)
    original = service.list_tasks()[0]

    edited = service.edit_title(1, "Buy oat milk")

    assert edited.id == original.id
    assert edited.done == original.done is True
    assert edited.created == original.created
    assert edited.title == "Buy oat milk"

    stored = _new_service(task_file).list_tasks()
    assert len(stored) == 1
    assert stored[0].title == "Buy oat milk"
    assert stored[0].done is True
    assert stored[0].created == original.created


def test_edit_title_rejects_empty_title(service):
    """REQ-007 / REQ-011: editing to an empty title is rejected and unchanged."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        service.edit_title(1, "")

    assert "Title is required" in str(exc.value)
    assert service.list_tasks()[0].title == "Buy milk"


def test_edit_title_rejects_whitespace_only_title(service):
    """REQ-011: editing to a whitespace-only title is rejected."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        service.edit_title(1, "   ")

    assert "Title is required" in str(exc.value)
    assert service.list_tasks()[0].title == "Buy milk"


def test_edit_title_rejects_title_longer_than_200_characters(service, long_title):
    """REQ-011: editing to a 201-character title is rejected."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        service.edit_title(1, long_title(201))

    assert "200" in str(exc.value)
    assert service.list_tasks()[0].title == "Buy milk"


# --------------------------------------------------------------------------- #
# REQ-008 / REQ-009 -- delete_task
# --------------------------------------------------------------------------- #
def test_delete_task_requires_confirmation_flag(service, task_file):
    """REQ-009: delete without confirmed=True is refused and changes nothing."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        service.delete_task(1, confirmed=False)

    assert "--yes" in str(exc.value)
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].id == 1
    assert tasks[0].title == "Buy milk"
    assert _ids(_new_service(task_file).list_tasks()) == [1]


def test_delete_task_removes_only_the_addressed_task(service, task_file):
    """REQ-008: confirmed deletion removes task 1 and keeps task 2."""
    service.create_task("Buy milk")
    service.create_task("Write report")

    service.delete_task(1, confirmed=True)

    remaining = service.list_tasks()
    assert _ids(remaining) == [2]
    assert remaining[0].title == "Write report"

    persisted = _new_service(task_file).list_tasks()
    assert _ids(persisted) == [2]
    assert persisted[0].title == "Write report"


# --------------------------------------------------------------------------- #
# REQ-010 -- unknown ids
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "operation",
    ["mark_done", "mark_open", "edit_title", "delete_task"],
)
def test_unknown_id_raises_task_not_found_naming_id(service, operation):
    """REQ-010: every id-addressed command rejects an unknown id and names it."""
    service.create_task("Buy milk")

    with pytest.raises(TaskNotFoundError) as exc:
        _invoke_with_id(service, operation, 99)

    assert "99" in str(exc.value)
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].id == 1
    assert tasks[0].done is False


# --------------------------------------------------------------------------- #
# REQ-012 -- missing or non-numeric ids at service level
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "operation",
    ["mark_done", "mark_open", "edit_title", "delete_task"],
)
def test_non_integer_id_raises_validation_error(service, operation):
    """REQ-012: a non-integer id raises ValidationError requiring an integer."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        _invoke_with_id(service, operation, "abc")

    message = str(exc.value).lower()
    assert "integer" in message
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].id == 1
    assert tasks[0].title == "Buy milk"


@pytest.mark.parametrize(
    "operation",
    ["mark_done", "mark_open", "edit_title", "delete_task"],
)
def test_missing_id_raises_validation_error(service, operation):
    """REQ-012: an absent id raises ValidationError stating an id is required."""
    service.create_task("Buy milk")

    with pytest.raises(ValidationError) as exc:
        _invoke_with_id(service, operation, None)

    message = str(exc.value).lower()
    assert "required" in message
    assert "id" in message
    tasks = service.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].id == 1


# --------------------------------------------------------------------------- #
# REQ-014 -- persistence across service instances
# --------------------------------------------------------------------------- #
def test_successful_mutations_are_visible_to_a_second_service(service, task_file):
    """REQ-014: create, done and edit are written before returning to the caller."""
    service.create_task("Buy milk")
    service.create_task("Write report")
    service.mark_done(1)
    service.edit_title(2, "Write final report")

    fresh = _new_service(task_file)
    tasks = fresh.list_tasks()

    assert _ids(tasks) == [1, 2]
    assert tasks[0].title == "Buy milk"
    assert tasks[0].done is True
    assert tasks[1].title == "Write final report"
    assert tasks[1].done is False
