/*
 * OstschweizLive - browser single-page rider UI (FrontendApp).
 *
 * Implements REQ-021 (station picker), REQ-022 (live board updated in place),
 * REQ-023 (90 second data-stale indicator), REQ-024 (delay chart from
 * GET /stats/delays), REQ-025 (WebSocket reconnection with 1..30 s backoff) and
 * NFR-008 (no cookies, no persisted end-user data: every request is sent with
 * `credentials: "omit"` and the per-tab client id only lives in memory).
 *
 * The script is a classic (non-module) script and publishes its class on
 * `window.FrontendApp`; the bootstrap at the bottom creates `window.frontendApp`.
 */
(function () {
  'use strict';

  /** No WebSocket message for this long => board is considered stale (REQ-023). */
  const STALE_THRESHOLD_MS = 90 * 1000;
  /** How often the stale indicator is re-evaluated while nothing arrives. */
  const STALE_CHECK_INTERVAL_MS = 1000;
  /** Reconnection backoff: 1 s, 2 s, 4 s, 8 s, 16 s, 30 s, 30 s ... (REQ-025). */
  const RECONNECT_INITIAL_MS = 1000;
  const RECONNECT_MAX_MS = 30000;
  /** The board shows the next 30 upcoming departures (REQ-014 / REQ-022). */
  const BOARD_LIMIT = 30;
  /** Delay chart window in hours (REQ-024). */
  const STATS_HOURS = 24;
  /** Station preselected on first load (REQ-021). */
  const DEFAULT_STATION_ID = 'gss';
  /** Application close code used by the API for unknown stations (REQ-019). */
  const WS_CLOSE_UNKNOWN_STATION = 4404;

  /**
   * Base URL of the JSON API. Same origin by default; a deployment that serves
   * the SPA from another host may set `window.OSTSCHWEIZLIVE_API_BASE`.
   *
   * @returns {string} Base URL without a trailing slash (may be empty).
   */
  function apiBase() {
    const configured = typeof window !== 'undefined' ? window.OSTSCHWEIZLIVE_API_BASE : '';
    if (typeof configured === 'string' && configured.trim() !== '') {
      return configured.trim().replace(/\/+$/, '');
    }
    return '';
  }

  /**
   * FrontendApp runs the rider UI: station picker, live departure board,
   * data-stale indicator, delay chart and the reconnecting WebSocket.
   */
  class FrontendApp {
    /**
     * @param {Object} [options] Optional overrides (unused today, kept for tests).
     */
    constructor(options) {
      const opts = options || {};
      this.options = opts;

      /* ---------------------------------------------------------------- state */
      this.started_at = Date.now();
      this.stations = [];
      this.selected_station_id = null;
      this.selected_station_name = '';
      this.departures = [];
      this.board = null;
      this.board_is_stale = false;
      this.last_success_at = null;
      this.last_message_at = 0;
      this.board_loaded_at = 0;
      this.connection_lost = false;
      this.connection_status = 'connecting';
      this.socket = null;
      this.socket_station_id = null;
      this.reconnect_attempt = 0;
      this.reconnect_timer = null;
      this.stale_timer = null;
      this.initialised = false;
      // In-memory only, never persisted and never sent to the backend (NFR-008).
      this.client_id = 'client-' + Math.random().toString(36).slice(2, 10);

      /* ------------------------------------------------------------- elements */
      this.picker_element = document.getElementById('station-picker');
      this.stale_element = document.getElementById('stale-indicator');
      this.board_title_element = document.getElementById('board-title');
      this.station_name_element = document.getElementById('board-station-name');
      this.last_success_element = document.getElementById('board-last-success');
      this.board_element = document.getElementById('departure-board');
      this.list_element = document.getElementById('departure-list');
      this.empty_element = document.getElementById('board-empty');
      this.chart_title_element = document.getElementById('chart-title');
      this.chart_element = document.getElementById('delay-chart');
      this.chart_empty_element = document.getElementById('chart-empty');
      this.connection_status_element = document.getElementById('connection-status');
    }

    /* ==================================================================== */
    /* Bootstrap                                                            */
    /* ==================================================================== */

    /**
     * Wires the DOM listeners, starts the stale watchdog and loads the stations.
     *
     * @returns {void}
     */
    init() {
      if (this.initialised) {
        return;
      }
      this.initialised = true;

      if (this.picker_element) {
        this.picker_element.addEventListener('change', (event) => {
          const target = event && event.target ? event.target : this.picker_element;
          const station_id = target && target.value ? String(target.value) : '';
          if (station_id) {
            this.select_station(station_id);
          }
        });
      }

      if (this.board_title_element) {
        this.board_title_element.textContent = 'Departures';
      }
      if (this.chart_title_element) {
        this.chart_title_element.textContent = 'Average delay per hour (last 24 h)';
      }

      this.update_stale_indicator();

      // Watchdog: re-evaluates the 90 second staleness rule every second (REQ-023).
      this.stale_timer = window.setInterval(
        () => this.update_stale_indicator(),
        STALE_CHECK_INTERVAL_MS
      );

      this.load_stations();
    }

    /* ==================================================================== */
    /* Stations (REQ-021)                                                   */
    /* ==================================================================== */

    /**
     * Loads the configured stations from GET /stations and preselects 'gss'
     * (falling back to the first configured station).
     *
     * @returns {Promise<void>}
     */
    async load_stations() {
      try {
        const data = await this._fetch_json('/stations');
        const stations = Array.isArray(data)
          ? data
          : (data && Array.isArray(data.stations) ? data.stations : []);
        this.stations = stations.filter(
          (station) => station && typeof station.id === 'string' && station.id !== ''
        );
        this._render_station_picker();

        if (this.stations.length === 0) {
          this._set_empty_message('No stations configured');
          return;
        }
        const preferred =
          this.stations.find((station) => station.id === DEFAULT_STATION_ID) || this.stations[0];
        await this.select_station(preferred.id);
      } catch (error) {
        this._set_empty_message('Unable to load stations');
      }
    }

    /**
     * Selects exactly one station, reloads its board and chart and (re)opens the
     * WebSocket for it.
     *
     * @param {string} station_id Internal station id.
     * @returns {Promise<void>}
     */
    async select_station(station_id) {
      if (!station_id) {
        return;
      }
      const station = this.stations.find((candidate) => candidate.id === station_id);

      this.selected_station_id = station_id;
      this.selected_station_name = station ? (station.name || station.id) : station_id;
      this.departures = [];
      this.board = null;
      this.board_is_stale = false;
      this.last_success_at = null;
      this.last_message_at = 0;
      this.board_loaded_at = Date.now();
      this.connection_lost = false;
      this.reconnect_attempt = 0;
      this._cancel_reconnect();

      if (this.picker_element && this.picker_element.value !== station_id) {
        this.picker_element.value = station_id;
      }
      this.departures = [];
      this._render_rows();
      this._set_header();

      this.connect_websocket(station_id);

      await this.load_board(station_id);
      await this.load_chart(station_id);
    }

    /**
     * Loads the upcoming board of a station from the REST read model.
     *
     * @param {string} station_id Internal station id.
     * @returns {Promise<void>}
     */
    async load_board(station_id) {
      try {
        const board = await this._fetch_json(
          `/stations/${encodeURIComponent(station_id)}/departures`
        );
        if (this.selected_station_id !== station_id) {
          return;
        }
        this.board_loaded_at = Date.now();
        this.render_board(board);
      } catch (error) {
        if (this.selected_station_id !== station_id) {
          return;
        }
        if (error && error.status === 404) {
          this.board_is_stale = false;
          this._set_empty_message('Unknown station');
        } else {
          this._set_empty_message('Unable to load departures');
        }
        this.update_stale_indicator();
      }
    }

    /**
     * Loads the hourly delay statistics of the selected station (REQ-024).
     *
     * @param {string} station_id Internal station id.
     * @returns {Promise<void>}
     */
    async load_chart(station_id) {
      try {
        const stats = await this._fetch_json(
          `/stats/delays?station=${encodeURIComponent(station_id)}&hours=${STATS_HOURS}`
        );
        if (this.selected_station_id !== station_id) {
          return;
        }
        this.render_chart(stats);
      } catch (error) {
        if (this.selected_station_id !== station_id) {
          return;
        }
        this.render_chart([]);
      }
    }

    /* ==================================================================== */
    /* Board rendering (REQ-022)                                            */
    /* ==================================================================== */

    /**
     * Renders a board payload (REST response or WebSocket snapshot) in place.
     *
     * @param {Object} board Board payload with `departures`, `is_stale`,
     *   `last_success_at` and optionally `station_name`.
     * @returns {void}
     */
    render_board(board) {
      const payload = board && typeof board === 'object' ? board : {};
      this.board = payload;

      if (typeof payload.station_name === 'string' && payload.station_name !== '') {
        this.selected_station_name = payload.station_name;
      }
      if (typeof payload.is_stale === 'boolean') {
        this.board_is_stale = payload.is_stale;
      }
      if (typeof payload.last_success_at === 'string') {
        this.last_success_at = payload.last_success_at;
      }

      let departures = [];
      if (Array.isArray(payload.departures)) {
        departures = payload.departures.slice();
      } else if (Array.isArray(payload.items)) {
        departures = payload.items.slice();
      } else if (Array.isArray(payload)) {
        departures = payload.slice();
      }

      this._sort_departures(departures);
      this.departures = departures.slice(0, BOARD_LIMIT);

      this._set_header();
      this._render_rows();
      this.update_stale_indicator();
    }

    /**
     * Re-renders all board rows sorted ascending by planned departure time.
     *
     * @returns {void}
     */
    _render_rows() {
      const list = this.list_element;
      if (list) {
        while (list.firstChild) {
          list.removeChild(list.firstChild);
        }
        for (const departure of this.departures) {
          list.appendChild(this._build_row(departure));
        }
      }

      const empty = this.departures.length === 0;
      if (this.empty_element) {
        if (empty && !this.empty_element.textContent) {
          this.empty_element.textContent = 'No upcoming departures';
        }
        // `hidden` is used as well because index.html ships the element hidden
        // and the stylesheet enforces [hidden] { display: none !important }.
        this.empty_element.hidden = !empty;
        this.empty_element.style.display = empty ? 'block' : 'none';
      }
      if (this.board_element) {
        this.board_element.style.display = empty ? 'none' : '';
      }
    }

    /**
     * Builds one departure table row.
     *
     * @param {Object} departure Normalized departure.
     * @returns {HTMLTableRowElement} The row.
     */
    _build_row(departure) {
      const item = departure && typeof departure === 'object' ? departure : {};
      const delay = item.delay_seconds === undefined ? null : item.delay_seconds;

      const row = document.createElement('tr');
      row.className = 'departure-row';
      row.setAttribute(
        'data-departure-id',
        typeof item.departure_id === 'string' ? item.departure_id : ''
      );
      row.setAttribute('data-line', item.line === undefined || item.line === null ? '' : String(item.line));
      row.setAttribute(
        'data-delay-seconds',
        delay === null || delay === undefined ? '' : String(delay)
      );
      if (item.cancelled) {
        row.classList.add('cancelled');
      }

      row.appendChild(this._build_cell('line', item.line === undefined || item.line === null ? '—' : String(item.line)));
      row.appendChild(
        this._build_cell(
          'destination',
          item.destination === undefined || item.destination === null || item.destination === ''
            ? '—'
            : String(item.destination)
        )
      );
      row.appendChild(this._build_cell('planned', this._format_time(item.planned_departure)));
      row.appendChild(this._build_cell('expected', this._format_time(item.expected_departure)));
      row.appendChild(this._build_cell('delay', this._format_delay(delay)));
      row.appendChild(this._build_cell('status', item.cancelled ? 'Cancelled' : ''));

      return row;
    }

    /**
     * Builds a single table cell.
     *
     * @param {string} name Column suffix, used as `col-<name>` class.
     * @param {string} text Cell text.
     * @returns {HTMLTableCellElement} The cell.
     */
    _build_cell(name, text) {
      const cell = document.createElement('td');
      cell.className = 'col-' + name;
      cell.textContent = text === null || text === undefined ? '' : String(text);
      return cell;
    }

    /**
     * Updates the board header (station name and last successful poll).
     *
     * @returns {void}
     */
    _set_header() {
      if (this.station_name_element) {
        this.station_name_element.textContent = this.selected_station_name || '';
      }
      if (this.last_success_element) {
        this.last_success_element.textContent = this.last_success_at
          ? 'Updated ' + this._format_time(this.last_success_at, true) + ' UTC'
          : '';
      }
    }

    /* ==================================================================== */
    /* Delay chart (REQ-024)                                                */
    /* ==================================================================== */

    /**
     * Renders one bar per statistics entry, or 'No delay data yet' when empty.
     *
     * @param {Array<Object>|Object} stats Statistics payload.
     * @returns {void}
     */
    render_chart(stats) {
      const entries = Array.isArray(stats)
        ? stats
        : (stats && Array.isArray(stats.stats) ? stats.stats : []);

      const chart = this.chart_element;
      if (chart) {
        while (chart.firstChild) {
          chart.removeChild(chart.firstChild);
        }
        chart.style.display = 'flex';
        chart.style.alignItems = 'flex-end';
        chart.style.gap = '2px';
      }

      if (entries.length === 0) {
        if (this.chart_empty_element) {
          this.chart_empty_element.textContent = 'No delay data yet';
          this.chart_empty_element.hidden = false;
          this.chart_empty_element.style.display = 'block';
        }
        return;
      }
      if (this.chart_empty_element) {
        this.chart_empty_element.textContent = '';
        this.chart_empty_element.hidden = true;
        this.chart_empty_element.style.display = 'none';
      }
      if (!chart) {
        return;
      }

      const values = entries.map((entry) => {
        const value = Number(entry && entry.avg_delay_seconds);
        return Number.isFinite(value) ? value : 0;
      });
      const max = Math.max.apply(null, [1].concat(values.map((value) => Math.abs(value))));

      entries.forEach((entry, index) => {
        chart.appendChild(this._build_chart_bar(entry, values[index], max));
      });
    }

    /**
     * Builds one chart column (value label, bar, hour label).
     *
     * @param {Object} entry Statistics entry.
     * @param {number} value Average delay of the entry.
     * @param {number} max Largest absolute value in the series.
     * @returns {HTMLDivElement} The column element.
     */
    _build_chart_bar(entry, value, max) {
      const item = entry && typeof entry === 'object' ? entry : {};
      const hour = this._format_hour(item.hour_start);
      const samples = item.sample_count === undefined || item.sample_count === null
        ? 0
        : Number(item.sample_count);
      const rounded = Math.round(value);

      const column = document.createElement('div');
      column.className = 'chart-bar-column';
      column.style.display = 'flex';
      column.style.flexDirection = 'column';
      column.style.justifyContent = 'flex-end';
      column.style.alignItems = 'center';
      column.style.flex = '1 1 0';
      column.style.minWidth = '0';
      column.style.height = '140px';

      const value_label = document.createElement('span');
      value_label.className = 'chart-bar-value';
      value_label.textContent = String(rounded);
      value_label.style.fontSize = '10px';

      const bar = document.createElement('div');
      bar.className = 'chart-bar';
      bar.setAttribute('data-value', String(value));
      bar.setAttribute('data-hour', item.hour_start ? String(item.hour_start) : '');
      bar.setAttribute('data-line', item.line ? String(item.line) : '');
      bar.setAttribute('data-sample-count', String(samples));
      const ratio = max > 0 ? Math.abs(value) / max : 0;
      bar.style.height = String(Math.max(2, Math.round(ratio * 100))) + 'px';
      bar.style.width = '100%';
      bar.style.background = '#3b82f6';
      bar.title = hour + ' — ' + rounded + ' s (n=' + samples + ')';

      const hour_label = document.createElement('span');
      hour_label.className = 'chart-bar-label';
      hour_label.textContent = hour;
      hour_label.style.fontSize = '9px';

      column.appendChild(value_label);
      column.appendChild(bar);
      column.appendChild(hour_label);
      return column;
    }

    /* ==================================================================== */
    /* WebSocket (REQ-017, REQ-018, REQ-019, REQ-025)                        */
    /* ==================================================================== */

    /**
     * Opens the WebSocket for a station, replacing any previous connection.
     *
     * @param {string} station_id Internal station id.
     * @returns {void}
     */
    connect_websocket(station_id) {
      if (!station_id) {
        return;
      }
      this._close_socket();

      let socket;
      try {
        socket = new WebSocket(this._websocket_url(station_id));
      } catch (error) {
        this.socket = null;
        this.on_ws_close(1006);
        return;
      }

      this.socket = socket;
      this.socket_station_id = station_id;
      this.connection_status = 'connecting';
      this._render_connection_status();

      socket.addEventListener('open', () => {
        if (this.socket !== socket) {
          return;
        }
        this.reconnect_attempt = 0;
        this.connection_lost = false;
        this.connection_status = 'live';
        this.update_stale_indicator();
      });

      socket.addEventListener('message', (event) => {
        if (this.socket !== socket) {
          return;
        }
        const data = event ? event.data : null;
        if (typeof data === 'string') {
          this.on_ws_message(data);
          return;
        }
        if (data && typeof data.text === 'function') {
          data
            .text()
            .then((text) => {
              if (this.socket === socket) {
                this.on_ws_message(text);
              }
            })
            .catch(() => undefined);
        }
      });

      socket.addEventListener('error', () => {
        // The close event that follows performs the reconnect bookkeeping.
      });

      socket.addEventListener('close', (event) => {
        if (this.socket !== socket) {
          return;
        }
        this.socket = null;
        this.on_ws_close(event && typeof event.code === 'number' ? event.code : 1006);
      });
    }

    /**
     * Handles one WebSocket message: 'snapshot' replaces the board, 'update'
     * merges a single departure and re-renders in place (REQ-017, REQ-018).
     *
     * @param {string|Object} message Raw or parsed message.
     * @returns {boolean} True when the message was understood.
     */
    on_ws_message(message) {
      let payload = message;
      if (typeof payload === 'string') {
        try {
          payload = JSON.parse(payload);
        } catch (error) {
          return false;
        }
      }
      if (!payload || typeof payload !== 'object') {
        return false;
      }

      this.last_message_at = Date.now();
      const type = typeof payload.type === 'string' ? payload.type : '';
      let handled = false;

      if (type === 'snapshot' || Array.isArray(payload.departures)) {
        const board = payload.board && typeof payload.board === 'object' ? payload.board : payload;
        this.render_board(board);
        handled = true;
      } else if (type === 'update' || type === '' || type === 'departure') {
        const departure = this._pick_departure(payload);
        if (departure) {
          this.board_is_stale = false;
          this._apply_update(departure);
          handled = true;
        }
      }

      this.update_stale_indicator();
      return handled;
    }

    /**
     * Handles a closed WebSocket: unknown stations are not retried (REQ-019),
     * every other close schedules a backoff reconnect (REQ-025).
     *
     * @param {number} code WebSocket close code.
     * @returns {void}
     */
    on_ws_close(code) {
      this.socket = null;
      this.socket_station_id = null;

      if (code === WS_CLOSE_UNKNOWN_STATION) {
        this.connection_status = 'unknown station';
        this.connection_lost = true;
        this._set_empty_message('Unknown station');
        this.update_stale_indicator();
        return;
      }

      this.connection_lost = true;
      this.connection_status = 'reconnecting';
      this.update_stale_indicator();
      this.reconnect();
    }

    /**
     * Schedules the next connection attempt with exponential backoff between
     * 1 and 30 seconds (REQ-025).
     *
     * @returns {number|undefined} The delay in milliseconds, if scheduled.
     */
    reconnect() {
      if (this.reconnect_timer !== null) {
        return undefined;
      }
      if (!this.selected_station_id) {
        return undefined;
      }
      this.reconnect_attempt += 1;
      const delay = Math.min(
        RECONNECT_INITIAL_MS * Math.pow(2, this.reconnect_attempt - 1),
        RECONNECT_MAX_MS
      );
      this.connection_status = 'reconnecting';
      this._render_connection_status();

      this.reconnect_timer = window.setTimeout(() => {
        this.reconnect_timer = null;
        if (!this.selected_station_id) {
          return;
        }
        this.connect_websocket(this.selected_station_id);
      }, delay);

      return delay;
    }

    /**
     * Merges a single live departure into the board and re-renders it.
     *
     * @param {Object} departure Partial departure payload.
     * @returns {void}
     */
    _apply_update(departure) {
      if (!departure || typeof departure.departure_id !== 'string') {
        return;
      }
      const index = this.departures.findIndex(
        (candidate) => candidate && candidate.departure_id === departure.departure_id
      );
      if (index >= 0) {
        this.departures[index] = Object.assign({}, this.departures[index], departure);
      } else {
        this.departures.push(
          Object.assign({ station_id: this.selected_station_id }, departure)
        );
      }
      this._sort_departures(this.departures);
      if (this.departures.length > BOARD_LIMIT) {
        this.departures = this.departures.slice(0, BOARD_LIMIT);
      }
      this._render_rows();
    }

    /**
     * Extracts the departure object of an update message, tolerating flat and
     * nested payload shapes.
     *
     * @param {Object} payload Parsed message.
     * @returns {Object|null} The departure or null.
     */
    _pick_departure(payload) {
      if (!payload || typeof payload !== 'object') {
        return null;
      }
      if (payload.departure && typeof payload.departure === 'object') {
        return payload.departure;
      }
      if (payload.data && typeof payload.data === 'object' && payload.data.departure_id) {
        return payload.data;
      }
      if (payload.payload && typeof payload.payload === 'object' && payload.payload.departure_id) {
        return payload.payload;
      }
      if (typeof payload.departure_id === 'string') {
        return payload;
      }
      return null;
    }

    /**
     * Closes the current socket without triggering a reconnect.
     *
     * @returns {void}
     */
    _close_socket() {
      const socket = this.socket;
      this.socket = null;
      this.socket_station_id = null;
      if (!socket) {
        return;
      }
      try {
        socket.close();
      } catch (error) {
        // Ignore: the connection is already gone.
      }
    }

    /**
     * Cancels a pending reconnect timer.
     *
     * @returns {void}
     */
    _cancel_reconnect() {
      if (this.reconnect_timer !== null) {
        window.clearTimeout(this.reconnect_timer);
        this.reconnect_timer = null;
      }
    }

    /**
     * Builds the WebSocket URL for a station, honouring an optional API base.
     *
     * @param {string} station_id Internal station id.
     * @returns {string} Absolute ws:// or wss:// URL.
     */
    _websocket_url(station_id) {
      const path = '/ws/stations/' + encodeURIComponent(station_id);
      const base = apiBase();
      if (base) {
        try {
          const url = new URL(base, window.location.href);
          const protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
          return protocol + '//' + url.host + path;
        } catch (error) {
          // Fall through to the same-origin URL.
        }
      }
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      return protocol + '//' + window.location.host + path;
    }

    /* ==================================================================== */
    /* Stale indicator (REQ-023, REQ-025)                                   */
    /* ==================================================================== */

    /**
     * Shows 'data stale' when the connection is down, the API reported a stale
     * board, or no WebSocket message arrived for more than 90 seconds; hides it
     * again otherwise.
     *
     * @returns {boolean} True when the indicator is visible.
     */
    update_stale_indicator() {
      const stale = this._is_stale();
      if (this.stale_element) {
        if (this.stale_element.textContent.trim().toLowerCase() !== 'data stale') {
          this.stale_element.textContent = 'data stale';
        }
        // index.html ships the banner with the `hidden` attribute and the
        // stylesheet enforces [hidden] { display: none !important }, so the
        // property (not only the inline style) has to be toggled (REQ-023).
        this.stale_element.hidden = !stale;
        this.stale_element.style.display = stale ? 'block' : 'none';
        this.stale_element.classList.toggle('is-visible', stale);
        this.stale_element.setAttribute('data-stale', stale ? 'true' : 'false');
      }
      this._render_connection_status();
      return stale;
    }

    /**
     * Evaluates the staleness rule.
     *
     * @returns {boolean} True when the board must be considered stale.
     */
    _is_stale() {
      if (this.connection_lost) {
        return true;
      }
      if (this.board_is_stale) {
        return true;
      }
      const reference = this.last_message_at || this.board_loaded_at || this.started_at;
      return Date.now() - reference > STALE_THRESHOLD_MS;
    }

    /**
     * Renders the connection status label.
     *
     * @returns {void}
     */
    _render_connection_status() {
      if (!this.connection_status_element) {
        return;
      }
      this.connection_status_element.textContent = this.connection_status || 'connecting';
      this.connection_status_element.setAttribute(
        'data-state',
        this.connection_status || 'connecting'
      );
    }

    /* ==================================================================== */
    /* Helpers                                                              */
    /* ==================================================================== */

    /**
     * Fetches JSON from the API without sending or storing any credentials
     * (NFR-008).
     *
     * @param {string} path Absolute API path, e.g. '/stations'.
     * @returns {Promise<any>} Parsed JSON body.
     */
    async _fetch_json(path) {
      const response = await fetch(apiBase() + path, {
        method: 'GET',
        credentials: 'omit',
        cache: 'no-store',
        headers: { Accept: 'application/json' }
      });
      if (!response.ok) {
        const error = new Error('GET ' + path + ' failed with status ' + response.status);
        error.status = response.status;
        throw error;
      }
      return response.json();
    }

    /**
     * Fills the station picker from the configured stations (REQ-021).
     *
     * @returns {void}
     */
    _render_station_picker() {
      const picker = this.picker_element;
      if (!picker) {
        return;
      }
      while (picker.firstChild) {
        picker.removeChild(picker.firstChild);
      }
      for (const station of this.stations) {
        const option = document.createElement('option');
        option.value = station.id;
        option.textContent = station.name || station.id;
        picker.appendChild(option);
      }
    }

    /**
     * Empties the board and shows a message instead.
     *
     * @param {string} message Message for the board-empty element.
     * @returns {void}
     */
    _set_empty_message(message) {
      this.departures = [];
      if (this.list_element) {
        while (this.list_element.firstChild) {
          this.list_element.removeChild(this.list_element.firstChild);
        }
      }
      if (this.board_element) {
        this.board_element.style.display = 'none';
      }
      if (this.empty_element) {
        this.empty_element.textContent = message;
        this.empty_element.hidden = false;
        this.empty_element.style.display = 'block';
      }
    }

    /**
     * Sorts departures ascending by planned departure time (REQ-022).
     *
     * @param {Array<Object>} departures Departures to sort in place.
     * @returns {Array<Object>} The same array.
     */
    _sort_departures(departures) {
      departures.sort(
        (left, right) =>
          this._timestamp(left && left.planned_departure) -
          this._timestamp(right && right.planned_departure)
      );
      return departures;
    }

    /**
     * Parses an ISO-8601 timestamp into milliseconds, sorting invalid values last.
     *
     * @param {string|null|undefined} value ISO timestamp.
     * @returns {number} Epoch milliseconds or Number.MAX_SAFE_INTEGER.
     */
    _timestamp(value) {
      if (!value) {
        return Number.MAX_SAFE_INTEGER;
      }
      const parsed = Date.parse(value);
      return Number.isNaN(parsed) ? Number.MAX_SAFE_INTEGER : parsed;
    }

    /**
     * Formats an ISO-8601 timestamp as local HH:MM (or HH:MM:SS).
     *
     * @param {string|null|undefined} value ISO timestamp.
     * @param {boolean} [with_seconds] Include seconds.
     * @returns {string} Formatted time or an em dash.
     */
    _format_time(value, with_seconds) {
      if (!value) {
        return '—';
      }
      const date = value instanceof Date ? value : new Date(value);
      const millis = date.getTime();
      if (Number.isNaN(millis)) {
        return '—';
      }
      const hours = String(date.getHours()).padStart(2, '0');
      const minutes = String(date.getMinutes()).padStart(2, '0');
      if (with_seconds) {
        const seconds = String(date.getSeconds()).padStart(2, '0');
        return hours + ':' + minutes + ':' + seconds;
      }
      return hours + ':' + minutes;
    }

    /**
     * Formats an hour bucket start as HH:00.
     *
     * @param {string|null|undefined} hour_start ISO timestamp of the bucket.
     * @returns {string} Formatted hour label.
     */
    _format_hour(hour_start) {
      if (!hour_start) {
        return '--:--';
      }
      const date = new Date(hour_start);
      if (Number.isNaN(date.getTime())) {
        return '--:--';
      }
      return String(date.getHours()).padStart(2, '0') + ':00';
    }

    /**
     * Formats a delay in seconds for display (REQ-004): null delays render as an
     * em dash, sub-minute values as 'N s' and longer values as '+N min'.
     *
     * @param {number|null|undefined} delay_seconds Delay in seconds.
     * @returns {string} Display text.
     */
    _format_delay(delay_seconds) {
      if (delay_seconds === null || delay_seconds === undefined || delay_seconds === '') {
        return '—';
      }
      const seconds = Number(delay_seconds);
      if (!Number.isFinite(seconds)) {
        return '—';
      }
      if (Math.abs(seconds) < 60) {
        return String(Math.round(seconds)) + ' s';
      }
      const minutes = Math.round(seconds / 60);
      return minutes > 0 ? '+' + minutes + ' min' : String(minutes) + ' min';
    }
  }

  window.FrontendApp = FrontendApp;

  /**
   * Creates and initialises the singleton application instance.
   *
   * @returns {FrontendApp} The running app.
   */
  function bootstrap() {
    if (window.frontendApp instanceof FrontendApp) {
      return window.frontendApp;
    }
    const app = new FrontendApp({});
    window.frontendApp = app;
    app.init();
    return app;
  }

  window.bootstrapFrontend = bootstrap;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootstrap);
  } else {
    bootstrap();
  }
})();
