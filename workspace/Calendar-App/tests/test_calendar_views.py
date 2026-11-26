from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

import calendar_app
from calendar_app.app import create_app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_event(client, payload):
    response = client.post("/api/events", json=payload)
    assert response.status_code == 201, response.get_data(as_text=True)
    body = response.get_json()
    assert isinstance(body, dict), body
    if isinstance(body.get("event"), dict):
        body = body["event"]
    event_id = body.get("id", body.get("event_id"))
    assert event_id is not None, body
    return event_id


def _get_events(client, start: date, end: date):
    """Fetch occurrences for an inclusive date range from the API.

    The exact query parameter names are not part of the public interface, so try
    the conventional names until the API accepts the range.
    """
    aliases = (
        ("start", "end"),
        ("range_start", "range_end"),
        ("start_date", "end_date"),
        ("from", "to"),
    )
    last_response = None
    for start_key, end_key in aliases:
        params = {start_key: start.isoformat(), end_key: end.isoformat()}
        response = client.get("/api/events", query_string=params)
        last_response = response
        if response.status_code == 200:
            payload = response.get_json()
            if isinstance(payload, dict):
                for key in ("occurrences", "events", "items", "data"):
                    if isinstance(payload.get(key), list):
                        return payload[key]
                raise AssertionError(
                    f"GET /api/events returned an unexpected body: {payload!r}"
                )
            assert isinstance(payload, list), payload
            return payload

    assert last_response is not None
    raise AssertionError(
        "GET /api/events rejected every known range parameter alias: "
        f"{last_response.status_code} {last_response.get_data(as_text=True)}"
    )


def _as_date(value) -> date:
    if isinstance(value, date):
        return value
    assert isinstance(value, str), value
    return date.fromisoformat(value[:10])


def _as_datetime(value) -> datetime:
    assert isinstance(value, str), value
    return datetime.fromisoformat(value)


def _titles(events) -> set[str]:
    return {event["title"] for event in events}


def _dates_for_title(events, title: str) -> set[date]:
    return {
        _as_date(event["occurrence_date"])
        for event in events
        if event.get("title") == title
    }


def _static_dir() -> Path:
    """Directory holding the served static frontend assets."""
    return Path(calendar_app.__file__).resolve().parent / "static"


def _read_static_script(name: str) -> str:
    """Return the source of a static JavaScript file shipped with the app."""
    path = _static_dir() / "js" / name
    assert path.is_file(), f"missing static script: {path}"
    return path.read_text(encoding="utf-8")


def _read_static_stylesheet() -> str:
    """Return the source of the static stylesheet shipped with the app."""
    path = _static_dir() / "styles.css"
    assert path.is_file(), f"missing static stylesheet: {path}"
    return path.read_text(encoding="utf-8")


def _css_rule_bodies(source: str, selector: str) -> list[str]:
    """Return the declaration blocks of every *selector* rule in *source*.

    The selector must start a rule (it is not allowed to be part of a compound
    selector such as ``.wrapper.week-body``), so unrelated rules elsewhere in the
    stylesheet cannot influence the result.
    """
    pattern = re.compile(rf"(?:^|[\s{{}},;]){re.escape(selector)}\s*\{{")
    bodies: list[str] = []
    for match in pattern.finditer(source):
        body_start = match.end()
        depth = 0
        for index in range(match.end() - 1, len(source)):
            character = source[index]
            if character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(source[body_start:index])
                    break
        else:  # pragma: no cover - malformed stylesheet
            raise AssertionError(f"unbalanced braces for the {selector} rule")
    return bodies


def _extract_method_body(source: str, name: str) -> str:
    """Return the source of the JavaScript method *name* by matching its braces."""
    match = re.search(rf"{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
    assert match is not None, f"{name}() definition not found in calendar_page.js"
    start = match.start()
    depth = 0
    for index in range(match.end() - 1, len(source)):
        character = source[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unbalanced braces in {name}()")


def _hidden_assignments(normalised_source: str) -> list[tuple[str, str]]:
    """Return ``(target, expression)`` for every ``<target>.hidden = ...`` statement."""
    pattern = re.compile(r"([^;{}]*?)\.hidden\s*=\s*([^;{}]+?)\s*(?=;|}|$)")
    return [
        (
            re.sub(r"\s+", " ", target).strip(),
            re.sub(r"\s+", "", expression),
        )
        for target, expression in pattern.findall(normalised_source)
    ]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_month_range_shows_every_covered_day_of_a_multiday_event(
    client, event_payload, month_range
):
    """REQ-006: a month range returns each day covered by a multi-day event."""
    _create_event(
        client,
        event_payload(
            "Month Start",
            start="2025-03-01T09:00:00",
            end="2025-03-01T10:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "Conference",
            start="2025-03-10T09:00:00",
            end="2025-03-12T17:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "Month End",
            start="2025-03-31T09:00:00",
            end="2025-03-31T10:00:00",
        ),
    )

    start, end = month_range(2025, 3)
    events = _get_events(client, start, end)

    assert _titles(events) == {"Month Start", "Conference", "Month End"}
    assert _dates_for_title(events, "Conference") == {
        date(2025, 3, 10),
        date(2025, 3, 11),
        date(2025, 3, 12),
    }
    assert all(
        date(2025, 3, 1) <= _as_date(event["occurrence_date"]) <= date(2025, 3, 31)
        for event in events
    )


def test_empty_month_returns_empty_list_without_error(client, event_payload, month_range):
    """REQ-006: a month with no events returns an empty list and no error."""
    _create_event(
        client,
        event_payload(
            "March Event",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )

    start, end = month_range(2025, 2)
    events = _get_events(client, start, end)

    assert events == []


def test_month_range_excludes_events_outside_the_requested_month(
    client, event_payload, month_range
):
    """REQ-006: the month window only contains days of the selected month."""
    _create_event(
        client,
        event_payload(
            "February Event",
            start="2025-02-28T10:00:00",
            end="2025-02-28T11:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "March Event",
            start="2025-03-15T10:00:00",
            end="2025-03-15T11:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "April Event",
            start="2025-04-01T10:00:00",
            end="2025-04-01T11:00:00",
        ),
    )

    start, end = month_range(2025, 3)
    events = _get_events(client, start, end)

    assert _titles(events) == {"March Event"}
    assert _dates_for_title(events, "March Event") == {date(2025, 3, 15)}


def test_week_range_returns_timed_event_with_start_end_and_day(
    client, event_payload, week_range
):
    """REQ-007: a week range returns the timed event block's day, start and end."""
    _create_event(
        client,
        event_payload(
            "Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:30:00",
        ),
    )

    start, end = week_range(date(2025, 3, 10))
    assert start == date(2025, 3, 10)
    assert end == date(2025, 3, 16)

    events = _get_events(client, start, end)
    assert len(events) == 1

    occurrence = events[0]
    assert occurrence["title"] == "Team Sync"
    assert _as_date(occurrence["occurrence_date"]) == date(2025, 3, 10)
    assert _as_datetime(occurrence["start"]) == datetime(2025, 3, 10, 10, 0)
    assert _as_datetime(occurrence["end"]) == datetime(2025, 3, 10, 11, 30)


def test_week_view_is_not_hidden_after_sync_view():
    """REQ-007 (CR-002): _sync_view() toggles the HTML hidden attribute of both views."""
    source = _read_static_script("calendar_page.js")
    body = _extract_method_body(source, "_sync_view")
    normalised = re.sub(r"\s+", " ", body)

    assert "style.display" in normalised, (
        "CR-002: the existing style.display handling in _sync_view() must be kept; "
        f"got: {normalised}"
    )

    assignments = _hidden_assignments(normalised)
    assert assignments, (
        "CR-002: _sync_view() never assigns the HTML hidden attribute, so the week "
        "view section stays hidden after switching to week mode; "
        f"got: {normalised}"
    )

    month_targets = [target for target, expression in assignments if expression == "!isMonth"]
    week_targets = [target for target, expression in assignments if expression == "isMonth"]

    assert month_targets, (
        "CR-002: _sync_view() must set the month view section's hidden attribute to "
        f"the inverse of the month flag; got: {normalised}"
    )
    assert week_targets, (
        "CR-002: _sync_view() must set the week view section's hidden attribute from "
        f"the month flag; got: {normalised}"
    )
    assert any("month" in target.lower() for target in month_targets), (
        f"CR-002: the hidden attribute is not toggled on the month view section: {assignments}"
    )
    assert any("week" in target.lower() for target in week_targets), (
        f"CR-002: the hidden attribute is not toggled on the week view section: {assignments}"
    )
    assert not set(month_targets) & set(week_targets), (
        "CR-002: the month and week sections must be toggled in opposite directions: "
        f"{assignments}"
    )


def test_week_body_is_not_a_grid_container():
    """REQ-007 (CR-003): .week-body is a plain block so the inline .week-grid lays out the week."""
    stylesheet = _read_static_stylesheet()
    bodies = _css_rule_bodies(stylesheet, ".week-body")
    assert bodies, "styles.css must define a .week-body rule"

    normalised = re.sub(r"\s+", " ", " ".join(bodies)).lower()

    assert re.search(r"display\s*:\s*block", normalised), (
        "CR-003: .week-body must be a normal block container so that the .week-grid "
        "rendered by calendar_page.js controls the week layout; "
        f"got: {normalised}"
    )
    assert not re.search(r"display\s*:\s*grid", normalised), (
        "CR-003: .week-body must not be a grid container, otherwise the whole "
        "8-column .week-grid is squeezed into its first cell; "
        f"got: {normalised}"
    )
    assert "grid-template-columns" not in normalised, (
        "CR-003: .week-body must not declare grid-template-columns, the week grid is "
        f"laid out by the inline style of .week-grid; got: {normalised}"
    )
    assert re.search(r"overflow-y\s*:\s*auto", normalised), (
        "CR-003: the week body must keep scrolling for the hour rows; "
        f"got: {normalised}"
    )
    assert re.search(r"max-height\s*:\s*[^;\s]", normalised), (
        "CR-003: the week body must keep its bounded height; "
        f"got: {normalised}"
    )


def test_changing_month_range_navigates_to_previous_and_next_month(
    client, event_payload, month_range
):
    """REQ-008: changing the month range selects the previous or next month."""
    _create_event(
        client,
        event_payload(
            "March Event",
            start="2025-03-15T10:00:00",
            end="2025-03-15T11:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "April Event",
            start="2025-04-15T10:00:00",
            end="2025-04-15T11:00:00",
        ),
    )

    march_start, march_end = month_range(2025, 3)
    april_start, april_end = month_range(2025, 4)

    march_events = _get_events(client, march_start, march_end)
    april_events = _get_events(client, april_start, april_end)

    assert _titles(march_events) == {"March Event"}
    assert _titles(april_events) == {"April Event"}

    previous_events = _get_events(client, march_start, march_end)
    next_events = _get_events(client, april_start, april_end)
    assert _titles(previous_events) == {"March Event"}
    assert _titles(next_events) == {"April Event"}


def test_changing_week_range_navigates_to_previous_and_next_week(
    client, event_payload, week_range
):
    """REQ-008: changing the week range selects the previous or next week."""
    _create_event(
        client,
        event_payload(
            "Week One",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        ),
    )
    _create_event(
        client,
        event_payload(
            "Week Two",
            start="2025-03-17T10:00:00",
            end="2025-03-17T11:00:00",
        ),
    )

    first_start, first_end = week_range(date(2025, 3, 10))
    second_start, second_end = week_range(date(2025, 3, 17))

    first_week = _get_events(client, first_start, first_end)
    second_week = _get_events(client, second_start, second_end)

    assert _titles(first_week) == {"Week One"}
    assert _titles(second_week) == {"Week Two"}


def test_current_month_and_week_ranges_are_queryable(
    client, month_range, week_range
):
    """REQ-008: the today control's current month/week ranges are served without error."""
    today = date.today()

    month_start, month_end = month_range(today.year, today.month)
    week_start, week_end = week_range(today)

    assert _get_events(client, month_start, month_end) == []
    assert _get_events(client, week_start, week_end) == []


def test_month_range_shows_each_weekly_occurrence_only_on_its_date(
    client, weekly_count_payload, month_range
):
    """REQ-011: every occurrence of a weekly series appears on its own date."""
    _create_event(
        client,
        weekly_count_payload(
            title="Team Sync",
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            count=3,
        ),
    )

    start, end = month_range(2025, 3)
    events = _get_events(client, start, end)

    assert _dates_for_title(events, "Team Sync") == {
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    }


def test_week_range_shows_weekly_occurrence_in_each_week(
    client, weekly_count_payload, week_range
):
    """REQ-011: weekly occurrences appear in the week view on their dates."""
    _create_event(
        client,
        weekly_count_payload(
            title="Team Sync",
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            count=2,
        ),
    )

    first_start, first_end = week_range(date(2025, 3, 10))
    second_start, second_end = week_range(date(2025, 3, 17))

    first_week = _get_events(client, first_start, first_end)
    second_week = _get_events(client, second_start, second_end)

    assert _dates_for_title(first_week, "Team Sync") == {date(2025, 3, 10)}
    assert _dates_for_title(second_week, "Team Sync") == {date(2025, 3, 17)}


def test_day_range_returns_title_and_start_for_reminder_polling(
    client, event_payload
):
    """REQ-016: the due occurrence title and start are available for the reminder."""
    _create_event(
        client,
        event_payload(
            "Team Sync",
            start="2030-01-07T10:00:00",
            end="2030-01-07T10:30:00",
        ),
    )

    events = _get_events(client, date(2030, 1, 7), date(2030, 1, 7))

    assert len(events) == 1
    occurrence = events[0]
    assert occurrence["title"] == "Team Sync"
    assert _as_datetime(occurrence["start"]) == datetime(2030, 1, 7, 10, 0)
