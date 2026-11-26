"""Acceptance tests for the calendar views (REQ-006, REQ-007, REQ-008, REQ-011, REQ-016).

The tests exercise the JSON API that feeds the month view, the week view and the
in-app reminder polling, plus the small number of static-asset regression checks
that guard the client-side rendering defects (CR-002, CR-003, CR-005, CR-006).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

import calendar_app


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


def _project_root() -> Path:
    """The repository root, i.e. the parent directory of ``tests/``."""
    return Path(__file__).resolve().parents[1]


def _find_static_file(name: str) -> Path:
    """Locate a static frontend asset by name, wherever the package lives."""
    root = _project_root()
    package_dir = Path(calendar_app.__file__).resolve().parent

    candidates = [
        root / "calendar_app" / "static" / "js" / name,
        root / "calendar_app" / "static" / name,
        root / "src" / "calendar_app" / "static" / "js" / name,
        root / "src" / "calendar_app" / "static" / name,
        package_dir / "static" / "js" / name,
        package_dir / "static" / name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    matches = sorted(root.rglob(name))
    if matches:
        return matches[0]

    raise AssertionError(f"unable to locate the static asset {name!r} under {root}")


def _read_static_script(name: str) -> str:
    """Return the source of a static JavaScript file shipped with the app."""
    path = _find_static_file(name)
    source = path.read_text(encoding="utf-8")
    assert source.strip(), f"empty static script: {path}"
    return source


def _read_static_stylesheet() -> str:
    """Return the source of the static stylesheet shipped with the app."""
    path = _find_static_file("styles.css")
    source = path.read_text(encoding="utf-8")
    assert source.strip(), f"empty static stylesheet: {path}"
    return source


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
    depth = 0
    for index in range(match.end() - 1, len(source)):
        character = source[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : index + 1]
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
# Month view (REQ-006)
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


# ---------------------------------------------------------------------------
# Week view (REQ-007)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Navigation between periods (REQ-008)
# ---------------------------------------------------------------------------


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


def test_current_month_and_week_ranges_are_queryable(client, month_range, week_range):
    """REQ-008: the today control's current month/week ranges are served without error.

    The database is empty for this test, so the result does not depend on which
    month or week the current date falls into.
    """
    today = date.today()

    month_start, month_end = month_range(today.year, today.month)
    week_start, week_end = week_range(today)

    assert _get_events(client, month_start, month_end) == []
    assert _get_events(client, week_start, week_end) == []


# ---------------------------------------------------------------------------
# Recurring occurrences in the views (REQ-011)
# ---------------------------------------------------------------------------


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


def test_december_month_range_shows_each_occurrence_of_a_sunday_series_once(
    client, weekly_count_payload, month_range
):
    """REQ-006, REQ-011: a December window holds the 07 and 14 December occurrences once each."""
    _create_event(
        client,
        weekly_count_payload(
            title="Sunday Series",
            start="2025-11-30T09:00:00",
            end="2025-11-30T10:00:00",
            count=3,
        ),
    )

    start, end = month_range(2025, 12)
    events = _get_events(client, start, end)

    series = [event for event in events if event.get("title") == "Sunday Series"]
    dates = [_as_date(event["occurrence_date"]) for event in series]

    assert sorted(dates) == [date(2025, 12, 7), date(2025, 12, 14)]
    assert dates.count(date(2025, 12, 7)) == 1
    assert dates.count(date(2025, 12, 14)) == 1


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


# ---------------------------------------------------------------------------
# Reminder data (REQ-016)
# ---------------------------------------------------------------------------


def test_day_range_returns_title_and_start_for_reminder_polling(client, event_payload):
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


# ---------------------------------------------------------------------------
# Month cell rendering regression (CR-005, CR-006)
# ---------------------------------------------------------------------------


def test_month_view_places_each_occurrence_chip_in_its_own_day_cell():
    """REQ-006, REQ-011 (CR-005, CR-006): a month chip is rendered into the cell of its own day.

    Per CR-006 the per-chip identity (``chip.dataset.eventId``,
    ``chip.dataset.date``) and the click binding calling ``select_event`` with the
    chip's own date key live in the helper ``_create_month_event()``.  The test
    therefore inspects that helper for the per-chip wiring and only checks that
    ``_render_month_events()`` delegates per day bucket, passing the bucket's own
    key, and appends the produced chip into that bucket's own day cell.
    """
    source = _read_static_script("calendar_page.js")

    # ------------------------------------------------------------------
    # (a) The helper _create_month_event() wires each chip's identity and
    #     click handling with its own event id and its own day key.
    # ------------------------------------------------------------------
    helper_body = _extract_method_body(source, "_create_month_event")
    assert helper_body.strip(), "_create_month_event() body is empty"

    event_id_assign = re.search(
        r"chip\.dataset\.eventId\s*=\s*([^;]+)", helper_body
    )
    assert event_id_assign is not None, (
        "CR-006: _create_month_event() must set chip.dataset.eventId so each chip "
        "knows which event it represents; "
        f"got: {helper_body}"
    )
    assert re.search(
        r"event_?id|\.id\b|occurrence", event_id_assign.group(1), re.IGNORECASE
    ), (
        "CR-006: chip.dataset.eventId must be assigned from the occurrence's own "
        f"event id; got: {event_id_assign.group(1)!r}"
    )

    date_assign = re.search(r"chip\.dataset\.date\s*=\s*([^;]+)", helper_body)
    assert date_assign is not None, (
        "CR-006: _create_month_event() must set chip.dataset.date to the chip's own "
        "day key; "
        f"got: {helper_body}"
    )
    assert re.search(r"date|key", date_assign.group(1), re.IGNORECASE), (
        "CR-006: chip.dataset.date must be assigned from the occurrence's own day "
        f"key; got: {date_assign.group(1)!r}"
    )

    assert re.search(
        r"addEventListener\s*\(\s*['\"]click['\"]", helper_body
    ), (
        "CR-006: _create_month_event() must bind a click listener on each chip; "
        f"got: {helper_body}"
    )

    # The click handler must call select_event with the chip's own date key.  The
    # call may contain nested parentheses, e.g.
    # ``this.select_event(Number(occurrence.event_id), dateKey)``, so the pattern
    # must not stop at the first ``)``; it only has to stay inside the statement.
    click_call = re.search(
        r"select_event\s*\([^;]*?\bdateKey\b", helper_body, re.IGNORECASE
    )
    assert click_call is not None, (
        "CR-006: the chip's click handler must call select_event with the chip's own "
        f"date key; got: {helper_body}"
    )
    matched_call = click_call.group(0)
    assert re.search(r"event_?id|occurrence|\.id\b", matched_call, re.IGNORECASE), (
        "CR-006: the chip's click handler must pass the chip's own event id and its "
        f"own date key to select_event; got: {matched_call!r}"
    )

    # ------------------------------------------------------------------
    # (b) _render_month_events() keeps the per-day buckets and delegates the
    #     chip creation to the helper with each bucket's own key.
    # ------------------------------------------------------------------
    render_body = _extract_method_body(source, "_render_month_events")
    assert render_body.strip(), "_render_month_events() body is empty"

    # No DocumentFragment shared across day buckets: a fragment created once for
    # several buckets is appended to the first matching cell only and then re-used,
    # which renders occurrences in the wrong day cells.
    assert not re.search(
        r"createDocumentFragment|new\s+DocumentFragment", render_body
    ), (
        "CR-005: _render_month_events() must not collect the chips of several day "
        "buckets in one DocumentFragment; each bucket's chips have to be created and "
        "appended to that bucket's own day cell."
    )

    # The per-day bucket structure is still present and walked.
    bucket_loop = re.search(
        r"Object\.entries\s*\(\s*buckets\s*\)"
        r"|for\s*\([^)]*\bof\s+buckets(?:\s*\.\s*(?:entries|keys)\s*\(\s*\))?\s*\)"
        r"|buckets\s*\.\s*forEach\s*\(",
        render_body,
    )
    assert bucket_loop is not None, (
        "CR-005: _render_month_events() must keep its per-day buckets and walk them, "
        "one bucket per covered day key."
    )
    assert re.search(
        r"buckets\s*\[\s*[A-Za-z_$][\w$]*\s*\]|buckets\s*\.\s*get\s*\(\s*[A-Za-z_$][\w$]*\s*\)",
        render_body,
        re.IGNORECASE,
    ), (
        "CR-005: every covered day key must be looked up in the buckets mapping so a "
        "multi-day event is listed in each covered day cell."
    )
    assert re.search(r"\.(?:push|set)\s*\(", render_body), (
        "CR-005: every covered day key must still receive its own bucket entry for a "
        "multi-day event (the occurrence is added to each covered day key)."
    )

    # The helper is called with the occurrence and the bucket's own key, inside the
    # loop that walks the day buckets.
    helper_call = re.search(r"_create_month_event\s*\(", render_body)
    assert helper_call is not None, (
        "CR-006: _render_month_events() must call _create_month_event() for each "
        "occurrence so the chips are created per day bucket."
    )
    call_snippet = render_body[helper_call.start() : helper_call.start() + 200]
    assert re.search(r"occurrence", call_snippet, re.IGNORECASE), (
        "CR-006: _render_month_events() must pass the occurrence to "
        f"_create_month_event(); got: {call_snippet!r}"
    )
    assert re.search(r"key", call_snippet, re.IGNORECASE), (
        "CR-006: _render_month_events() must pass the bucket's own day key to "
        f"_create_month_event(); got: {call_snippet!r}"
    )
    assert helper_call.start() > bucket_loop.start(), (
        "CR-006: _create_month_event() must be called inside the loop that walks the "
        "day buckets, with the bucket's own key; "
        f"bucket loop at {bucket_loop.start()}, helper call at {helper_call.start()}"
    )

    # The produced chip is appended into the bucket's own day cell (either by the
    # helper itself or by _render_month_events()), never to a single shared fragment.
    append_in_render = re.search(r"\.\s*appendChild\s*\(", render_body)
    append_in_helper = re.search(r"\.\s*appendChild\s*\(", helper_body)
    assert append_in_render is not None or append_in_helper is not None, (
        "CR-005: each chip must be appended to the day cell of its own bucket "
        "(cell.appendChild(chip))."
    )
    if append_in_render is not None:
        assert append_in_render.start() > bucket_loop.start(), (
            "CR-005: the chip must be appended inside the loop that walks the day "
            "buckets, so that it lands in the cell of its own day key; "
            f"bucket loop at {bucket_loop.start()}, appendChild at {append_in_render.start()}"
        )
