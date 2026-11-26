# Requirements: Calendar-App

_Revision 7 · updated 2026-11-26T18:20:59+00:00 · source: agent_

<!-- Edit freely, but keep the structure: section headings, '### ID: Title' lines and the '- **Field:** value' lines. To add a requirement use '### NEW: Title'. Every requirement needs at least one 'N. **Given** ... **When** ... **Then** ...' line. -->

## Summary

A single-user calendar web app that runs entirely on the user's local machine: a Python backend exposes a REST API on http://127.0.0.1:8000, stores events in a local SQLite database and serves a simple browser frontend. The app can be started directly with Python or as a Docker container via docker compose. The user can create, edit and delete one-off, all-day and weekly recurring events, browse them in a month view and a week view, open an event's details, and find events by searching their titles. Reminders are shown in-app only; there are no accounts, no external calendar integrations, and no event data leaves the machine.

## Actors

- **Calendar Owner**: The single local user of the app; owns all events, has no account or login, starts the local backend and uses the browser frontend, and has full rights to create, edit and delete every event.

## Functional Requirements

### REQ-001: Create a one-off event

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to create a one-off event with a title (1-120 characters), a start date-time, an end date-time and an optional description (0-1000 characters).
- **Rationale:** Creating events is the core purpose of the calendar.

**Acceptance criteria**

1. **Given** the app is open on the month view for March 2025 **When** the Calendar Owner creates an event titled "Team Sync" from 2025-03-10 10:00 to 2025-03-10 11:00 and saves it **Then** the event "Team Sync" is displayed in the day cell of 2025-03-10 in the month view and as a 10:00-11:00 block in the week view of 2025-03-10
2. **Given** the event creation form is open **When** the Calendar Owner enters a title and times but leaves the description empty and saves **Then** the event is created successfully and its detail view shows an empty description

### REQ-002: Reject invalid event titles

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall reject an event whose title is empty or longer than 120 characters, show the message "Title is required" or "Title must be at most 120 characters", and store no event.
- **Rationale:** A title is the only way to identify an event in the calendar views.

**Acceptance criteria**

1. **Given** the event creation form is open **When** the Calendar Owner submits the form with an empty title **Then** the event is not created and the message "Title is required" is shown
2. **Given** the event creation form is open **When** the Calendar Owner submits a title of 121 characters **Then** the event is not created and the message "Title must be at most 120 characters" is shown

### REQ-003: Reject events with an invalid time range

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall reject an event whose end date-time is not after its start date-time, show the message "End must be after start", and store no event.
- **Rationale:** An inconsistent time range cannot be rendered in the week view.

**Acceptance criteria**

1. **Given** the event creation form is open **When** the Calendar Owner enters start 2025-03-10 11:00 and end 2025-03-10 10:00 and saves **Then** the event is not created and the message "End must be after start" is shown
2. **Given** the event creation form is open **When** the Calendar Owner enters start 2025-03-10 10:00 and end 2025-03-10 10:00 and saves **Then** the event is not created and the message "End must be after start" is shown

### REQ-004: Edit an existing event

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to change the title, start, end, all-day flag, recurrence and description of an existing event and save the changes.
- **Rationale:** Schedules change and events must stay correct without being deleted and recreated.

**Acceptance criteria**

1. **Given** an event titled "Team Sync" exists on 2025-03-10 10:00-11:00 **When** the Calendar Owner opens it, changes the title to "Team Sync v2" and saves **Then** the month view of March 2025 shows "Team Sync v2" on 2025-03-10 and no entry named "Team Sync" remains

### REQ-005: Delete an event after confirmation

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to delete an existing event only after the Owner confirms a confirmation prompt.
- **Rationale:** Deletion is permanent, so an accidental click must not destroy data.

**Acceptance criteria**

1. **Given** an event "Lunch" exists on 2025-03-12 **When** the Calendar Owner chooses delete and confirms the prompt **Then** "Lunch" no longer appears in the month view of March 2025 and is absent after a page reload
2. **Given** an event "Lunch" exists on 2025-03-12 **When** the Calendar Owner chooses delete and cancels the prompt **Then** "Lunch" still appears in the month view of March 2025

### REQ-006: Month view

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall display a month view that shows a 7-column grid of all days of the selected month and shows the title of each event (each occurrence of a recurring series) exactly once in every day cell the event covers, in that cell only.
- **Rationale:** The month view is the primary overview of the calendar.

**Acceptance criteria**

1. **Given** three events exist in March 2025, one of them spanning 2025-03-10 to 2025-03-12 **When** the Calendar Owner opens the month view for March 2025 **Then** the grid shows all 31 days of March 2025 and the spanning event's title appears in the day cells of 10, 11 and 12 March 2025
2. **Given** no events exist in February 2025 **When** the Calendar Owner opens the month view for February 2025 **Then** the grid of February 2025 is shown with no event entries and no error message
3. **Given** a weekly series with occurrences on 2025-11-30, 2025-12-07 and 2025-12-14 exists **When** the Calendar Owner opens the month view for December 2025 **Then** the cell of 2025-12-07 contains exactly one entry of the series, the cell of 2025-12-14 contains exactly one entry of the series, and no entry of the 2025-12-14 occurrence appears in the cell of 2025-12-07
4. **Given** a weekly series with occurrences on 2025-11-30, 2025-12-07 and 2025-12-14 exists and the month view for December 2025 is open **When** the Calendar Owner clicks the single entry in the cell of 2025-12-07 **Then** the detail view shows the occurrence dated 2025-12-07, not the occurrence dated 2025-12-14
5. **Given** the month view rendering code in calendar_page.js with the chip helper _create_month_event() and the per-day bucket renderer _render_month_events() **When** the month view acceptance test test_month_view_places_each_occurrence_chip_in_its_own_day_cell in tests/test_calendar_views.py is executed **Then** the test asserts inside _create_month_event() that each chip sets chip.dataset.eventId, chip.dataset.date and a click listener calling select_event with that chip's own date key, and asserts that _render_month_events() calls _create_month_event(occurrence, ..., key) with the bucket's own day key; the test passes without any change to calendar_page.js

### REQ-007: Week view

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall display a week view with 7 day columns, hour rows from 00:00 to 23:00, and timed events drawn as blocks between their start and end time in the column of the event's day.
- **Rationale:** Fine-grained appointments need a time-based layout that the month view cannot provide.

**Acceptance criteria**

1. **Given** an event exists on 2025-03-10 from 10:00 to 11:30 **When** the Calendar Owner opens the week view for the week of Monday 2025-03-10 to Sunday 2025-03-16 **Then** the event's block is drawn in the column of 2025-03-10, starting at the 10:00 row and ending at the 11:30 row
2. **Given** an event exists on 2025-03-10 from 10:00 to 11:30 and the week view for 2025-03-10 to 2025-03-16 is open **When** the rendered widths of the week grid and of the event block are measured in the browser **Then** the week grid spans at least 90% of the week view container width and the event block is at least 10% of the week grid width and at least 40 pixels wide

### REQ-008: Navigate between periods

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to move to the previous or next month or week, and to jump to the current month or week.
- **Rationale:** Users must reach dates outside the currently displayed period.

**Acceptance criteria**

1. **Given** the month view shows March 2025 **When** the Calendar Owner clicks the next-period control **Then** the month view shows April 2025
2. **Given** the month view shows March 2025 **When** the Calendar Owner clicks the today control **Then** the month view shows the month containing the current date

### REQ-009: Create an all-day event

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to create an all-day event that has a date but no start or end time, and shall display all-day events without a time label.
- **Rationale:** Birthdays, holidays and deadlines occupy a whole day and must not be pinned to an hour.

**Acceptance criteria**

1. **Given** the event creation form is open **When** the Calendar Owner marks the event as all-day, selects the date 2025-03-10 and saves it with the title "Holiday" **Then** the start- and end-time fields are hidden during creation and "Holiday" is shown in the all-day area of 2025-03-10 with no time label

### REQ-010: Create a weekly recurring event

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall allow the Calendar Owner to mark an event as repeating weekly on the weekday of its start date, limited either by an end date or by a number of occurrences.
- **Rationale:** Weekly events are the only recurrence type requested and cover most recurring appointments.

**Acceptance criteria**

1. **Given** the event creation form is open **When** the Calendar Owner creates an event starting Monday 2025-03-10 09:00 with weekly repetition until 2025-04-07 **Then** the series contains exactly 5 occurrences: 2025-03-10, 2025-03-17, 2025-03-24, 2025-03-31 and 2025-04-07
2. **Given** the event creation form is open **When** the Calendar Owner creates an event starting 2025-03-10 with weekly repetition and 3 occurrences **Then** the series contains exactly 3 occurrences: 2025-03-10, 2025-03-17 and 2025-03-24

### REQ-011: Render recurring occurrences in the views

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall show every occurrence of a weekly recurring series in the month view and the week view at the occurrence's date and time.
- **Rationale:** Recurring events are useless if only the first occurrence is visible.

**Acceptance criteria**

1. **Given** a weekly series starts Monday 2025-03-10 with 3 occurrences **When** the Calendar Owner opens the month view for March 2025 **Then** the event title appears on 2025-03-10, 2025-03-17 and 2025-03-24 and on no other day
2. **Given** a weekly series starts Sunday 2025-11-30 with 3 occurrences (2025-11-30, 2025-12-07, 2025-12-14) **When** the Calendar Owner opens the month view for December 2025 **Then** exactly two entries of the series are shown, one entry in the cell of 2025-12-07 and one entry in the cell of 2025-12-14, and each occurrence is shown exactly once

### REQ-012: Edit or delete a single occurrence or the whole series

- **Priority:** should
- **Actors:** Calendar Owner
- **Statement:** The system shall ask the Calendar Owner whether an edit or deletion of a recurring event applies to only the selected occurrence or to all occurrences, and shall apply the chosen scope.
- **Rationale:** Recurring appointments often change for one date only (e.g. a cancelled session).

**Acceptance criteria**

1. **Given** a weekly series has occurrences on 2025-03-10 and 2025-03-17 **When** the Calendar Owner edits the 2025-03-17 occurrence, chooses "this occurrence only" and changes the title to "Team Sync (moved)" **Then** 2025-03-17 shows "Team Sync (moved)" while 2025-03-10 keeps the original title
2. **Given** a weekly series has occurrences on 2025-03-10 and 2025-03-17 **When** the Calendar Owner deletes the 2025-03-10 occurrence and chooses "all occurrences" **Then** neither 2025-03-10 nor 2025-03-17 shows the event

### REQ-013: Search events by title

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall let the Calendar Owner search events by a case-insensitive substring of the title and shall list every matching event with its date and time, ordered by start date-time ascending.
- **Rationale:** Search is the only navigation aid requested for finding events far from the visible period.

**Acceptance criteria**

1. **Given** the events "Team Sync" on 2025-03-10 and "Lunch" on 2025-03-12 exist **When** the Calendar Owner searches for "team" **Then** exactly one result is listed: "Team Sync" with its date 2025-03-10 and time 10:00
2. **Given** the events "Team Sync" on 2025-03-10 and "Lunch" on 2025-03-12 exist **When** the Calendar Owner searches for "zzz" **Then** an empty result list with the message "No events found" is shown

### REQ-014: Show event details

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall open a detail view showing title, date, start and end time (or "all day"), recurrence rule and description when the Calendar Owner selects an event in the month or week view.
- **Rationale:** Descriptions and recurrence details do not fit into the compact grid cells.

**Acceptance criteria**

1. **Given** an event "Team Sync" on 2025-03-10 10:00-11:00 with description "Weekly planning" exists **When** the Calendar Owner clicks it in the month view **Then** a detail view shows the title "Team Sync", the date 2025-03-10, the times 10:00-11:00 and the description "Weekly planning"

### REQ-015: Persist events locally

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall store all events in a local SQLite database through the local Python backend so that every saved event is available after a page reload, a browser restart or a restart of the backend.
- **Rationale:** A calendar is only useful if the schedule survives the session in which it was entered.

**Acceptance criteria**

1. **Given** the Calendar Owner has created 10 events **When** the page is reloaded and the app is opened again **Then** all 10 events are listed with unchanged titles, dates and times
2. **Given** the Calendar Owner has created 10 events **When** the backend process is stopped, started again and the page is reloaded **Then** all 10 events are listed with unchanged titles, dates and times

### REQ-016: In-app reminder for a starting event

- **Priority:** could
- **Actors:** Calendar Owner
- **Statement:** The system shall show an in-app reminder banner with the text "Reminder: <title>" when the start time of an event is reached while the app is open.
- **Rationale:** Reminders are deliberately limited to the open app because no external notification channel is integrated.

**Acceptance criteria**

1. **Given** the app is open and an event "Team Sync" starts at 10:00 **When** the local clock reaches 10:00 **Then** a banner reading "Reminder: Team Sync" is shown inside the app window

### REQ-017: Run the app with Docker

- **Priority:** must
- **Actors:** Calendar Owner
- **Statement:** The system shall provide a Dockerfile and a docker-compose file so that the Calendar Owner can start the complete app with a single docker compose up command, with the SQLite database stored in a mounted volume and the app available at http://127.0.0.1:8000.
- **Rationale:** The app must run outside the development environment in a reproducible way, without installing Python dependencies by hand.

**Acceptance criteria**

1. **Given** Docker is installed and the repository is checked out **When** the Calendar Owner runs docker compose up **Then** the app is available at http://127.0.0.1:8000 within 30 seconds and the month view of the current month is shown
2. **Given** the app runs with docker compose **When** a GET request is issued to http://127.0.0.1:8000/api/events **Then** the response is HTTP 200 with a JSON list of events

## Non-Functional Requirements

### NFR-001: Month view render time

- **Category:** performance
- **Statement:** The system shall fully render the month view for a month containing 500 events within 1 second, measured from the Owner's click on the month to the fully drawn grid and including the backend API response, on a laptop with a 4-core CPU and 8 GB RAM.

**Acceptance criteria**

1. **Given** 500 events exist in March 2025 in the local SQLite database **When** the Calendar Owner opens the month view for March 2025 **Then** the grid with all 500 event entries is visible within 1 second

### NFR-002: Search response time

- **Category:** performance
- **Statement:** The system shall return title search results within 500 milliseconds for a calendar holding up to 5,000 events, measured from the last keystroke to the displayed result list and including the backend query.

**Acceptance criteria**

1. **Given** 5,000 events are stored in the local SQLite database **When** the Calendar Owner searches for "sync" **Then** the result list is displayed within 500 milliseconds of the last keystroke
2. **Given** 5,000 events are stored in the local SQLite database **When** the Calendar Owner searches for "zzz" **Then** the message "No events found" is displayed within 500 milliseconds of the last keystroke

### NFR-003: No data loss across restarts

- **Category:** reliability
- **Statement:** The system shall keep 100% of committed events readable after a browser restart and after a stop and restart of the local backend or its Docker container; a test with 1,000 stored events shall show zero lost or altered records.

**Acceptance criteria**

1. **Given** 1,000 events have been saved in the local SQLite database **When** the backend is stopped and restarted, the browser is closed and reopened, and the app is loaded **Then** all 1,000 events are readable with unchanged titles, dates and times within 3 seconds
2. **Given** the app runs with docker compose and 10 events have been saved **When** the container is stopped with docker compose down and started again with docker compose up **Then** all 10 events are still listed, because the SQLite file is stored in a mounted volume

### NFR-004: Event data stays on the device

- **Category:** security
- **Statement:** The system shall keep all event data on the local machine: the browser shall send event data only to the loopback address 127.0.0.1:8000; in a 10-minute session with 20 events created and viewed, the browser network log shall contain zero requests to any non-loopback host.

**Acceptance criteria**

1. **Given** the app is open and 20 events have been created **When** the Calendar Owner browses the month view, the week view and runs one search, with the browser network log recording **Then** every recorded request targets 127.0.0.1:8000 and no request targets any other host
2. **Given** the app is open and 20 events have been created **When** the Calendar Owner browses the month view, the week view and runs one search, with the browser network log recording **Then** no recorded request to a non-loopback host contains any of the event titles or descriptions

### NFR-005: Browser support

- **Category:** portability
- **Statement:** The system shall support only the current stable version of Google Chrome; the flows create event, open month view, open week view and search shall pass in that browser.

**Acceptance criteria**

1. **Given** Google Chrome in its current stable version **When** the flow create event, open month view, open week view, search is executed once **Then** all four flows succeed without a JavaScript console error

### NFR-006: Local-only access

- **Category:** security
- **Statement:** The system shall be reachable only from the local machine: run directly with Python, the backend binds to 127.0.0.1; run in Docker, it binds to 0.0.0.0 inside the container and the port is published only on the host loopback 127.0.0.1:8000. A connection attempt from another device on the same network is refused within 5 seconds while local requests succeed.

**Acceptance criteria**

1. **Given** the backend is running on port 8000, started either with Python or with docker compose, and another machine is on the same local network **When** a request is issued from that other machine to http://<host-ip>:8000/api/events **Then** the connection is refused within 5 seconds and no event data is returned
2. **Given** the backend is running on port 8000 **When** a GET request is issued from the local machine to http://127.0.0.1:8000/api/events **Then** the response is HTTP 200 with a JSON list of events

## Assumptions

- The calendar is single-user: there are no accounts, no login and no sharing; every event belongs to the one local user. _(source: unanswered_question; related: REQ-001, REQ-005, REQ-015, NFR-004)_
- Data is stored locally on the user's machine in a SQLite database file accessed by the local Python backend; no remote or shared server (e.g. PostgreSQL) is used and the data survives restarts. _(source: unanswered_question; related: REQ-015, NFR-003)_
- Architecture: a Python backend (lightweight web framework such as Flask or FastAPI with the standard sqlite3 module) exposes a JSON REST API under /api on http://127.0.0.1:8000 and serves the static browser frontend (HTML/CSS/JavaScript) from the same origin; the host, port and database path are configurable via environment variables and the app runs as a single process, either directly or in one Docker container. _(source: inferred; related: REQ-015, NFR-001, NFR-002, NFR-003, NFR-004, NFR-006)_
- The app is started either with python app.py or with docker compose up; the container publishes port 8000 only on the host loopback (127.0.0.1:8000) and stores the SQLite file in a mounted volume. Automatic start as a system service or daemon is not provided. _(source: inferred; related: REQ-015, NFR-003, NFR-006)_
- No external integrations exist in the first version: no Google Calendar or Microsoft 365 sync, no email invitations and no push or desktop notifications; reminders are displayed inside the app only. _(source: unanswered_question; related: REQ-016, NFR-004)_
- Recurrence is limited to a single weekly rule anchored on the weekday of the start date with a fixed interval of one week; daily, monthly, yearly and custom-interval rules are not supported. _(source: inferred; related: REQ-010, REQ-011, REQ-012)_
- The weekly recurrence rule is stored once on the series event; the backend computes the occurrences on request, and single-occurrence edits or deletions are stored as exception records that reference the series and the original occurrence date. _(source: inferred; related: REQ-010, REQ-011, REQ-012)_
- All dates and times are interpreted in the browser's local timezone and stored in SQLite as ISO 8601 local date-time strings without a timezone offset; an event has no timezone attribute of its own. _(source: inferred; related: REQ-001, REQ-006, REQ-007, REQ-010)_
- The week starts on Monday and the week view shows Monday to Sunday. _(source: inferred; related: REQ-007, REQ-008)_
- Search covers the event title only (as requested) and does not search descriptions. _(source: inferred; related: REQ-013)_
- Deleting an event is permanent; there is no trash bin, archive or undo. _(source: inferred; related: REQ-005)_
- Timed events spanning several days are shown in each covered day cell of the month view, but the week view only renders the part of an event that falls inside the displayed week. _(source: inferred; related: REQ-006, REQ-007)_
- The local REST API has no authentication or user accounts, because only the Calendar Owner on the same machine can reach it (see NFR-006). _(source: inferred; related: NFR-004, NFR-006)_
- Because there is only one local user, the backend handles requests sequentially without multi-user locking or concurrency control; simultaneous use from several browsers is not supported. _(source: inferred; related: REQ-015, NFR-003)_
- Browsers other than the current stable Google Chrome are not supported or tested in the first version. _(source: inferred; related: NFR-005)_
- CR-002 is a client-side code defect only and changes no requirement: the month and week sections in index.html are toggled by the HTML hidden attribute (styles.css enforces [hidden] { display: none !important; }), so CalendarPage._sync_view() in calendar_page.js must set monthView.hidden = !isMonth and weekView.hidden = isMonth in addition to the existing style.display handling; the fix is guarded by a regression test in tests/test_calendar_views.py that fails before and passes after the change. _(source: inferred; related: REQ-006, REQ-007)_
- CR-003 is a CSS layout defect only and changes no requirement: calendar_page.js renders its own 8-column div.week-grid with an inline grid-template-columns and appends it into #week-body, while styles.css also declares .week-body as an 8-column grid, which squeezes the whole JS grid into the first cell; the fix is limited to styles.css, where .week-body must become a normal block container (display: block, keeping overflow-y: auto and max-height) so the inline grid of .week-grid controls the layout. The fix is guarded by one regression test in tests/test_calendar_views.py that fails before and passes after the change, e.g. by asserting that the .week-body rule in styles.css does not use display: grid. _(source: inferred; related: REQ-007)_
- CR-005 is a client-side rendering defect only and changes no requirement: in calendar_page.js, CalendarPage._render_month_events must keep its existing per-day buckets (one bucket per covered day key, so REQ-006's multi-day behaviour is preserved) but create the chips for each bucket and append them directly into that bucket's own day cell, each chip keeping its own click handler with its own event id and its own day key; the shared DocumentFragment across buckets and the second fill loop are removed, so no occurrence chip is rendered into a cell of a different day. The fix is guarded by one regression test in tests/test_calendar_views.py that fails before and passes after the change. _(source: inferred; related: REQ-006, REQ-011, REQ-014)_
- CR-006 is a test-only correction and changes no requirement, no code and no design: the calendar_page.js change from CR-005 stands unchanged. Only tests/test_calendar_views.py is adjusted so that test_month_view_places_each_occurrence_chip_in_its_own_day_cell asserts the per-chip identity (chip.dataset.eventId, chip.dataset.date) and the click listener that calls select_event with the chip's own date key inside the helper _create_month_event(), and asserts that _render_month_events() calls _create_month_event(occurrence, ..., key) with each day bucket's own key, instead of looking for those bindings inside _render_month_events() itself. _(source: inferred; related: REQ-006, REQ-011, REQ-014)_

## Out of Scope

- User accounts, login and sharing or syncing calendars between users or devices
- Hosting the backend on a remote server or cloud, and multi-device access
- Google Calendar / Microsoft 365 synchronisation and any import or export of iCalendar files
- Email invitations, attendees and RSVP handling
- Push, desktop or email notifications and reminder scheduling while the app or backend is closed
- Recurrence types other than weekly (daily, monthly, yearly, custom intervals, exceptions by rule)
- Multiple calendars, categories, colour labels and per-event location with address lookup
- Drag-and-drop moving or resizing of events in the week view and clash/overlap detection
- Timezone selection per event and travel-time handling
- Agenda, day or year views, and printing
- Native mobile or desktop applications
- Browser-only storage (IndexedDB or localStorage) as the primary event store
- Automatic start of the backend as a system service or daemon, and installer packaging
- Support for browsers other than the current stable Google Chrome
