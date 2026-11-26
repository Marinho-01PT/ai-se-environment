"""Unit tests for the ``Task`` entity (REQ-003, REQ-004, REQ-011, REQ-017)."""

from __future__ import annotations

import re

import pytest

from todo.domain.errors import ValidationError
from todo.domain.task import (
    FILTER_DONE,
    FILTER_OPEN,
    MAX_TITLE_LENGTH,
    Task,
)

UTC_ISO_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|\+00:00)$"
)


# --------------------------------------------------------------------------- #
# validate_title / REQ-011
# --------------------------------------------------------------------------- #
def test_max_title_length_constant_is_200():
    """REQ-011: the title limit advertised by the domain is 200 characters."""
    assert MAX_TITLE_LENGTH == 200
    assert Task.MAX_TITLE_LENGTH == 200


def test_validate_title_accepts_single_character():
    """REQ-011: a one character title is valid."""
    Task.validate_title("a")


def test_validate_title_accepts_exactly_200_characters(long_title):
    """REQ-011: a title of exactly 200 characters is valid."""
    title = long_title(200)
    assert len(title) == 200
    Task.validate_title(title)


def test_validate_title_rejects_empty_title():
    """REQ-011: an empty title is rejected with 'Title is required'."""
    with pytest.raises(ValidationError) as excinfo:
        Task.validate_title("")
    assert "Title is required" in str(excinfo.value)


def test_validate_title_rejects_whitespace_only_title():
    """REQ-011: a whitespace only title is rejected with 'Title is required'."""
    with pytest.raises(ValidationError) as excinfo:
        Task.validate_title("   ")
    assert "Title is required" in str(excinfo.value)


def test_validate_title_rejects_201_characters(long_title):
    """REQ-011: a 201 character title is rejected mentioning the 200 limit."""
    title = long_title(201)
    assert len(title) == 201
    with pytest.raises(ValidationError) as excinfo:
        Task.validate_title(title)
    message = str(excinfo.value)
    assert "200" in message
    assert "Title is required" not in message


def test_validate_title_rejects_tabs_and_newlines_only():
    """REQ-011: any whitespace only title (tabs/newlines) counts as empty."""
    with pytest.raises(ValidationError) as excinfo:
        Task.validate_title("\t\n ")
    assert "Title is required" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# verbatim storage of titles (assumption)
# --------------------------------------------------------------------------- #
def test_title_is_stored_verbatim_without_trimming():
    """REQ-011: titles are stored verbatim, surrounding spaces are kept."""
    task = Task(id=1, title="  Buy milk  ")
    assert task.title == "  Buy milk  "


def test_title_internal_whitespace_is_preserved():
    """REQ-011: internal spacing of a stored title is not normalised."""
    task = Task(id=1, title="Buy   two   milks")
    assert task.title == "Buy   two   milks"


# --------------------------------------------------------------------------- #
# created timestamp / REQ-017
# --------------------------------------------------------------------------- #
def test_new_task_created_defaults_to_utc_iso_timestamp():
    """REQ-017: a new task records an ISO 8601 UTC creation timestamp."""
    task = Task(id=1, title="Buy milk")
    assert isinstance(task.created, str)
    assert UTC_ISO_PATTERN.match(task.created), task.created


def test_explicit_created_value_is_kept_as_given():
    """REQ-017: an explicitly supplied created value is not re-stamped."""
    stamp = "2030-01-07T12:00:00Z"
    task = Task(id=1, title="Buy milk", created=stamp)
    assert task.created == stamp


# --------------------------------------------------------------------------- #
# serialisation round-trip
# --------------------------------------------------------------------------- #
def test_to_dict_contains_all_task_fields():
    """REQ-017: to_dict exposes id, title, done and created."""
    stamp = "2030-01-07T12:00:00+00:00"
    task = Task(id=7, title="Write report", created=stamp)
    task.set_done(True)

    data = task.to_dict()

    assert data["id"] == 7
    assert data["title"] == "Write report"
    assert data["done"] is True
    assert data["created"] == stamp


def test_from_dict_restores_all_task_fields():
    """REQ-017: from_dict rebuilds a task with the stored timestamp unchanged."""
    stamp = "2030-01-07T12:00:00Z"
    restored = Task.from_dict(
        {"id": 3, "title": "Buy milk", "done": True, "created": stamp}
    )

    assert restored.id == 3
    assert restored.title == "Buy milk"
    assert restored.done is True
    assert restored.created == stamp


def test_round_trip_preserves_task_without_restamping_created():
    """REQ-017: to_dict/from_dict round-trip keeps id, title, done and created."""
    stamp = "2030-01-07T12:00:00Z"
    original = Task(id=5, title="Buy milk", created=stamp)
    original.set_done(True)

    restored = Task.from_dict(original.to_dict())

    assert restored.id == original.id
    assert restored.title == original.title
    assert restored.done == original.done
    assert restored.created == stamp
    assert restored == original


def test_round_trip_of_open_task_keeps_done_false():
    """REQ-017: an open task survives serialisation with done == False."""
    stamp = "2030-01-07T12:00:00Z"
    original = Task(id=1, title="Buy milk", created=stamp)

    restored = Task.from_dict(original.to_dict())

    assert restored.done is False
    assert restored.created == stamp


# --------------------------------------------------------------------------- #
# mutation helpers
# --------------------------------------------------------------------------- #
def test_set_done_changes_only_the_done_flag():
    """REQ-003/REQ-004: set_done toggles the flag and leaves other fields alone."""
    stamp = "2030-01-07T12:00:00Z"
    task = Task(id=2, title="Buy milk", created=stamp)

    task.set_done(True)

    assert task.done is True
    assert task.id == 2
    assert task.title == "Buy milk"
    assert task.created == stamp

    task.set_done(False)

    assert task.done is False
    assert task.title == "Buy milk"
    assert task.created == stamp


def test_set_title_changes_only_the_title():
    """REQ-007: set_title replaces the title and leaves the other fields alone."""
    stamp = "2030-01-07T12:00:00Z"
    task = Task(id=3, title="Buy milk", created=stamp)
    task.set_done(True)

    task.set_title("Buy oat milk")

    assert task.title == "Buy oat milk"
    assert task.id == 3
    assert task.done is True
    assert task.created == stamp


# --------------------------------------------------------------------------- #
# matches() used by the list filters / REQ-003, REQ-004
# --------------------------------------------------------------------------- #
def test_matches_open_filter_for_open_task():
    """REQ-003: an open task matches the --open filter."""
    task = Task(id=1, title="Buy milk")
    assert task.matches(FILTER_OPEN) is True
    assert task.matches(FILTER_DONE) is False


def test_matches_done_filter_for_done_task():
    """REQ-004: a done task matches the --done filter."""
    task = Task(id=2, title="Write report")
    task.set_done(True)
    assert task.matches(FILTER_DONE) is True
    assert task.matches(FILTER_OPEN) is False


def test_matches_follows_the_done_flag_after_a_change():
    """REQ-003/REQ-004: filter membership follows the current done flag."""
    task = Task(id=1, title="Buy milk")
    assert task.matches(FILTER_OPEN) is True

    task.set_done(True)
    assert task.matches(FILTER_DONE) is True
    assert task.matches(FILTER_OPEN) is False

    task.set_done(False)
    assert task.matches(FILTER_OPEN) is True
    assert task.matches(FILTER_DONE) is False
