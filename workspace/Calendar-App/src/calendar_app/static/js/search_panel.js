(function () {
  "use strict";

  /**
   * Search panel for title search (REQ-013, NFR-002).
   *
   * The panel listens to the search input, debounces the query so a burst of
   * keystrokes results in a single request, calls GET /api/search, and renders
   * every match with its date and time. When the API returns no matches it
   * shows the exact "No events found" message.
   */
  class SearchPanel {
    constructor(options = {}) {
      let opts = options || {};
      if (typeof opts === "function") {
        opts = { onSelect: opts };
      }

      this.input = SearchPanel._resolveElement(opts.input, "search-input");
      this.clearButton = SearchPanel._resolveElement(opts.clearButton, "search-clear");
      this.resultsList = SearchPanel._resolveElement(opts.resultsList, "search-results");
      this.emptyMessage = SearchPanel._resolveElement(opts.emptyMessage, "search-empty");
      this.onSelect =
        typeof opts.onSelect === "function"
          ? opts.onSelect
          : typeof opts.onSelectEvent === "function"
            ? opts.onSelectEvent
            : null;
      this.apiBase = typeof opts.apiBase === "string" ? opts.apiBase.replace(/\/+$/, "") : "";
      this.debounceMs = Number.isFinite(opts.debounceMs) ? opts.debounceMs : 200;

      this.query = "";
      this._debounceTimer = null;
      this._abortController = null;
      this._requestToken = 0;

      this._bindEvents();

      if (this.input && this.input.value.trim() !== "") {
        this.query = this.input.value;
        this.search(this.input.value);
      }
    }

    static _resolveElement(value, fallbackId) {
      if (value && typeof value === "object" && typeof value.addEventListener === "function") {
        return value;
      }
      if (typeof value === "string" && value.length > 0) {
        return document.getElementById(value);
      }
      return document.getElementById(fallbackId);
    }

    _bindEvents() {
      if (this.input) {
        this.input.addEventListener("input", () => this._onQueryChanged());
        this.input.addEventListener("keydown", (event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            this._flushSearch();
          }
        });
      }

      if (this.clearButton) {
        this.clearButton.addEventListener("click", () => this.clear());
      }
    }

    _onQueryChanged() {
      const value = this.input ? this.input.value : "";
      this.query = value;

      if (this._debounceTimer !== null) {
        clearTimeout(this._debounceTimer);
        this._debounceTimer = null;
      }

      if (value.trim() === "") {
        this._cancelPendingRequest();
        this._clearResults();
        return;
      }

      // Debounce repeated keystrokes into one backend request (NFR-002).
      this._debounceTimer = setTimeout(() => {
        this._debounceTimer = null;
        this.search(value);
      }, this.debounceMs);
    }

    _flushSearch() {
      if (this._debounceTimer !== null) {
        clearTimeout(this._debounceTimer);
        this._debounceTimer = null;
      }
      const value = this.input ? this.input.value : this.query;
      this.search(value);
    }

    clear() {
      if (this._debounceTimer !== null) {
        clearTimeout(this._debounceTimer);
        this._debounceTimer = null;
      }

      this._cancelPendingRequest();
      this.query = "";

      if (this.input) {
        this.input.value = "";
        this.input.focus();
      }

      this._clearResults();
    }

    /**
     * Query the backend for events whose title contains the given text
     * (REQ-013). The API already performs a case-insensitive substring search
     * and orders the matches by start date-time ascending.
     */
    async search(query) {
      const value = typeof query === "string" ? query : this.input ? this.input.value : "";
      const trimmed = value.trim();
      this.query = trimmed;

      if (trimmed === "") {
        this._cancelPendingRequest();
        this._clearResults();
        return;
      }

      this._cancelPendingRequest();

      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      this._abortController = controller;
      const token = ++this._requestToken;

      this._setLoading(true);

      try {
        const url = `${this.apiBase}/api/search?query=${encodeURIComponent(trimmed)}`;
        const response = await fetch(url, {
          method: "GET",
          headers: { Accept: "application/json" },
          signal: controller ? controller.signal : undefined,
        });

        if (!response.ok) {
          throw new Error(`Search failed with status ${response.status}`);
        }

        const data = await response.json();
        if (token !== this._requestToken) {
          return;
        }

        this.render_results(Array.isArray(data) ? data : []);
      } catch (error) {
        if (error && error.name === "AbortError") {
          return;
        }
        if (token !== this._requestToken) {
          return;
        }
        this._showMessage("Search failed");
      } finally {
        if (token === this._requestToken) {
          this._setLoading(false);
          this._abortController = null;
        }
      }
    }

    /**
     * Render a list of matching events with their date and time (REQ-013).
     */
    render_results(events) {
      if (!this.resultsList) {
        return;
      }

      const items = Array.isArray(events) ? events.slice() : [];
      items.sort((left, right) =>
        SearchPanel._sortKey(left).localeCompare(SearchPanel._sortKey(right))
      );

      this.resultsList.replaceChildren();

      if (items.length === 0) {
        this._setEmptyMessage("No events found", true);
        return;
      }

      this._setEmptyMessage("No events found", false);

      const fragment = document.createDocumentFragment();
      for (const event of items) {
        fragment.appendChild(this._createResultItem(event));
      }
      this.resultsList.appendChild(fragment);
    }

    _createResultItem(event) {
      const item = document.createElement("li");
      item.className = "search-result";

      const record = event || {};
      if (record.id !== undefined && record.id !== null) {
        item.dataset.eventId = String(record.id);
      }

      const title = document.createElement("span");
      title.className = "search-result-title";
      title.textContent = record.title === undefined || record.title === null ? "" : String(record.title);
      item.appendChild(title);

      const when = document.createElement("span");
      when.className = "search-result-when";
      when.textContent = SearchPanel._describeWhen(record);
      item.appendChild(when);

      if (this.onSelect) {
        item.classList.add("is-selectable");
        item.tabIndex = 0;
        item.addEventListener("click", () => this.onSelect(record));
        item.addEventListener("keydown", (keyboardEvent) => {
          if (keyboardEvent.key === "Enter" || keyboardEvent.key === " ") {
            keyboardEvent.preventDefault();
            this.onSelect(record);
          }
        });
      }

      return item;
    }

    _clearResults() {
      if (this.resultsList) {
        this.resultsList.replaceChildren();
      }
      this._setEmptyMessage("No events found", false);
      this._setLoading(false);
    }

    _showMessage(message) {
      if (this.resultsList) {
        this.resultsList.replaceChildren();
      }
      this._setEmptyMessage(message, true);
    }

    _setEmptyMessage(message, visible) {
      if (!this.emptyMessage) {
        return;
      }
      this.emptyMessage.textContent = message;
      this.emptyMessage.hidden = !visible;
      // Inline display ensures the message is hidden even when a stylesheet
      // gives .search-empty a display value.
      this.emptyMessage.style.display = visible ? "" : "none";
    }

    _setLoading(loading) {
      if (!this.resultsList) {
        return;
      }
      if (loading) {
        this.resultsList.setAttribute("aria-busy", "true");
      } else {
        this.resultsList.removeAttribute("aria-busy");
      }
    }

    _cancelPendingRequest() {
      if (this._abortController) {
        this._abortController.abort();
        this._abortController = null;
      }
      this._requestToken += 1;
    }

    static _sortKey(event) {
      if (!event) {
        return "";
      }
      const value = event.start !== undefined && event.start !== null ? event.start : event.date;
      if (value === undefined || value === null) {
        return "";
      }
      return String(value);
    }

    static _describeWhen(event) {
      const allDay = event.all_day === true || event.allDay === true;
      const startValue = event.start !== undefined && event.start !== null ? event.start : event.date;
      const date = SearchPanel._formatDate(startValue);
      const parts = [];

      if (date) {
        parts.push(date);
      }

      if (allDay) {
        parts.push("all day");
      } else {
        const startTime = SearchPanel._formatTime(event.start);
        const endTime = SearchPanel._formatTime(event.end);
        if (startTime && endTime) {
          parts.push(`${startTime}–${endTime}`);
        } else if (startTime) {
          parts.push(startTime);
        }
      }

      return parts.join(" · ");
    }

    static _formatDate(value) {
      if (value === undefined || value === null) {
        return "";
      }
      const text = String(value);
      const match = text.match(/^(\d{4}-\d{2}-\d{2})/);
      return match ? match[1] : text;
    }

    static _formatTime(value) {
      if (value === undefined || value === null) {
        return "";
      }
      const text = String(value);
      const match = text.match(/(?:T|\s)(\d{2}:\d{2})/);
      return match ? match[1] : "";
    }
  }

  window.SearchPanel = SearchPanel;
})();
