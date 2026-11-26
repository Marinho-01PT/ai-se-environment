/**
 * CalendarPage - browser frontend controller for the local calendar app.
 *
 * Renders the month grid (REQ-006, REQ-011) and the week time grid (REQ-007),
 * handles previous / next / today navigation (REQ-008), opens the event detail
 * dialog through the REST API (REQ-014) and runs the reminder polling timer
 * (REQ-016). Month rendering is batched per day bucket so a month with hundreds
 * of events is drawn quickly (NFR-001); only Chrome needs to be supported
 * (NFR-005).
 */
(function () {
  'use strict';

  /** Pixel height of one hour row in the week view. */
  const HOUR_HEIGHT = 48;
  /** Default reminder poll interval in milliseconds. */
  const DEFAULT_REMINDER_INTERVAL_MS = 30000;
  /** Maximum number of day cells one occurrence may cover while rendering. */
  const MAX_SPAN_DAYS = 400;

  const WEEKDAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const MONTH_NAMES = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'
  ];
  const MONTH_NAMES_SHORT = [
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
  ];

  /* ------------------------------------------------------------------ */
  /* small date helpers (all dates are handled in the local timezone)     */
  /* ------------------------------------------------------------------ */

  function pad2(value) {
    return String(value).padStart(2, '0');
  }

  /**
   * Convert a Date or an ISO-ish string ("YYYY-MM-DD" or "YYYY-MM-DDTHH:MM")
   * into a Date at local midnight of that day.
   */
  function toDate(value) {
    if (value instanceof Date) {
      return new Date(value.getFullYear(), value.getMonth(), value.getDate());
    }
    if (typeof value === 'string') {
      const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value);
      if (match) {
        return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
      }
    }
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) {
      return new Date(NaN);
    }
    return new Date(parsed.getFullYear(), parsed.getMonth(), parsed.getDate());
  }

  /** Format a Date or date string as "YYYY-MM-DD" (local time). */
  function toDateString(value) {
    const date = toDate(value);
    if (Number.isNaN(date.getTime())) {
      return '';
    }
    return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  }

  /** Return a new Date shifted by the given number of days. */
  function addDays(value, days) {
    const date = toDate(value);
    date.setDate(date.getDate() + days);
    return date;
  }

  /** Monday-based start of the week containing the given date (REQ-007). */
  function startOfWeek(value) {
    const date = toDate(value);
    const offset = (date.getDay() + 6) % 7; // Monday = 0 ... Sunday = 6
    date.setDate(date.getDate() - offset);
    return date;
  }

  /** Parse a date-time value into a local Date, or null when unparseable. */
  function parseDateTime(value) {
    if (value === null || value === undefined || value === '') {
      return null;
    }
    if (value instanceof Date) {
      return Number.isNaN(value.getTime()) ? null : value;
    }
    const text = String(value);
    const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/.exec(text);
    if (match) {
      return new Date(
        Number(match[1]),
        Number(match[2]) - 1,
        Number(match[3]),
        Number(match[4]),
        Number(match[5]),
        Number(match[6] || 0)
      );
    }
    const dayOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
    if (dayOnly) {
      return new Date(Number(dayOnly[1]), Number(dayOnly[2]) - 1, Number(dayOnly[3]));
    }
    const parsed = new Date(text);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  /** Format the time part of a date-time value as "HH:MM". */
  function formatTime(value) {
    const date = parseDateTime(value);
    if (!date) {
      return '';
    }
    return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  }

  /** True when the value is a plain object. */
  function isObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }

  /* ------------------------------------------------------------------ */
  /* CalendarPage                                                        */
  /* ------------------------------------------------------------------ */

  class CalendarPage {
    /**
     * @param {Object} [options]
     * @param {string} [options.apiBase]        REST base path, defaults to "/api".
     * @param {Object} [options.formDialog]     EventFormDialog instance.
     * @param {Object} [options.searchPanel]    SearchPanel instance.
     * @param {Object} [options.reminderBanner] ReminderBanner instance.
     * @param {boolean} [options.autoLoad]      Render the current month on start.
     */
    constructor(options = {}) {
      const opts = isObject(options) ? options : {};

      const rawBase = typeof opts.apiBase === 'string' && opts.apiBase.trim()
        ? opts.apiBase.trim()
        : '/api';
      this.api_base = rawBase.replace(/\/+$/, '');

      this.formDialog = opts.formDialog || opts.eventFormDialog || opts.dialog || null;
      this.searchPanel = opts.searchPanel || opts.search || null;
      this.reminderBanner = opts.reminderBanner || opts.banner || opts.reminder_banner || null;

      this.view_mode = 'month';
      const today = new Date();
      this.anchor_date = new Date(today.getFullYear(), today.getMonth(), 1);
      this.reminder_timer_id = null;
      this.reminder_interval_ms = DEFAULT_REMINDER_INTERVAL_MS;
      this.occurrences = [];
      this.selected_occurrence_date = null;

      this._elements = {};
      this._request_token = 0;
      this._loaded_once = false;
      this._bound = false;
      this._month_cells = null;
      this._week_columns = null;
      this._week_allday = null;

      this._wire_dialog();

      const start = () => {
        this._bind_events();
        this._wire_dialog();
        if (this._loaded_once) {
          this.reload();
        } else if (opts.autoLoad !== false) {
          this.go_to_today();
        }
      };

      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
      } else {
        window.setTimeout(start, 0);
      }
    }

    /* -------------------------------------------------------------- */
    /* public API (class diagram)                                      */
    /* -------------------------------------------------------------- */

    /**
     * Render the month grid of the given (1-based) month (REQ-006, REQ-011).
     *
     * @param {number} year  Four digit year.
     * @param {number} month Month number, 1 = January.
     */
    load_month(year, month) {
      const now = new Date();
      let targetYear = Number(year);
      let targetMonth = Number(month);
      if (!Number.isFinite(targetYear)) {
        targetYear = now.getFullYear();
      }
      if (!Number.isFinite(targetMonth)) {
        targetMonth = now.getMonth() + 1;
      }

      const first = new Date(targetYear, targetMonth - 1, 1);
      this.view_mode = 'month';
      this.anchor_date = new Date(first.getFullYear(), first.getMonth(), 1);
      this._loaded_once = true;

      // Month / week sections are switched through the hidden attribute as well
      // as inline display (CR-002, REQ-006, REQ-007).
      this._sync_view();
      this._update_period_label();

      const last = new Date(first.getFullYear(), first.getMonth() + 1, 0);
      this._build_month_skeleton(first, last);

      const token = this._next_token();
      this._set_status('Loading events…');
      // Ask for one extra day so events on the last day of the month are never
      // lost to an exclusive range end; cells outside the month are ignored.
      this._fetch_occurrences(first, addDays(last, 1))
        .then((occurrences) => {
          if (token !== this._request_token) {
            return;
          }
          this.render_occurrences(occurrences);
          this._set_status('');
        })
        .catch((error) => {
          if (token !== this._request_token) {
            return;
          }
          this.render_occurrences([]);
          this._set_status(error && error.message ? error.message : 'Could not load events');
        });
    }

    /**
     * Render the week grid (Monday to Sunday) containing the anchor date
     * (REQ-007, REQ-011).
     *
     * @param {Date|string} anchor Any date inside the wanted week.
     */
    load_week(anchor) {
      const base = anchor === undefined || anchor === null ? new Date() : toDate(anchor);
      const start = startOfWeek(Number.isNaN(base.getTime()) ? new Date() : base);

      this.view_mode = 'week';
      this.anchor_date = start;
      this._loaded_once = true;

      this._sync_view();
      this._update_period_label();
      this._build_week_skeleton(start);

      const end = addDays(start, 6);
      const token = this._next_token();
      this._set_status('Loading events…');
      this._fetch_occurrences(start, addDays(end, 1))
        .then((occurrences) => {
          if (token !== this._request_token) {
            return;
          }
          this.render_occurrences(occurrences);
          this._set_status('');
        })
        .catch((error) => {
          if (token !== this._request_token) {
            return;
          }
          this.render_occurrences([]);
          this._set_status(error && error.message ? error.message : 'Could not load events');
        });
    }

    /**
     * Move one period forward or backward (REQ-008).
     *
     * @param {string} direction "prev" or "next".
     */
    navigate(direction) {
      const step = direction === 'prev' ? -1 : (direction === 'next' ? 1 : 0);
      if (step === 0) {
        return;
      }
      if (this.view_mode === 'week') {
        this.load_week(addDays(this.anchor_date, 7 * step));
        return;
      }
      const next = new Date(
        this.anchor_date.getFullYear(),
        this.anchor_date.getMonth() + step,
        1
      );
      this.load_month(next.getFullYear(), next.getMonth() + 1);
    }

    /** Jump back to the current month or week (REQ-008). */
    go_to_today() {
      const today = new Date();
      if (this.view_mode === 'week') {
        this.load_week(today);
      } else {
        this.load_month(today.getFullYear(), today.getMonth() + 1);
      }
    }

    /**
     * Load an event and open its detail view (REQ-014).
     *
     * @param {number} event_id               Identifier of the series / event.
     * @param {string|Date} [occurrence_date] Clicked occurrence date.
     */
    select_event(event_id, occurrence_date) {
      const id = Number(event_id);
      if (!Number.isFinite(id)) {
        return;
      }
      this.selected_occurrence_date = occurrence_date ? toDateString(occurrence_date) : null;

      const token = this._next_token();
      fetch(`${this.api_base}/events/${encodeURIComponent(String(id))}`, {
        method: 'GET',
        headers: { Accept: 'application/json' }
      })
        .then((response) => {
          if (response.status === 404) {
            throw new Error('Event not found');
          }
          if (!response.ok) {
            throw new Error(`Could not load the event (HTTP ${response.status})`);
          }
          return response.json();
        })
        .then((payload) => {
          if (token !== this._request_token) {
            return;
          }
          this._set_status('');
          this.show_details(payload);
        })
        .catch((error) => {
          if (token !== this._request_token) {
            return;
          }
          this._set_status(error && error.message ? error.message : 'Could not load the event');
        });
    }

    /**
     * Render the given occurrences in the active view (REQ-006, REQ-007, REQ-011).
     *
     * @param {Array<Object>} occurrences Occurrence JSON payloads.
     */
    render_occurrences(occurrences) {
      this.occurrences = Array.isArray(occurrences) ? occurrences.slice() : [];
      this._sort_occurrences();
      if (this.view_mode === 'week') {
        this._render_week_events();
      } else {
        this._render_month_events();
      }
    }

    /**
     * Hand an already-fetched event JSON to the dialog (REQ-014).
     *
     * @param {Object} event Event payload returned by /api/events/<id>.
     */
    show_details(event) {
      const payload = isObject(event) ? event : {};
      if (!this.formDialog || typeof this.formDialog.open_edit !== 'function') {
        return;
      }
      this.formDialog.open_edit(payload, this.selected_occurrence_date || null);
    }

    /**
     * Start the in-app reminder polling timer (REQ-016).
     *
     * @param {number} [interval_ms] Poll interval in milliseconds.
     */
    start_reminders(interval_ms) {
      const interval = Number(interval_ms) > 0
        ? Number(interval_ms)
        : DEFAULT_REMINDER_INTERVAL_MS;
      this.stop_reminders();
      this.reminder_interval_ms = interval;
      this.reminder_timer_id = window.setInterval(() => {
        this.poll_reminders();
      }, interval);
      this.poll_reminders();
    }

    /** Stop the reminder polling timer. */
    stop_reminders() {
      if (this.reminder_timer_id !== null && this.reminder_timer_id !== undefined) {
        window.clearInterval(this.reminder_timer_id);
        this.reminder_timer_id = null;
      }
    }

    /** Fetch today's occurrences and feed the due ones to the banner (REQ-016). */
    poll_reminders() {
      const banner = this.reminderBanner;
      if (!banner || typeof banner.check_due !== 'function') {
        return;
      }
      const now = new Date();
      const dayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const dayEnd = addDays(dayStart, 1);

      this._fetch_occurrences(dayStart, dayEnd)
        .then((occurrences) => {
          const due = occurrences.filter((occurrence) =>
            CalendarPage._is_due(occurrence, now, this.reminder_interval_ms)
          );
          if (due.length > 0) {
            banner.check_due(due);
          }
        })
        .catch(() => {
          // Reminders are best effort; a transient failure must not break the UI.
        });
    }

    /** Reload the currently displayed period (used after save / delete). */
    reload() {
      if (this.view_mode === 'week') {
        this.load_week(this.anchor_date);
      } else {
        this.load_month(this.anchor_date.getFullYear(), this.anchor_date.getMonth() + 1);
      }
    }

    /** Alias of {@link CalendarPage#reload}. */
    refresh() {
      this.reload();
    }

    /** Alias of {@link CalendarPage#reload}. */
    reload_current_view() {
      this.reload();
    }

    /* -------------------------------------------------------------- */
    /* data access                                                     */
    /* -------------------------------------------------------------- */

    _next_token() {
      this._request_token += 1;
      return this._request_token;
    }

    /**
     * Load occurrences between two dates from /api/events.
     *
     * @param {Date|string} rangeStart First day of the range.
     * @param {Date|string} rangeEnd   End of the range (exclusive upper bound).
     * @returns {Promise<Array<Object>>}
     */
    _fetch_occurrences(rangeStart, rangeEnd) {
      const start = toDateString(rangeStart);
      const end = toDateString(rangeEnd);
      const url = `${this.api_base}/events?start=${encodeURIComponent(start)}`
        + `&end=${encodeURIComponent(end)}`;

      return fetch(url, { method: 'GET', headers: { Accept: 'application/json' } })
        .then((response) => {
          if (!response.ok) {
            throw new Error(`Could not load events (HTTP ${response.status})`);
          }
          return response.json();
        })
        .then((payload) => CalendarPage._as_list(payload));
    }

    /** Normalise a JSON payload into a plain list of occurrences. */
    static _as_list(payload) {
      if (Array.isArray(payload)) {
        return payload;
      }
      if (isObject(payload)) {
        if (Array.isArray(payload.occurrences)) {
          return payload.occurrences;
        }
        if (Array.isArray(payload.events)) {
          return payload.events;
        }
        if (Array.isArray(payload.results)) {
          return payload.results;
        }
        if (Array.isArray(payload.items)) {
          return payload.items;
        }
      }
      return [];
    }

    /* -------------------------------------------------------------- */
    /* month view                                                      */
    /* -------------------------------------------------------------- */

    _build_month_skeleton(first, last) {
      const header = this._el('month-header');
      const grid = this._el('month-grid');
      this._month_cells = new Map();
      if (!header || !grid) {
        return;
      }

      header.innerHTML = '';
      header.style.display = 'grid';
      header.style.gridTemplateColumns = 'repeat(7, minmax(0, 1fr))';

      const headerFragment = document.createDocumentFragment();
      WEEKDAY_NAMES.forEach((name) => {
        const cell = document.createElement('div');
        cell.className = 'month-weekday';
        cell.textContent = name;
        headerFragment.appendChild(cell);
      });
      header.appendChild(headerFragment);

      grid.innerHTML = '';
      grid.style.display = 'grid';
      grid.style.gridTemplateColumns = 'repeat(7, minmax(0, 1fr))';

      const fragment = document.createDocumentFragment();
      const todayKey = toDateString(new Date());

      // Leading placeholders keep day 1 in its weekday column (REQ-006).
      const leading = (first.getDay() + 6) % 7;
      for (let index = 0; index < leading; index += 1) {
        const filler = document.createElement('div');
        filler.className = 'month-cell month-cell-empty';
        fragment.appendChild(filler);
      }

      const totalDays = last.getDate();
      for (let day = 1; day <= totalDays; day += 1) {
        const date = new Date(first.getFullYear(), first.getMonth(), day);
        const key = toDateString(date);

        const cell = document.createElement('div');
        cell.className = 'month-cell';
        cell.dataset.date = key;
        if (key === todayKey) {
          cell.classList.add('is-today');
        }

        const cellHeader = document.createElement('div');
        cellHeader.className = 'month-cell-header';
        const number = document.createElement('span');
        number.className = 'month-day-number';
        number.textContent = String(day);
        cellHeader.appendChild(number);
        cell.appendChild(cellHeader);

        const allday = document.createElement('div');
        allday.className = 'month-cell-allday';
        cell.appendChild(allday);

        const events = document.createElement('div');
        events.className = 'month-cell-events';
        cell.appendChild(events);

        this._month_cells.set(key, { cell: cell, allday: allday, events: events });
        fragment.appendChild(cell);
      }

      // Trailing placeholders keep the last row complete.
      const trailing = (7 - ((leading + totalDays) % 7)) % 7;
      for (let index = 0; index < trailing; index += 1) {
        const filler = document.createElement('div');
        filler.className = 'month-cell month-cell-empty';
        fragment.appendChild(filler);
      }

      grid.appendChild(fragment);
    }

    /**
     * Draw every occurrence once into every day cell it covers (REQ-006,
     * REQ-011).
     *
     * CR-005: the bucketing pass keeps one bucket per covered day key so a
     * multi-day event still appears in each of its day cells, but each bucket
     * then creates its own chips and appends them directly into that bucket's
     * own day cell. No DocumentFragment is shared across buckets, so no
     * occurrence can leak into a different day's cell and every chip's click
     * handler closes over its own event id and its own occurrence date.
     */
    _render_month_events() {
      const cells = this._month_cells;
      if (!cells) {
        return;
      }

      // Clear each rendered cell's chip containers once before filling so no
      // previous render leaks into the new one (CR-005).
      cells.forEach((entry) => {
        entry.allday.innerHTML = '';
        entry.events.innerHTML = '';
      });

      // Bucketing pass: day key -> items covered by that day. An occurrence is
      // added to EVERY day key it covers (REQ-006) and each recurring
      // occurrence lands on its own date (REQ-011).
      const buckets = new Map();
      this.occurrences.forEach((occurrence) => {
        const span = CalendarPage._occurrence_span(occurrence);
        if (!span) {
          return;
        }
        const firstKey = toDateString(span.first);
        let cursor = span.first;
        let guard = 0;
        while (cursor.getTime() <= span.last.getTime() && guard < MAX_SPAN_DAYS) {
          const key = toDateString(cursor);
          if (cells.has(key)) {
            if (!buckets.has(key)) {
              buckets.set(key, []);
            }
            buckets.get(key).push({ occurrence: occurrence, isStart: key === firstKey });
          }
          cursor = addDays(cursor, 1);
          guard += 1;
        }
      });

      // Fill pass: one iteration over the buckets, each bucket writes only into
      // its own day cell (CR-005).
      buckets.forEach((items, key) => {
        const entry = cells.get(key);
        if (!entry) {
          return;
        }
        items.forEach((item) => {
          const occurrence = item.occurrence;
          // The chip carries this occurrence's own id and this bucket's own
          // day key, so clicking it opens exactly this occurrence (CR-006).
          const chip = this._create_month_event(occurrence, item.isStart, key);
          if (occurrence && occurrence.all_day) {
            entry.allday.appendChild(chip);
          } else {
            entry.events.appendChild(chip);
          }
        });
      });
    }

    /**
     * Build one month chip for a single occurrence inside a single day cell.
     *
     * The chip keeps its own identity (dataset.eventId / dataset.date) and its
     * own click binding that calls select_event with this chip's own date key,
     * so clicking a recurring occurrence opens exactly that occurrence
     * (REQ-006, REQ-011, REQ-014, CR-005, CR-006).
     *
     * @param {Object} occurrence Occurrence JSON payload.
     * @param {boolean} isStart   True when the bucket key is the occurrence start day.
     * @param {string} dateKey    Day key ("YYYY-MM-DD") of the bucket being filled.
     * @returns {HTMLElement}
     */
    _create_month_event(occurrence, isStart, dateKey) {
      const chip = document.createElement('div');
      chip.className = 'month-event';
      chip.dataset.eventId = String(occurrence.event_id);
      chip.dataset.date = dateKey;
      chip.title = occurrence.title || '';
      chip.style.cursor = 'pointer';
      if (occurrence.all_day) {
        chip.classList.add('is-allday');
      }
      if (isObject(occurrence.recurrence) || occurrence.is_recurring) {
        chip.classList.add('is-recurring');
      }

      // All-day events are rendered without a time label (REQ-009).
      if (!occurrence.all_day && isStart) {
        const time = document.createElement('span');
        time.className = 'event-time';
        time.textContent = formatTime(occurrence.start);
        chip.appendChild(time);
      }

      const label = document.createElement('span');
      label.className = 'event-title';
      label.textContent = occurrence.title || '(untitled)';
      chip.appendChild(label);

      chip.addEventListener('click', (event) => {
        event.stopPropagation();
        this.select_event(Number(occurrence.event_id), dateKey);
      });

      return chip;
    }

    /* -------------------------------------------------------------- */
    /* week view                                                       */
    /* -------------------------------------------------------------- */

    _build_week_skeleton(startDate) {
      const header = this._el('week-header');
      const body = this._el('week-body');
      this._week_columns = new Map();
      this._week_allday = new Map();
      if (!header || !body) {
        return;
      }

      header.innerHTML = '';
      body.innerHTML = '';

      const columns = '64px repeat(7, minmax(0, 1fr))';
      header.style.display = 'grid';
      header.style.gridTemplateColumns = columns;

      const corner = document.createElement('div');
      corner.className = 'week-header-corner';
      header.appendChild(corner);

      const todayKey = toDateString(new Date());

      const alldayRow = document.createElement('div');
      alldayRow.className = 'week-allday-row';
      alldayRow.style.display = 'grid';
      alldayRow.style.gridTemplateColumns = columns;

      const alldayLabel = document.createElement('div');
      alldayLabel.className = 'week-allday-label';
      alldayLabel.textContent = 'all-day';
      alldayRow.appendChild(alldayLabel);

      const grid = document.createElement('div');
      grid.className = 'week-grid';
      grid.style.display = 'grid';
      grid.style.gridTemplateColumns = columns;

      // Hour rows from 00:00 to 23:00 (REQ-007).
      const hourColumn = document.createElement('div');
      hourColumn.className = 'week-hour-column';
      for (let hour = 0; hour < 24; hour += 1) {
        const label = document.createElement('div');
        label.className = 'week-hour-label';
        label.style.height = `${HOUR_HEIGHT}px`;
        label.style.boxSizing = 'border-box';
        label.textContent = `${pad2(hour)}:00`;
        hourColumn.appendChild(label);
      }
      grid.appendChild(hourColumn);

      for (let index = 0; index < 7; index += 1) {
        const date = addDays(startDate, index);
        const key = toDateString(date);

        const headerCell = document.createElement('div');
        headerCell.className = 'week-header-day';
        headerCell.dataset.date = key;
        if (key === todayKey) {
          headerCell.classList.add('is-today');
        }
        const name = document.createElement('span');
        name.className = 'week-day-name';
        name.textContent = WEEKDAY_NAMES[index];
        const dateLabel = document.createElement('span');
        dateLabel.className = 'week-day-date';
        dateLabel.textContent = `${date.getDate()} ${MONTH_NAMES_SHORT[date.getMonth()]}`;
        headerCell.appendChild(name);
        headerCell.appendChild(dateLabel);
        header.appendChild(headerCell);

        const alldayCell = document.createElement('div');
        alldayCell.className = 'week-allday-cell';
        alldayCell.dataset.date = key;
        alldayRow.appendChild(alldayCell);
        this._week_allday.set(key, alldayCell);

        const column = document.createElement('div');
        column.className = 'week-day-column';
        column.dataset.date = key;
        column.style.position = 'relative';
        column.style.height = `${24 * HOUR_HEIGHT}px`;
        column.style.boxSizing = 'border-box';
        if (key === todayKey) {
          column.classList.add('is-today');
        }
        for (let hour = 0; hour < 24; hour += 1) {
          const line = document.createElement('div');
          line.className = 'week-hour-line';
          line.style.height = `${HOUR_HEIGHT}px`;
          line.style.boxSizing = 'border-box';
          line.style.borderTop = '1px solid #e5e7eb';
          column.appendChild(line);
        }
        grid.appendChild(column);
        this._week_columns.set(key, column);
      }

      body.appendChild(alldayRow);
      body.appendChild(grid);
    }

    _render_week_events() {
      const columns = this._week_columns;
      if (!columns) {
        return;
      }

      columns.forEach((column) => {
        const blocks = column.querySelectorAll('.week-event');
        for (let index = 0; index < blocks.length; index += 1) {
          blocks[index].remove();
        }
      });
      if (this._week_allday) {
        this._week_allday.forEach((cell) => {
          cell.innerHTML = '';
        });
      }

      this.occurrences.forEach((occurrence) => {
        const start = parseDateTime(occurrence && occurrence.start);
        if (!start) {
          return;
        }
        const end = parseDateTime(occurrence && occurrence.end);
        const span = CalendarPage._occurrence_span(occurrence);
        if (!span) {
          return;
        }

        if (occurrence.all_day) {
          let cursor = span.first;
          let guard = 0;
          while (cursor.getTime() <= span.last.getTime() && guard < 60) {
            const key = toDateString(cursor);
            const cell = this._week_allday ? this._week_allday.get(key) : null;
            if (cell) {
              cell.appendChild(this._create_week_allday_chip(occurrence, key));
            }
            cursor = addDays(cursor, 1);
            guard += 1;
          }
          return;
        }

        let cursor = span.first;
        let guard = 0;
        while (cursor.getTime() <= span.last.getTime() && guard < 60) {
          const key = toDateString(cursor);
          const column = columns.get(key);
          if (column) {
            const dayStart = new Date(
              cursor.getFullYear(), cursor.getMonth(), cursor.getDate(), 0, 0, 0, 0
            );
            const dayEnd = addDays(dayStart, 1);
            const segmentStart = start.getTime() > dayStart.getTime() ? start : dayStart;
            const segmentEnd = end && end.getTime() < dayEnd.getTime() ? end : dayEnd;
            const duration = segmentEnd.getTime() - segmentStart.getTime();
            if (duration > 0) {
              const top = ((segmentStart.getTime() - dayStart.getTime()) / 3600000) * HOUR_HEIGHT;
              const height = Math.max((duration / 3600000) * HOUR_HEIGHT, 18);
              column.appendChild(this._create_week_event_block(occurrence, key, top, height));
            }
          }
          cursor = addDays(cursor, 1);
          guard += 1;
        }
      });
    }

    _create_week_allday_chip(occurrence, dateKey) {
      const chip = document.createElement('div');
      chip.className = 'week-allday-event';
      chip.dataset.eventId = String(occurrence.event_id);
      chip.dataset.date = dateKey;
      chip.textContent = occurrence.title || '(untitled)';
      chip.title = occurrence.title || '';
      chip.style.cursor = 'pointer';
      chip.addEventListener('click', (event) => {
        event.stopPropagation();
        this.select_event(Number(occurrence.event_id), dateKey);
      });
      return chip;
    }

    _create_week_event_block(occurrence, dateKey, top, height) {
      const block = document.createElement('div');
      block.className = 'week-event';
      block.dataset.eventId = String(occurrence.event_id);
      block.dataset.date = dateKey;
      block.style.position = 'absolute';
      block.style.left = '2px';
      block.style.right = '2px';
      block.style.top = `${top}px`;
      block.style.height = `${height}px`;
      block.style.boxSizing = 'border-box';
      block.style.overflow = 'hidden';
      block.style.cursor = 'pointer';
      if (isObject(occurrence.recurrence) || occurrence.is_recurring) {
        block.classList.add('is-recurring');
      }

      const label = `${formatTime(occurrence.start)} ${occurrence.title || ''}`.trim();
      block.textContent = label;
      block.title = label;

      block.addEventListener('click', (event) => {
        event.stopPropagation();
        this.select_event(Number(occurrence.event_id), dateKey);
      });
      return block;
    }

    /* -------------------------------------------------------------- */
    /* rendering helpers                                               */
    /* -------------------------------------------------------------- */

    /**
     * First and last day covered by an occurrence.
     *
     * @returns {{first: Date, last: Date}|null}
     */
    static _occurrence_span(occurrence) {
      if (!isObject(occurrence)) {
        return null;
      }
      const start = parseDateTime(occurrence.start) || parseDateTime(occurrence.date);
      if (!start) {
        return null;
      }
      const first = new Date(start.getFullYear(), start.getMonth(), start.getDate());
      let last = first;

      const end = parseDateTime(occurrence.end);
      if (end) {
        last = new Date(end.getFullYear(), end.getMonth(), end.getDate());
        // An end at exactly midnight marks the exclusive end of the last day.
        if (
          end.getHours() === 0
          && end.getMinutes() === 0
          && end.getSeconds() === 0
          && last.getTime() > first.getTime()
        ) {
          last = addDays(last, -1);
        }
      }
      if (last.getTime() < first.getTime()) {
        last = first;
      }
      return { first: first, last: last };
    }

    /** True when an occurrence starts inside the reminder window (REQ-016). */
    static _is_due(occurrence, now, windowMs) {
      if (!isObject(occurrence)) {
        return false;
      }
      const start = parseDateTime(occurrence.start);
      if (!start) {
        return false;
      }
      const interval = Number(windowMs) > 0 ? Number(windowMs) : DEFAULT_REMINDER_INTERVAL_MS;
      const windowLength = Math.max(interval * 2, 60000);
      const delta = now.getTime() - start.getTime();
      return delta >= 0 && delta <= windowLength;
    }

    _sort_occurrences() {
      this.occurrences.sort((left, right) => {
        const leftStart = parseDateTime(left && left.start);
        const rightStart = parseDateTime(right && right.start);
        const leftTime = leftStart ? leftStart.getTime() : 0;
        const rightTime = rightStart ? rightStart.getTime() : 0;
        if (leftTime !== rightTime) {
          return leftTime - rightTime;
        }
        const leftTitle = String((left && left.title) || '');
        const rightTitle = String((right && right.title) || '');
        return leftTitle.localeCompare(rightTitle);
      });
    }

    /**
     * Switch the month and week sections to match this.view_mode.
     *
     * The HTML marks one of the sections with the hidden attribute and
     * styles.css enforces `[hidden] { display: none !important; }`, so the
     * attribute must be synchronised as well as the inline display value
     * (CR-002, REQ-006, REQ-007).
     */
    _sync_view() {
      const isMonth = this.view_mode === 'month';
      const monthView = this._el('month-view');
      const weekView = this._el('week-view');
      if (monthView) {
        monthView.style.display = isMonth ? '' : 'none';
        monthView.classList.toggle('is-active', isMonth);
        monthView.hidden = !isMonth;
      }
      if (weekView) {
        weekView.style.display = isMonth ? 'none' : '';
        weekView.classList.toggle('is-active', !isMonth);
        weekView.hidden = isMonth;
      }
      const monthButton = this._el('btn-month-view');
      const weekButton = this._el('btn-week-view');
      if (monthButton) {
        monthButton.classList.toggle('is-active', isMonth);
      }
      if (weekButton) {
        weekButton.classList.toggle('is-active', !isMonth);
      }
    }

    _update_period_label() {
      const label = this._el('period-label');
      if (!label) {
        return;
      }
      if (this.view_mode === 'week') {
        const start = this.anchor_date;
        const end = addDays(start, 6);
        const sameMonth = start.getMonth() === end.getMonth()
          && start.getFullYear() === end.getFullYear();
        const left = sameMonth
          ? `${start.getDate()}`
          : `${start.getDate()} ${MONTH_NAMES_SHORT[start.getMonth()]}`;
        label.textContent = `${left} – ${end.getDate()} `
          + `${MONTH_NAMES_SHORT[end.getMonth()]} ${end.getFullYear()}`;
      } else {
        label.textContent = `${MONTH_NAMES[this.anchor_date.getMonth()]} `
          + `${this.anchor_date.getFullYear()}`;
      }
    }

    _set_status(message) {
      const status = this._el('app-status');
      if (!status) {
        return;
      }
      status.textContent = message || '';
      status.classList.toggle('is-visible', Boolean(message));
    }

    /** Date used when the "New event" button is pressed. */
    _default_date() {
      const today = new Date();
      const todayDate = new Date(today.getFullYear(), today.getMonth(), today.getDate());
      if (this.view_mode === 'week') {
        const start = this.anchor_date;
        const end = addDays(start, 6);
        if (todayDate.getTime() >= start.getTime() && todayDate.getTime() <= end.getTime()) {
          return toDateString(todayDate);
        }
        return toDateString(start);
      }
      if (
        todayDate.getFullYear() === this.anchor_date.getFullYear()
        && todayDate.getMonth() === this.anchor_date.getMonth()
      ) {
        return toDateString(todayDate);
      }
      return toDateString(this.anchor_date);
    }

    /* -------------------------------------------------------------- */
    /* wiring                                                          */
    /* -------------------------------------------------------------- */

    _el(id) {
      if (!this._elements) {
        this._elements = {};
      }
      let element = this._elements[id];
      if (!element || !document.contains(element)) {
        element = document.getElementById(id);
        if (element) {
          this._elements[id] = element;
        }
      }
      return element || null;
    }

    _bind_events() {
      if (this._bound) {
        return;
      }
      this._bound = true;

      const prev = this._el('btn-prev');
      const next = this._el('btn-next');
      const today = this._el('btn-today');
      const monthButton = this._el('btn-month-view');
      const weekButton = this._el('btn-week-view');
      const newEvent = this._el('btn-new-event');

      if (prev) {
        prev.addEventListener('click', () => this.navigate('prev'));
      }
      if (next) {
        next.addEventListener('click', () => this.navigate('next'));
      }
      if (today) {
        today.addEventListener('click', () => this.go_to_today());
      }
      if (monthButton) {
        monthButton.addEventListener('click', () => {
          this.load_month(this.anchor_date.getFullYear(), this.anchor_date.getMonth() + 1);
        });
      }
      if (weekButton) {
        weekButton.addEventListener('click', () => {
          this.load_week(this._anchor_for_week());
        });
      }
      if (newEvent) {
        newEvent.addEventListener('click', () => {
          if (this.formDialog && typeof this.formDialog.open_create === 'function') {
            this.formDialog.open_create(this._default_date());
          }
        });
      }
    }

    /** Anchor used when switching from the month view to the week view. */
    _anchor_for_week() {
      const today = new Date();
      const todayDate = new Date(today.getFullYear(), today.getMonth(), today.getDate());
      if (
        todayDate.getFullYear() === this.anchor_date.getFullYear()
        && todayDate.getMonth() === this.anchor_date.getMonth()
      ) {
        return todayDate;
      }
      return this.anchor_date;
    }

    /**
     * Make sure the dialog triggers a reload of the visible period after a
     * successful save or delete when it has no callback configured yet.
     */
    _wire_dialog() {
      const dialog = this.formDialog;
      if (!dialog || typeof dialog !== 'object') {
        return;
      }
      const reload = () => this.reload();
      const names = ['onSaved', 'onDeleted', 'onChanged', 'onSave', 'onDelete', 'onChange'];
      names.forEach((name) => {
        if (dialog[name] === undefined || dialog[name] === null) {
          dialog[name] = reload;
        }
      });
      if (isObject(dialog.options)) {
        ['onSaved', 'onDeleted', 'onChanged'].forEach((name) => {
          if (dialog.options[name] === undefined || dialog.options[name] === null) {
            dialog.options[name] = reload;
          }
        });
      }
    }
  }

  window.CalendarPage = CalendarPage;
}());
