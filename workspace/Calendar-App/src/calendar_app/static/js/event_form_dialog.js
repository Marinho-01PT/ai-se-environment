(function () {
  'use strict';

  /**
   * EventFormDialog (REQ-001, REQ-002, REQ-003, REQ-004, REQ-005, REQ-009,
   * REQ-010, REQ-012, REQ-014).
   *
   * Create / edit / detail dialog for a single calendar event. The dialog
   * talks JSON to the local Flask backend under /api and never leaves the
   * loopback origin (NFR-004).
   *
   * open_edit(event) receives the event JSON that CalendarPage already
   * fetched through GET /api/events/<id>: it fills the form so the same
   * dialog serves both as the detail view (REQ-014) and as the edit form
   * (REQ-004). Recurring series edits and deletions ask for the occurrence
   * scope (REQ-012) and send "scope" plus "occurrence_date" to the backend.
   */

  var API_BASE = '/api';

  // Option values / labels that mean "this event does not repeat".
  var NO_RECURRENCE_VALUES = [
    '', '0', 'false', 'no', 'none', 'never', 'off', 'once',
    'does not repeat', 'do not repeat', 'no repeat', 'not repeat'
  ];

  // Option values / labels that mean "weekly" (the only supported rule).
  var WEEKLY_VALUES = ['weekly', 'week', 'every week', 'repeats weekly', 'w'];

  var COUNT_LIMIT_VALUES = ['count', 'occurrence', 'occurrences', 'number', 'times', 'after'];
  var UNTIL_LIMIT_VALUES = ['until', 'date', 'end', 'ends'];

  var DELETE_BUTTON_HIDDEN = 'none';

  /* ------------------------------------------------------------------ */
  /* small date helpers                                                  */
  /* ------------------------------------------------------------------ */

  function pad2(value) {
    return String(value).padStart(2, '0');
  }

  /** Normalise a Date object or an ISO-ish string to "YYYY-MM-DD". */
  function to_date_string(value) {
    if (!value) {
      return '';
    }
    if (value instanceof Date) {
      if (Number.isNaN(value.getTime())) {
        return '';
      }
      return value.getFullYear() + '-' + pad2(value.getMonth() + 1) + '-' + pad2(value.getDate());
    }
    var text = String(value);
    var match = text.match(/(\d{4})-(\d{2})-(\d{2})/);
    return match ? match[1] + '-' + match[2] + '-' + match[3] : '';
  }

  /** Normalise a Date object or an ISO-ish string to a datetime-local value. */
  function to_date_time_local(value) {
    if (!value) {
      return '';
    }
    if (value instanceof Date) {
      if (Number.isNaN(value.getTime())) {
        return '';
      }
      return to_date_string(value) + 'T' + pad2(value.getHours()) + ':' + pad2(value.getMinutes());
    }
    var text = String(value).trim();
    var full = text.match(/(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
    if (full) {
      return full[1] + '-' + full[2] + '-' + full[3] + 'T' + full[4] + ':' + full[5];
    }
    var dateOnly = to_date_string(text);
    return dateOnly ? dateOnly + 'T00:00' : '';
  }

  /** Turn a datetime-local value into the ISO 8601 string the API expects. */
  function normalise_date_time(value) {
    var text = String(value || '').trim();
    if (!text) {
      return '';
    }
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(text)) {
      return text + ':00';
    }
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/.test(text)) {
      return text;
    }
    if (/^\d{4}-\d{2}-\d{2}$/.test(text)) {
      return text + 'T00:00:00';
    }
    return text;
  }

  /** Return the day after "YYYY-MM-DD". */
  function next_day(date_string) {
    var parts = String(date_string || '').split('-');
    if (parts.length !== 3) {
      return date_string;
    }
    var year = parseInt(parts[0], 10);
    var month = parseInt(parts[1], 10);
    var day = parseInt(parts[2], 10);
    if (Number.isNaN(year) || Number.isNaN(month) || Number.isNaN(day)) {
      return date_string;
    }
    var date = new Date(year, month - 1, day + 1);
    return to_date_string(date);
  }

  function lower(value) {
    return String(value === undefined || value === null ? '' : value).toLowerCase().trim();
  }

  function matches(values, candidate) {
    var wanted = lower(candidate);
    for (var i = 0; i < values.length; i += 1) {
      if (values[i] === wanted) {
        return true;
      }
    }
    return false;
  }

  /* ------------------------------------------------------------------ */
  /* EventFormDialog                                                     */
  /* ------------------------------------------------------------------ */

  class EventFormDialog {
    /**
     * @param {Object} [options] Optional callbacks:
     *   on_saved / onSaved    - called with the saved event JSON after a save
     *   on_deleted / onDeleted - called with {id, scope, occurrence_date}
     */
    constructor(options) {
      var opts = options || {};

      this.is_open = false;
      this.editing_id = null;
      this.scope_choice = null;
      this.occurrence_date = null;

      this._event = null;
      this._busy = false;

      if (typeof opts.on_saved === 'function') {
        this.on_saved = opts.on_saved;
      }
      if (typeof opts.onSaved === 'function') {
        this.onSaved = opts.onSaved;
      }
      if (typeof opts.on_deleted === 'function') {
        this.on_deleted = opts.on_deleted;
      }
      if (typeof opts.onDeleted === 'function') {
        this.onDeleted = opts.onDeleted;
      }

      // Only ids declared by calendar_app/static/index.html are used.
      this._els = {
        dialog: document.getElementById('event-dialog'),
        dialogTitle: document.getElementById('dialog-title'),
        form: document.getElementById('event-form'),
        errors: document.getElementById('form-errors'),
        titleInput: document.getElementById('field-title'),
        allDay: document.getElementById('field-all-day'),
        allDayField: document.getElementById('allday-date-field'),
        date: document.getElementById('field-date'),
        timeFields: document.getElementById('time-fields'),
        start: document.getElementById('field-start'),
        end: document.getElementById('field-end'),
        recurrence: document.getElementById('field-recurrence'),
        recurrenceFields: document.getElementById('recurrence-fields'),
        recurrenceLimit: document.getElementById('field-recurrence-limit'),
        recurrenceUntil: document.getElementById('field-recurrence-until'),
        recurrenceCount: document.getElementById('field-recurrence-count'),
        description: document.getElementById('field-description'),
        deleteBtn: document.getElementById('btn-delete'),
        cancelBtn: document.getElementById('btn-cancel'),
        saveBtn: document.getElementById('btn-save')
      };

      this._bind_events();
      this.close();
    }

    /* ---------------------------------------------------------------- */
    /* public API                                                       */
    /* ---------------------------------------------------------------- */

    /**
     * Open an empty form for a new event (REQ-001, REQ-009, REQ-010).
     * @param {Date|string} default_date day that should be pre-selected.
     */
    open_create(default_date) {
      var dateString = to_date_string(default_date) || to_date_string(new Date());

      this.is_open = true;
      this.editing_id = null;
      this.scope_choice = null;
      this.occurrence_date = null;
      this._event = null;
      this._busy = false;

      this.show_errors([]);
      this._reset_form(dateString);

      if (this._els.dialogTitle) {
        this._els.dialogTitle.textContent = 'New event';
      }
      this._set_delete_visible(false);
      this._open_dialog();

      if (this._els.titleInput && typeof this._els.titleInput.focus === 'function') {
        this._els.titleInput.focus();
      }
    }

    /**
     * Open the dialog for an existing event. The JSON is the one CalendarPage
     * already fetched through GET /api/events/<id> (REQ-004, REQ-014).
     *
     * @param {Object} event event JSON: id, title, start, end, all_day,
     *                       description, recurrence, created_at
     * @param {Date|string} [occurrence_date] original date of the occurrence
     *                       the owner clicked (used for the "this occurrence
     *                       only" scope, REQ-012)
     */
    open_edit(event, occurrence_date) {
      if (!event || typeof event !== 'object') {
        this.open_create(new Date());
        return;
      }

      this._event = event;
      this.is_open = true;
      this._busy = false;
      this.scope_choice = null;
      this.editing_id = (event.id === undefined || event.id === null) ? null : event.id;
      this.occurrence_date =
        to_date_string(occurrence_date) ||
        to_date_string(event.occurrence_date) ||
        to_date_string(event.date) ||
        to_date_string(event.start) ||
        null;

      this.show_errors([]);
      this._fill_form(event);

      if (this._els.dialogTitle) {
        this._els.dialogTitle.textContent = 'Edit event';
      }
      this._set_delete_visible(this.editing_id !== null);
      this._open_dialog();
    }

    /**
     * Create or update the event described by the collected form data
     * (REQ-001, REQ-004, REQ-009, REQ-010, REQ-012).
     *
     * @param {Object} [data] payload; collected from the form when omitted.
     */
    async submit(data) {
      if (this._busy || !this.is_open) {
        return;
      }

      var payload = (data && typeof data === 'object') ? data : this._collect_form_data();
      var editing = this.editing_id !== null && this.editing_id !== undefined;

      this.show_errors([]);
      this._busy = true;
      this._set_busy(true);

      try {
        var response;
        if (!editing) {
          response = await this._request(API_BASE + '/events', 'POST', payload);
        } else {
          var body = Object.assign({ scope: 'series', occurrence_date: null }, payload);
          if (this._is_editing_series()) {
            // REQ-012: ask whether the edit covers one occurrence or the series.
            var scope = this.ask_scope('change');
            if (!scope) {
              return;
            }
            body.scope = scope;
            body.occurrence_date = scope === 'single' ? this._resolve_occurrence_date(payload) : null;
          }
          var url = API_BASE + '/events/' + encodeURIComponent(this.editing_id);
          response = await this._request(url, 'PUT', body);
        }

        var result = await this._read_response(response, 'Could not save the event');
        if (!result.ok) {
          // REQ-002, REQ-003, REQ-010: show the backend validation message.
          this.show_errors(result.messages);
          return;
        }

        var savedId = this.editing_id;
        var saved = result.payload;
        if (!saved || typeof saved !== 'object') {
          saved = { id: savedId };
        }
        this._finish('saved', saved);
      } catch (error) {
        console.error('[EventFormDialog] save failed', error);
        this.show_errors(['Could not reach the calendar server']);
      } finally {
        this._busy = false;
        this._set_busy(false);
      }
    }

    /**
     * Render the validation messages inside the dialog (REQ-002, REQ-003).
     * @param {string[]|string} messages
     */
    show_errors(messages) {
      var container = this._els.errors;
      if (!container) {
        return;
      }

      var list;
      if (Array.isArray(messages)) {
        list = messages.filter(function (item) {
          return item !== undefined && item !== null && String(item).trim() !== '';
        }).map(String);
      } else if (messages !== undefined && messages !== null && String(messages).trim() !== '') {
        list = [String(messages)];
      } else {
        list = [];
      }

      container.innerHTML = '';
      for (var i = 0; i < list.length; i += 1) {
        var paragraph = document.createElement('p');
        paragraph.className = 'error-message';
        paragraph.textContent = list[i];
        container.appendChild(paragraph);
      }

      this._set_visible(container, list.length > 0);
    }

    /**
     * Ask the owner to confirm a deletion (REQ-005).
     * @returns {boolean} true when the owner confirmed the deletion.
     */
    confirm_delete() {
      var title = '';
      if (this._els.titleInput) {
        title = String(this._els.titleInput.value || '').trim();
      }
      if (!title && this._event && this._event.title) {
        title = String(this._event.title);
      }
      var label = title ? '"' + title + '"' : 'this event';
      return window.confirm('Delete ' + label + '?\n\nThis cannot be undone.');
    }

    /**
     * Ask whether an edit or a deletion of a recurring event applies to a
     * single occurrence or to the whole series (REQ-012).
     *
     * @param {string} [action] "change" (default) or "delete".
     * @returns {string} "single" or "series"; also stored in scope_choice.
     */
    ask_scope(action) {
      var verb = action === 'delete' ? 'deletion' : 'change';
      var occurrence = this._resolve_occurrence_date(null);
      var lines = ['This event repeats weekly.', ''];
      if (occurrence) {
        lines.push('Selected occurrence: ' + occurrence, '');
      }
      lines.push(
        'Apply this ' + verb + ' to all occurrences?',
        '',
        'OK = all occurrences, Cancel = only this occurrence.'
      );

      var allOccurrences = window.confirm(lines.join('\n'));
      this.scope_choice = allOccurrences ? 'series' : 'single';
      return this.scope_choice;
    }

    /** Hide the dialog and forget the current editing state. */
    close() {
      this._set_visible(this._els.dialog, false);
      this.is_open = false;
      this.editing_id = null;
      this.scope_choice = null;
      this.occurrence_date = null;
      this._event = null;
      this._busy = false;
      this.show_errors([]);
      if (this._els.form && typeof this._els.form.reset === 'function') {
        this._els.form.reset();
      }
      this._set_busy(false);
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - wiring                                          */
    /* ---------------------------------------------------------------- */

    _bind_events() {
      var self = this;

      if (this._els.form) {
        this._els.form.addEventListener('submit', function (event) {
          event.preventDefault();
          self.submit(self._collect_form_data());
        });
      }

      if (this._els.cancelBtn) {
        this._els.cancelBtn.addEventListener('click', function () {
          self.close();
        });
      }

      if (this._els.deleteBtn) {
        this._els.deleteBtn.addEventListener('click', function () {
          self._handle_delete();
        });
      }

      if (this._els.allDay) {
        this._els.allDay.addEventListener('change', function () {
          self._sync_field_visibility();
        });
      }

      if (this._els.recurrence) {
        this._els.recurrence.addEventListener('change', function () {
          self._sync_field_visibility();
        });
      }

      if (this._els.recurrenceLimit) {
        this._els.recurrenceLimit.addEventListener('change', function () {
          self._sync_field_visibility();
        });
      }

      if (this._els.dialog) {
        this._els.dialog.addEventListener('mousedown', function (event) {
          if (event.target === self._els.dialog) {
            self.close();
          }
        });
      }

      document.addEventListener('keydown', function (event) {
        if (!self.is_open) {
          return;
        }
        if (event.key === 'Escape' || event.key === 'Esc') {
          event.preventDefault();
          self.close();
        }
      });
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - form state                                      */
    /* ---------------------------------------------------------------- */

    _open_dialog() {
      this.is_open = true;
      this._set_visible(this._els.dialog, true);
      if (this._els.dialog && this._els.dialog.classList) {
        this._els.dialog.classList.add('is-open');
      }
    }

    _set_visible(element, visible) {
      if (!element) {
        return;
      }
      element.hidden = !visible;
      if (element.style) {
        if (visible) {
          element.style.display = '';
        } else {
          element.style.display = 'none';
        }
      }
    }

    _set_delete_visible(visible) {
      var button = this._els.deleteBtn;
      if (!button) {
        return;
      }
      button.hidden = !visible;
      if (button.style) {
        if (visible) {
          button.style.display = '';
        } else {
          button.style.display = DELETE_BUTTON_HIDDEN;
        }
      }
    }

    _set_busy(busy) {
      var flag = !!busy;
      if (this._els.saveBtn) {
        this._els.saveBtn.disabled = flag;
      }
      if (this._els.deleteBtn) {
        this._els.deleteBtn.disabled = flag;
      }
      if (this._els.cancelBtn) {
        this._els.cancelBtn.disabled = flag;
      }
    }

    _reset_form(dateString) {
      var day = dateString || to_date_string(new Date());

      if (this._els.titleInput) {
        this._els.titleInput.value = '';
      }
      if (this._els.allDay) {
        this._els.allDay.checked = false;
      }
      if (this._els.date) {
        this._els.date.value = day;
      }
      if (this._els.start) {
        this._els.start.value = day + 'T09:00';
      }
      if (this._els.end) {
        this._els.end.value = day + 'T10:00';
      }
      if (this._els.description) {
        this._els.description.value = '';
      }
      this._set_select(this._els.recurrence, NO_RECURRENCE_VALUES);
      this._set_select(this._els.recurrenceLimit, UNTIL_LIMIT_VALUES);
      if (this._els.recurrenceUntil) {
        this._els.recurrenceUntil.value = '';
      }
      if (this._els.recurrenceCount) {
        this._els.recurrenceCount.value = '';
      }
      this._sync_field_visibility();
    }

    _fill_form(event) {
      var allDay = !!event.all_day;

      if (this._els.titleInput) {
        this._els.titleInput.value = event.title === undefined || event.title === null ? '' : String(event.title);
      }
      if (this._els.allDay) {
        this._els.allDay.checked = allDay;
      }
      if (this._els.date) {
        this._els.date.value = to_date_string(event.start);
      }
      if (this._els.start) {
        this._els.start.value = to_date_time_local(event.start);
      }
      if (this._els.end) {
        this._els.end.value = to_date_time_local(event.end);
      }
      if (this._els.description) {
        this._els.description.value =
          event.description === undefined || event.description === null ? '' : String(event.description);
      }

      var rule = event.recurrence || null;
      if (rule) {
        this._set_select(this._els.recurrence, WEEKLY_VALUES);
        var hasCount = rule.count !== undefined && rule.count !== null && String(rule.count) !== '';
        if (hasCount) {
          this._set_select(this._els.recurrenceLimit, COUNT_LIMIT_VALUES);
          if (this._els.recurrenceCount) {
            this._els.recurrenceCount.value = String(rule.count);
          }
          if (this._els.recurrenceUntil) {
            this._els.recurrenceUntil.value = '';
          }
        } else {
          this._set_select(this._els.recurrenceLimit, UNTIL_LIMIT_VALUES);
          if (this._els.recurrenceUntil) {
            this._els.recurrenceUntil.value = to_date_string(rule.until_date);
          }
          if (this._els.recurrenceCount) {
            this._els.recurrenceCount.value = '';
          }
        }
      } else {
        this._set_select(this._els.recurrence, NO_RECURRENCE_VALUES);
        this._set_select(this._els.recurrenceLimit, UNTIL_LIMIT_VALUES);
        if (this._els.recurrenceUntil) {
          this._els.recurrenceUntil.value = '';
        }
        if (this._els.recurrenceCount) {
          this._els.recurrenceCount.value = '';
        }
      }

      this._sync_field_visibility();
    }

    /**
     * Show the date field only for all-day events (REQ-009), show the
     * time fields only for timed events and show the recurrence limit
     * fields only for a weekly series (REQ-010).
     */
    _sync_field_visibility() {
      var allDay = !!(this._els.allDay && this._els.allDay.checked);
      this._set_visible(this._els.allDayField, allDay);
      this._set_visible(this._els.timeFields, !allDay);

      var recurring = this._recurrence_selected();
      this._set_visible(this._els.recurrenceFields, recurring);

      var limit = this._limit_mode();
      this._set_visible(this._els.recurrenceUntil, recurring && limit === 'until');
      this._set_visible(this._els.recurrenceCount, recurring && limit === 'count');
    }

    /** @returns {boolean} true when the recurrence select holds a rule. */
    _recurrence_selected() {
      var select = this._els.recurrence;
      if (!select) {
        return false;
      }
      var value = lower(select.value);
      if (value === '') {
        return false;
      }
      return !matches(NO_RECURRENCE_VALUES, value);
    }

    /** @returns {string} "until" or "count". */
    _limit_mode() {
      var select = this._els.recurrenceLimit;
      if (!select) {
        return 'until';
      }
      var value = lower(select.value);
      if (!value) {
        return 'until';
      }
      for (var i = 0; i < COUNT_LIMIT_VALUES.length; i += 1) {
        if (value.indexOf(COUNT_LIMIT_VALUES[i]) !== -1) {
          return 'count';
        }
      }
      return 'until';
    }

    /**
     * Select the option matching one of the candidate values or labels.
     * Keeps the dialog working regardless of the exact option values used
     * in index.html.
     */
    _set_select(select, candidates) {
      if (!select || !select.options || !select.options.length) {
        return;
      }
      var wanted = [];
      for (var i = 0; i < candidates.length; i += 1) {
        wanted.push(lower(candidates[i]));
      }

      var options = Array.prototype.slice.call(select.options);
      var j;
      for (j = 0; j < options.length; j += 1) {
        var value = lower(options[j].value);
        var text = lower(options[j].textContent);
        if (wanted.indexOf(value) !== -1 || wanted.indexOf(text) !== -1) {
          select.value = options[j].value;
          return;
        }
      }
      for (j = 0; j < options.length; j += 1) {
        var optionValue = lower(options[j].value);
        var optionText = lower(options[j].textContent);
        for (var k = 0; k < wanted.length; k += 1) {
          var needle = wanted[k];
          if (!needle) {
            continue;
          }
          if (optionValue.indexOf(needle) !== -1 || optionText.indexOf(needle) !== -1) {
            select.value = options[j].value;
            return;
          }
        }
      }
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - payload building                                */
    /* ---------------------------------------------------------------- */

    _collect_form_data() {
      var allDay = !!(this._els.allDay && this._els.allDay.checked);
      var data = {
        title: this._els.titleInput ? String(this._els.titleInput.value || '').trim() : '',
        all_day: allDay,
        description: this._els.description ? String(this._els.description.value || '').trim() : '',
        recurrence: this._collect_recurrence()
      };

      if (allDay) {
        // All-day events carry a date only; the backend normalises the times
        // to 00:00 of the chosen day until 00:00 of the following day.
        var day = this._els.date ? to_date_string(this._els.date.value) : '';
        if (!day) {
          day = to_date_string(new Date());
        }
        data.start = day + 'T00:00:00';
        data.end = next_day(day) + 'T00:00:00';
      } else {
        data.start = normalise_date_time(this._els.start ? this._els.start.value : '');
        data.end = normalise_date_time(this._els.end ? this._els.end.value : '');
      }

      return data;
    }

    _collect_recurrence() {
      if (!this._recurrence_selected()) {
        return null;
      }
      var rule = { frequency: 'weekly' };
      if (this._limit_mode() === 'count') {
        var raw = this._els.recurrenceCount ? this._els.recurrenceCount.value : '';
        var count = parseInt(raw, 10);
        if (!Number.isNaN(count)) {
          rule.count = count;
        }
      } else {
        var until = this._els.recurrenceUntil ? to_date_string(this._els.recurrenceUntil.value) : '';
        if (until) {
          rule.until_date = until;
        }
      }
      return rule;
    }

    /** @returns {boolean} true when the loaded event is a weekly series. */
    _is_editing_series() {
      if (this.editing_id === null || this.editing_id === undefined) {
        return false;
      }
      return !!(this._event && this._event.recurrence);
    }

    /** Original date of the occurrence that is being edited or deleted. */
    _resolve_occurrence_date(payload) {
      var candidates = [
        this.occurrence_date,
        this._event ? this._event.occurrence_date : null,
        this._event ? this._event.date : null,
        this._event ? this._event.start : null,
        payload ? payload.start : null
      ];
      for (var i = 0; i < candidates.length; i += 1) {
        var value = to_date_string(candidates[i]);
        if (value) {
          return value;
        }
      }
      return null;
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - HTTP                                            */
    /* ---------------------------------------------------------------- */

    async _request(url, method, body) {
      var options = {
        method: method,
        headers: { Accept: 'application/json' },
        cache: 'no-store'
      };
      if (body !== undefined && body !== null) {
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(body);
      }
      return fetch(url, options);
    }

    async _read_response(response, fallbackMessage) {
      var payload = null;
      if (response.status !== 204) {
        try {
          payload = await response.json();
        } catch (error) {
          payload = null;
        }
      }

      if (response.ok) {
        return { ok: true, payload: payload, messages: [] };
      }

      var messages = this._extract_messages(payload);
      if (!messages.length) {
        messages = [fallbackMessage + ' (HTTP ' + response.status + ')'];
      }
      return { ok: false, payload: null, messages: messages };
    }

    _extract_messages(payload) {
      var messages = [];
      if (!payload) {
        return messages;
      }

      if (Array.isArray(payload)) {
        for (var i = 0; i < payload.length; i += 1) {
          var item = payload[i];
          if (typeof item === 'string') {
            messages.push(item);
          } else if (item && typeof item.message === 'string') {
            messages.push(item.message);
          }
        }
      } else if (typeof payload === 'object') {
        if (Array.isArray(payload.errors)) {
          for (var j = 0; j < payload.errors.length; j += 1) {
            var entry = payload.errors[j];
            if (typeof entry === 'string') {
              messages.push(entry);
            } else if (entry && typeof entry.message === 'string') {
              messages.push(entry.message);
            }
          }
        }
        if (typeof payload.error === 'string') {
          messages.push(payload.error);
        } else if (payload.error && typeof payload.error.message === 'string') {
          messages.push(payload.error.message);
        }
        if (typeof payload.message === 'string') {
          messages.push(payload.message);
        }
        if (typeof payload.detail === 'string') {
          messages.push(payload.detail);
        }
      }

      var unique = [];
      for (var k = 0; k < messages.length; k += 1) {
        var text = String(messages[k] || '').trim();
        if (text && unique.indexOf(text) === -1) {
          unique.push(text);
        }
      }
      return unique;
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - deletion (REQ-005, REQ-012)                     */
    /* ---------------------------------------------------------------- */

    async _handle_delete() {
      if (this._busy) {
        return;
      }
      if (this.editing_id === null || this.editing_id === undefined) {
        return;
      }
      if (!this.confirm_delete()) {
        // REQ-005: the owner cancelled the prompt, the event stays untouched.
        return;
      }

      var scope = 'series';
      var occurrenceDate = null;
      if (this._is_editing_series()) {
        scope = this.ask_scope('delete');
        occurrenceDate = scope === 'single' ? this._resolve_occurrence_date(null) : null;
      }

      var params = new URLSearchParams();
      params.set('scope', scope);
      if (occurrenceDate) {
        params.set('occurrence_date', occurrenceDate);
      }
      var url = API_BASE + '/events/' + encodeURIComponent(this.editing_id) + '?' + params.toString();

      this.show_errors([]);
      this._busy = true;
      this._set_busy(true);

      try {
        var response = await this._request(url, 'DELETE', {
          scope: scope,
          occurrence_date: occurrenceDate
        });
        var result = await this._read_response(response, 'Could not delete the event');
        if (!result.ok) {
          this.show_errors(result.messages);
          return;
        }

        var deletedId = this.editing_id;
        this._finish('deleted', { id: deletedId, scope: scope, occurrence_date: occurrenceDate });
      } catch (error) {
        console.error('[EventFormDialog] delete failed', error);
        this.show_errors(['Could not reach the calendar server']);
      } finally {
        this._busy = false;
        this._set_busy(false);
      }
    }

    /* ---------------------------------------------------------------- */
    /* private helpers - callbacks                                       */
    /* ---------------------------------------------------------------- */

    _finish(kind, payload) {
      this.close();
      if (kind === 'deleted') {
        this._notify(['on_deleted', 'onDeleted'], payload);
      } else {
        this._notify(['on_saved', 'onSaved'], payload);
      }
    }

    _notify(names, payload) {
      for (var i = 0; i < names.length; i += 1) {
        var handler = this[names[i]];
        if (typeof handler === 'function') {
          try {
            handler(payload);
          } catch (error) {
            console.error('[EventFormDialog] callback failed', error);
          }
          return;
        }
      }
    }
  }

  window.EventFormDialog = EventFormDialog;
})();
