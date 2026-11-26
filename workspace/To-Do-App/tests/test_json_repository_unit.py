"""Unit tests for ``todo.persistence.json_repository.JsonTaskRepository``.

These tests exercise the repository directly (no CLI, no service layer) so that
storage behaviour — path resolution, missing/corrupt files, the persisted next
id and atomic writes — is pinned down independently of the commands.
"""

from __future__ import annotations

import json
import os

import pytest

from todo.domain.errors import StorageError
from todo.domain.task import Task
from todo.persistence.json_repository import JsonTaskRepository

CREATED = "2030-01-07T12:00:00Z"
_TASK_LIST_KEYS = ("tasks", "items", "records")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def make_task(task_id: int, title: str = "Buy milk", done: bool = False) -> Task:
    """Build a task with a fixed creation timestamp so tests stay deterministic."""
    task = Task(task_id, title, created=CREATED)
    task.set_done(done)
    return task


def record(task: Task) -> dict:
    """The on-disk shape of ``task``."""
    return task.to_dict()


def task_ids(tasks) -> list:
    """Just the ids of ``tasks``, in order."""
    return [task.id for task in tasks]


def task_records(document):
    """The list of task records inside a stored document, whatever its layout."""
    if isinstance(document, list):
        return document
    if isinstance(document, dict):
        for key in _TASK_LIST_KEYS:
            value = document.get(key)
            if isinstance(value, list):
                return value
    raise AssertionError(f"unexpected task document layout: {document!r}")


def error_text(exc: StorageError) -> str:
    """The user-facing message of ``exc``."""
    to_message = getattr(exc, "to_message", None)
    if callable(to_message):
        return to_message()
    return str(exc)


def names_path(text: str, path) -> bool:
    """Tell whether ``text`` names the file ``path`` (in any common spelling)."""
    candidates = {
        str(path),
        os.path.abspath(str(path)),
        os.path.realpath(str(path)),
    }
    return any(candidate in text for candidate in candidates)


# --------------------------------------------------------------------------- #
# REQ-013 — configurable storage location
# --------------------------------------------------------------------------- #
def test_resolve_path_defaults_to_home_todo_json(env):
    """REQ-013: with TODO_FILE unset the store lives at ~/.todo.json."""
    assert JsonTaskRepository().resolve_path() == str(env.default_task_file)


def test_resolve_path_prefers_todo_file_environment_variable(env, monkeypatch, tmp_path):
    """REQ-013: TODO_FILE overrides the default ~/.todo.json location."""
    custom = tmp_path / "custom-tasks.json"
    monkeypatch.setenv("TODO_FILE", str(custom))

    assert JsonTaskRepository().resolve_path() == str(custom)


def test_save_writes_to_todo_file_and_not_to_the_home_default(env, monkeypatch, tmp_path):
    """REQ-013: with TODO_FILE set the task is stored there only."""
    custom = tmp_path / "custom-tasks.json"
    monkeypatch.setenv("TODO_FILE", str(custom))

    JsonTaskRepository().save([make_task(1, "Buy milk")], 2)

    assert custom.exists()
    assert not env.default_task_file.exists()


def test_explicit_path_is_used_as_the_storage_location(store):
    """REQ-013: an explicitly supplied path is the file the repository uses."""
    assert JsonTaskRepository(path=str(store)).resolve_path() == str(store)


# --------------------------------------------------------------------------- #
# REQ-015 — missing file means an empty list, first save creates it
# --------------------------------------------------------------------------- #
def test_load_missing_file_returns_empty_list_without_creating_it(store):
    """REQ-015: a nonexistent task file is an empty list, not an error."""
    repository = JsonTaskRepository(path=str(store))

    assert repository.load() == []
    assert not store.exists()


def test_save_creates_the_task_file_with_the_new_task(store):
    """REQ-015: the first add creates the file holding exactly one task."""
    JsonTaskRepository(path=str(store)).save([make_task(1, "Buy milk")], 2)

    assert store.exists()
    tasks = JsonTaskRepository(path=str(store)).load()
    assert task_ids(tasks) == [1]
    assert record(tasks[0])["title"] == "Buy milk"
    assert record(tasks[0])["done"] is False


# --------------------------------------------------------------------------- #
# REQ-016 — corrupt task file is reported and never rewritten
# --------------------------------------------------------------------------- #
def test_corrupt_json_raises_storage_error_naming_the_path(store, write_raw):
    """REQ-016: unparsable JSON is a StorageError naming the file."""
    write_raw("not json{")
    repository = JsonTaskRepository(path=str(store))

    with pytest.raises(StorageError) as excinfo:
        repository.load()

    assert names_path(error_text(excinfo.value), store)
    assert store.read_text(encoding="utf-8") == "not json{"


def test_corrupt_json_file_is_left_byte_for_byte_unchanged(store, write_raw):
    """REQ-016: a failed read never modifies the corrupt file."""
    write_raw("not json{")
    before = store.read_bytes()

    with pytest.raises(StorageError):
        JsonTaskRepository(path=str(store)).load()

    assert store.read_bytes() == before


def test_record_missing_required_fields_raises_storage_error(store, write_raw):
    """REQ-016: valid JSON that does not match the task format is rejected."""
    JsonTaskRepository(path=str(store)).save([make_task(1, "Buy milk")], 2)

    document = json.loads(store.read_text(encoding="utf-8"))
    broken = task_records(document)[0]
    broken.pop("id", None)
    broken.pop("title", None)
    raw = json.dumps(document)
    write_raw(raw)

    with pytest.raises(StorageError) as excinfo:
        JsonTaskRepository(path=str(store)).load()

    assert names_path(error_text(excinfo.value), store)
    assert store.read_text(encoding="utf-8") == raw


# --------------------------------------------------------------------------- #
# REQ-018 — persisted, strictly increasing, never reused ids
# --------------------------------------------------------------------------- #
def test_saved_next_id_is_persisted_for_later_instances(store):
    """REQ-018: the next id written by save is seen by a later repository."""
    JsonTaskRepository(path=str(store)).save(
        [make_task(1, "Buy milk"), make_task(2, "Write report")], 3
    )

    assert JsonTaskRepository(path=str(store)).get_next_id() == 3


def test_allocate_id_hands_out_strictly_increasing_ids(store):
    """REQ-018: successive allocations are never equal or decreasing."""
    repository = JsonTaskRepository(path=str(store))

    first = repository.allocate_id()
    second = repository.allocate_id()
    third = repository.allocate_id()

    assert first == 1
    assert second == first + 1
    assert third == second + 1


def test_allocate_id_continues_from_the_persisted_next_id(store):
    """REQ-018: allocation resumes from the counter stored in the file."""
    JsonTaskRepository(path=str(store)).save(
        [make_task(1, "Buy milk"), make_task(2, "Write report")], 3
    )

    assert JsonTaskRepository(path=str(store)).allocate_id() == 3


def test_id_of_a_deleted_task_is_never_reused(store):
    """REQ-018: deleting task 2 does not free id 2 for the next task."""
    JsonTaskRepository(path=str(store)).save(
        [make_task(1, "Buy milk"), make_task(2, "Write report")], 3
    )

    # Simulate "delete 2": task 2 disappears but the next id stays at 3.
    deleting = JsonTaskRepository(path=str(store))
    deleting.save([make_task(1, "Buy milk")], deleting.get_next_id())
    assert deleting.get_next_id() == 3

    adding = JsonTaskRepository(path=str(store))
    new_id = adding.allocate_id()
    assert new_id == 3
    adding.save(adding.load() + [make_task(new_id, "New task")], adding.get_next_id())

    final = JsonTaskRepository(path=str(store))
    assert task_ids(final.load()) == [1, 3]
    assert final.get_next_id() == 4


# --------------------------------------------------------------------------- #
# REQ-014 — state survives between repository instances / processes
# --------------------------------------------------------------------------- #
def test_two_instances_on_the_same_path_share_the_saved_state(store):
    """REQ-014: a later repository instance sees what an earlier one saved."""
    JsonTaskRepository(path=str(store)).save([make_task(1, "Buy milk")], 2)

    reader = JsonTaskRepository(path=str(store))
    tasks = reader.load()
    assert task_ids(tasks) == [1]
    assert record(tasks[0])["title"] == "Buy milk"

    reader.save(tasks + [make_task(2, "Write report")], 3)

    assert task_ids(JsonTaskRepository(path=str(store)).load()) == [1, 2]


# --------------------------------------------------------------------------- #
# NFR-003 — atomic writes
# --------------------------------------------------------------------------- #
def test_save_always_leaves_a_complete_valid_json_document(store):
    """NFR-003: after every save the file is complete and parseable JSON."""
    repository = JsonTaskRepository(path=str(store))
    repository.save([make_task(1, "Buy milk")], 2)
    repository.save([make_task(1, "Buy milk"), make_task(2, "Write report")], 3)

    document = json.loads(store.read_text(encoding="utf-8"))
    assert isinstance(document, (list, dict))
    assert len(task_records(document)) == 2
    assert task_ids(JsonTaskRepository(path=str(store)).load()) == [1, 2]


def test_failed_replace_raises_storage_error_and_keeps_the_old_file(store, monkeypatch):
    """NFR-003: a failing temp-file rename is a StorageError, old data intact."""
    repository = JsonTaskRepository(path=str(store))
    repository.save([make_task(1, "Buy milk")], 2)
    before = store.read_bytes()

    def broken_replace(src, dst, *args, **kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(os, "replace", broken_replace)

    with pytest.raises(StorageError):
        repository.save([make_task(1, "Buy milk"), make_task(2, "Write report")], 3)

    assert store.read_bytes() == before
    assert task_ids(JsonTaskRepository(path=str(store)).load()) == [1]
