# Requirements: To-Do-App

_Revision 2 · updated 2026-11-26T19:38:43+00:00 · source: agent_

<!-- Edit freely, but keep the structure: section headings, '### ID: Title' lines and the '- **Field:** value' lines. To add a requirement use '### NEW: Title'. Every requirement needs at least one 'N. **Given** ... **When** ... **Then** ...' line. -->

## Summary

A single-user Python command-line to-do application invoked as "python -m todo <command>". It lets one local user add, list (all/open/done), mark done, mark open again, edit the title of, and delete tasks, where every task has an auto-incremented id, a required title (1-200 characters), a done flag and a created timestamp. All tasks persist in one local JSON file in the user's home directory (overridable via an environment variable), and invalid input or an unknown id is reported with a clear error message and exit code 1.

## Actors

- **User**: The single local user who runs the CLI on their own machine, owns the task file and has full permissions on all tasks; there are no accounts or logins.

## Functional Requirements

### REQ-001: Add a task

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall allow the User to create a task via "python -m todo add <title>" and store it with an auto-incremented id, the given title, done=false and a created timestamp.
- **Rationale:** Creating tasks is the primary purpose of the app.

**Acceptance criteria**

1. **Given** no task file exists yet **When** the User runs "python -m todo add "Buy milk"" **Then** the command exits with code 0, prints a confirmation containing the new id 1, and the stored task has title "Buy milk" and done=false
2. **Given** one task with id 1 already exists **When** the User runs "python -m todo add "Write report"" **Then** the command exits with code 0 and the new task is stored with id 2
3. **Given** a title of exactly 200 characters **When** the User runs "python -m todo add <200-char title>" **Then** the command exits with code 0 and the task is stored with that full title

### REQ-002: List all tasks

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall list all stored tasks, regardless of their done flag, when the User runs "python -m todo list".
- **Rationale:** The User needs an overview of all existing tasks.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" (open) and task 2 "Write report" (done) are stored **When** the User runs "python -m todo list" **Then** the output contains a line for id 1 with "Buy milk" and a line for id 2 with "Write report", and the exit code is 0

### REQ-003: List only open tasks

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall list only tasks whose done flag is false when the User runs "python -m todo list --open".
- **Rationale:** Filtering by open tasks is the main way the User sees remaining work.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" (open) and task 2 "Write report" (done) are stored **When** the User runs "python -m todo list --open" **Then** the output contains id 1 "Buy milk", does not contain id 2 "Write report", and the exit code is 0

### REQ-004: List only completed tasks

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall list only tasks whose done flag is true when the User runs "python -m todo list --done".
- **Rationale:** The User needs to review what has already been completed.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" (open) and task 2 "Write report" (done) are stored **When** the User runs "python -m todo list --done" **Then** the output contains id 2 "Write report", does not contain id 1 "Buy milk", and the exit code is 0

### REQ-005: Mark a task as done

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall set the done flag of the task with the given id to true when the User runs "python -m todo done <id>".
- **Rationale:** Completing tasks is a core workflow of a to-do app.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" has done=false **When** the User runs "python -m todo done 1" **Then** the command exits with code 0 and task 1 is stored with done=true
2. **Given** task 1 already has done=true **When** the User runs "python -m todo done 1" **Then** the command exits with code 0 and task 1 remains the only task, still with done=true

### REQ-006: Mark a task as open again

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall set the done flag of the task with the given id to false when the User runs "python -m todo undo <id>".
- **Rationale:** The User must be able to correct an accidentally completed task.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" has done=true **When** the User runs "python -m todo undo 1" **Then** the command exits with code 0 and task 1 is stored with done=false
2. **Given** task 1 has done=false **When** the User runs "python -m todo undo 1" **Then** the command exits with code 0 and task 1 remains stored with done=false

### REQ-007: Edit a task title

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall replace the title of the task with the given id when the User runs "python -m todo edit <id> <new title>".
- **Rationale:** Titles need correction without deleting and recreating a task.

**Acceptance criteria**

1. **Given** task 1 is stored with title "Buy milk" **When** the User runs "python -m todo edit 1 "Buy oat milk"" **Then** the command exits with code 0, task 1 has title "Buy oat milk", and the id, done flag and created timestamp of task 1 are unchanged
2. **Given** task 1 is stored with title "Buy milk" **When** the User runs "python -m todo edit 1 """ **Then** the command exits with code 1, prints the message "Title is required", and task 1 still has title "Buy milk"

### REQ-008: Delete a task with confirmation flag

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall permanently remove the task with the given id when the User runs "python -m todo delete <id> --yes".
- **Rationale:** Obsolete tasks must be removable, with an explicit confirmation guard.

**Acceptance criteria**

1. **Given** tasks 1 "Buy milk" and 2 "Write report" are stored **When** the User runs "python -m todo delete 1 --yes" **Then** the command exits with code 0, task 1 is gone from the stored data and task 2 is still present

### REQ-009: Refuse deletion without confirmation flag

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall refuse to delete a task and leave the stored data unchanged when the User runs delete without the --yes flag.
- **Rationale:** Prevents accidental, irreversible data loss from a mistyped command.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" is stored **When** the User runs "python -m todo delete 1" **Then** the command exits with code 1, prints an error message mentioning the --yes flag, and task 1 is still stored unchanged

### REQ-010: Report unknown task id

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall reject any command that addresses a task id that does not exist, print an error message naming that id, and exit with code 1 without modifying the stored data.
- **Rationale:** Silent failure on a wrong id would hide user mistakes and corrupt expectations.

**Acceptance criteria**

1. **Given** only task 1 is stored **When** the User runs "python -m todo done 99" **Then** the command exits with code 1, prints an error message containing "99", and the stored data still contains only task 1 with done=false
2. **Given** only task 1 is stored **When** the User runs "python -m todo delete 42 --yes" **Then** the command exits with code 1, prints an error message containing "42", and task 1 is still stored

### REQ-011: Reject invalid titles

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall reject a title that is empty, consists only of whitespace, or is longer than 200 characters, print an error message, and exit with code 1 without storing a task.
- **Rationale:** Enforces the stated title constraint of 1-200 characters.

**Acceptance criteria**

1. **Given** no task file exists **When** the User runs "python -m todo add """ **Then** the command exits with code 1, prints the message "Title is required", and no task is stored
2. **Given** no task file exists **When** the User runs "python -m todo add <201-character title>" **Then** the command exits with code 1, prints an error message mentioning the 200-character limit, and no task is stored
3. **Given** no task file exists **When** the User runs "python -m todo add " "" **Then** the command exits with code 1, prints the message "Title is required", and no task is stored

### REQ-012: Reject missing or non-numeric task id

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall reject a task command whose id argument is missing or not an integer, print an error message, and exit with code 1 without modifying the stored data.
- **Rationale:** Malformed arguments must fail loudly instead of silently doing nothing.

**Acceptance criteria**

1. **Given** task 1 is stored **When** the User runs "python -m todo done abc" **Then** the command exits with code 1, prints an error message stating that the id must be an integer, and task 1 is unchanged
2. **Given** task 1 is stored **When** the User runs "python -m todo done" **Then** the command exits with code 1 and prints an error message stating that a task id is required

### REQ-013: Configurable JSON storage location

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall store all tasks in a single JSON file located at ~/.todo.json by default, using the path given by the environment variable TODO_FILE when that variable is set.
- **Rationale:** The stated data model is one local JSON file whose path is configurable via an environment variable.

**Acceptance criteria**

1. **Given** TODO_FILE is unset and ~/.todo.json does not exist **When** the User runs "python -m todo add "Buy milk"" **Then** the file ~/.todo.json exists and contains a JSON document with one task titled "Buy milk"
2. **Given** TODO_FILE is set to /tmp/custom-tasks.json **When** the User runs "python -m todo add "Buy milk"" **Then** the file /tmp/custom-tasks.json exists with the new task and ~/.todo.json is not created or modified

### REQ-014: Persist changes across restarts

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall write every successful state change to the task file before exiting, so that all tasks are available again in a later process invocation.
- **Rationale:** Tasks must survive restarts, which is the point of file persistence.

**Acceptance criteria**

1. **Given** the User has added tasks "Buy milk" and "Write report" and completed task 1 in earlier invocations **When** a new process runs "python -m todo list" **Then** both tasks are listed and task 1 is shown as done

### REQ-015: Treat a missing task file as an empty list

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall treat a nonexistent task file as an empty task list instead of raising an error, and create the file on the first add.
- **Rationale:** A first-time user must be able to start using the app without setup steps.

**Acceptance criteria**

1. **Given** TODO_FILE points to a path that does not exist **When** the User runs "python -m todo list" **Then** the command exits with code 0 and prints the empty-list message
2. **Given** the task file does not exist **When** the User runs "python -m todo add "Buy milk"" **Then** the command exits with code 0 and the task file now exists containing exactly one task

### REQ-016: Refuse to operate on a corrupt task file

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall print an error message and exit with code 1, leaving the file byte-for-byte unchanged, when the task file exists but does not contain valid JSON matching the task format.
- **Rationale:** Overwriting unreadable data would silently destroy the User's tasks.

**Acceptance criteria**

1. **Given** the task file contains the text "not json{" **When** the User runs "python -m todo add "Buy milk"" **Then** the command exits with code 1, prints an error message naming the file path, and the file still contains exactly "not json{"

### REQ-017: Record the creation timestamp

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall record for every task the point in time at which it was created as an ISO 8601 timestamp in UTC.
- **Rationale:** The stated task model includes a created timestamp.

**Acceptance criteria**

1. **Given** no task file exists **When** the User runs "python -m todo add "Buy milk"" **Then** the stored task has a "created" field whose value matches the pattern YYYY-MM-DDTHH:MM:SS followed by a UTC marker

### REQ-018: Assign strictly increasing, never reused ids

- **Priority:** must
- **Actors:** User
- **Statement:** The system shall assign each new task an id that is greater than every id ever assigned before, so that the id of a deleted task is never reused.
- **Rationale:** Stable ids prevent a command from accidentally addressing a different task after a deletion.

**Acceptance criteria**

1. **Given** tasks 1 and 2 exist **When** the User deletes task 2 with "python -m todo delete 2 --yes" and then runs "python -m todo add "New task"" **Then** the new task is stored with id 3, not id 2

### REQ-019: Empty list output

- **Priority:** should
- **Actors:** User
- **Statement:** The system shall print a clear empty-state message and exit with code 0 when a list command finds no matching tasks.
- **Rationale:** An empty result must be distinguishable from an error.

**Acceptance criteria**

1. **Given** the task file contains no tasks **When** the User runs "python -m todo list --open" **Then** the command exits with code 0 and prints the message "No tasks found."
2. **Given** task 1 "Buy milk" exists with done=false **When** the User runs "python -m todo list --done" **Then** the command exits with code 0 and prints the message "No tasks found."

### REQ-020: Consistent list output format

- **Priority:** should
- **Actors:** User
- **Statement:** The system shall render each listed task on its own line as "<id> <done indicator> <title>", with exactly one space between the id and the done indicator and exactly one space between the done indicator and the title, where the done indicator is "[x]" for done tasks and "[ ]" for open tasks.
- **Rationale:** The User needs to read the id for follow-up commands and see the done state at a glance, in a stable machine-checkable layout.

**Acceptance criteria**

1. **Given** task 1 "Buy milk" (open) and task 2 "Write report" (done) are stored **When** the User runs "python -m todo list" **Then** the output contains a line equal to "1 [ ] Buy milk" and a line equal to "2 [x] Write report"
2. **Given** task 1 "Buy milk" is stored with done=false **When** the User runs "python -m todo list" **Then** the task line is exactly "1 [ ] Buy milk" with no double space between id, indicator and title (regression for CR-001)
3. **Given** task 2 "Write report" is stored with done=true **When** the User runs "python -m todo list" **Then** the task line is exactly "2 [x] Write report" with no double space between id, indicator and title (regression for CR-001)

## Non-Functional Requirements

### NFR-001: List performance

- **Category:** performance
- **Statement:** The system shall print the output of any list command within 1 second for a task file containing 1,000 tasks on a standard laptop.

**Acceptance criteria**

1. **Given** the task file contains 1,000 tasks **When** the User runs "python -m todo list" **Then** the command completes and prints all 1,000 lines within 1 second measured wall-clock

### NFR-002: No third-party dependencies

- **Category:** portability
- **Statement:** The system shall run on Python 3.9 or newer on Linux, macOS and Windows using only the Python standard library, with no installable third-party packages required.

**Acceptance criteria**

1. **Given** a Python 3.9 interpreter with an empty site-packages directory **When** the User runs "python -m todo add "Buy milk"" **Then** the command exits with code 0 without any ModuleNotFoundError

### NFR-003: Write safety

- **Category:** reliability
- **Statement:** The system shall leave the task file as valid JSON containing all previously stored tasks and no partial task records if the process is interrupted or crashes during a write.

**Acceptance criteria**

1. **Given** a task file containing tasks 1 to 5 and a write in progress for task 6 **When** the process is terminated with SIGKILL during that write **Then** the task file still parses as JSON and contains tasks 1 to 5 intact

## Assumptions

- The app is single-user: there are no accounts, no login and no data sharing between users; all tasks belong to the one local user. _(source: unanswered_question; related: REQ-001, REQ-002, REQ-013)_
- The default task file path is ~/.todo.json and the environment variable overriding it is named TODO_FILE. _(source: inferred; related: REQ-013, REQ-015, REQ-016)_
- The "undo" command reverts a task's done flag to false; it is not a general undo history and does not restore deleted tasks. _(source: inferred; related: REQ-006, REQ-008)_
- List filtering is selected with the flags --open and --done; plain "list" shows all tasks. _(source: inferred; related: REQ-002, REQ-003, REQ-004)_
- List output uses the single-space format "<id> <done indicator> <title>", e.g. "1 [ ] Buy milk" for open tasks and "2 [x] Write report" for done tasks, one line per task, with no additional padding or double spaces. _(source: inferred; related: REQ-020)_
- A list command with no matching tasks prints "No tasks found." and exits with code 0. _(source: inferred; related: REQ-019)_
- Running done on an already-done task or undo on an already-open task succeeds idempotently with exit code 0 and does not change stored data. _(source: inferred; related: REQ-005, REQ-006)_
- A title consisting only of whitespace is treated as empty and rejected; titles are otherwise stored verbatim without trimming. _(source: inferred; related: REQ-011)_
- Ids are strictly increasing and never reused after deletion; this is tracked without storing a separate counter field beyond the tasks themselves. _(source: inferred; related: REQ-018)_
- The created timestamp is stored as an ISO 8601 UTC string in the JSON record; the list output does not display it. _(source: inferred; related: REQ-017, REQ-020)_
- A nonexistent task file means an empty task list; an existing but unparsable task file is an error, and the file is never overwritten in that case. _(source: inferred; related: REQ-015, REQ-016)_
- The tool uses only the Python standard library and supports Python 3.9+ on Linux, macOS and Windows. _(source: inferred; related: NFR-002)_
- Writes replace the task file atomically (temporary file plus rename) so an interrupted write cannot corrupt stored tasks. _(source: inferred; related: NFR-003)_
- CR-001 is treated as a pure code defect with no requirement change: REQ-020 keeps its id and meaning and only states the spacing explicitly, so the fix belongs in Cli.format_task in todo/api/cli.py plus one regression test asserting the exact lines "1 [ ] Buy milk" and "2 [x] Write report". _(source: unanswered_question; related: REQ-020)_

## Out of Scope

- User accounts, login, permissions or any multi-user/collaborative task lists
- A web, desktop, mobile or TUI interface; only the CLI is provided
- Task descriptions, due dates, priorities, tags or categories
- Reminders and notifications
- Recurring tasks
- Import/export to or from other formats or services (CSV, Markdown, calendars)
- Server-side storage, synchronization or remote API access
- Search, custom sorting, and filtering by any attribute other than the done flag
- Restoring deleted tasks (no trash, no general undo history)
- Editing attributes other than the title
- Configurable or colored list output formatting (e.g. column alignment, ANSI colors) beyond the fixed "<id> <done indicator> <title>" line
