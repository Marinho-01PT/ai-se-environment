/**
 * Bootstrap script for the local calendar single-page app.
 *
 * It creates the four frontend objects that the other scripts publish on `window`
 * (ReminderBanner, SearchPanel, EventFormDialog and CalendarPage), wires them
 * together and starts the in-app reminder timer.
 *
 * Requirements covered here:
 *  - REQ-006 / REQ-016: the page is started on the month view and the reminder
 *    poll timer is started so due occurrences reach the banner while the app is open.
 *  - NFR-005: only the current stable Google Chrome is supported; a warning is
 *    logged for other browsers but the app still starts.
 *
 * The file is a classic script (no ES module), wrapped in an IIFE.
 */
(function () {
  "use strict";

  /**
   * How often the open page asks the backend for occurrences that are due.
   * A short interval keeps the reminder banner close to the event start (REQ-016).
   * @type {number}
   */
  const REMINDER_INTERVAL_MS = 15000;

  /** Id of the status line in index.html. */
  const STATUS_ELEMENT_ID = "app-status";

  /**
   * Registry exposed for debugging and for the page itself.
   * @type {{page: (Object|null), formDialog: (Object|null), searchPanel: (Object|null),
   *         reminderBanner: (Object|null), started: boolean, bootstrap: Function}}
   */
  const app = {
    page: null,
    formDialog: null,
    searchPanel: null,
    reminderBanner: null,
    started: false,
    bootstrap: null
  };

  window.CalendarApp = app;

  /**
   * Find the status line element without creating it (the HTML page owns the DOM).
   * @returns {HTMLElement|null}
   */
  function statusElement() {
    return document.getElementById(STATUS_ELEMENT_ID);
  }

  /**
   * Write a plain message into the status line.
   * @param {string} message
   * @returns {void}
   */
  function showStatus(message) {
    const element = statusElement();
    if (element) {
      element.textContent = message;
    }
  }

  /**
   * Turn any thrown value into a readable string.
   * @param {*} error
   * @returns {string}
   */
  function describeError(error) {
    if (error === null || error === undefined) {
      return "Unknown error";
    }
    if (typeof error === "string") {
      return error;
    }
    if (typeof error.message === "string" && error.message) {
      return error.message;
    }
    return String(error);
  }

  /**
   * Log an error and surface it in the app status line.
   * @param {*} error
   * @param {string} context Short description of what was attempted.
   * @returns {void}
   */
  function reportError(error, context) {
    if (window.console && typeof window.console.error === "function") {
      if (context) {
        window.console.error(context + ":", error);
      } else {
        window.console.error(error);
      }
    }
    showStatus((context ? context + ": " : "") + describeError(error));
  }

  /**
   * Run a page method, ignoring "not implemented" cases and reporting failures.
   * @param {string} method Name of the method on the calendar page.
   * @param {Array<*>} args
   * @returns {void}
   */
  function callPage(method, args) {
    const page = app.page;
    if (!page || typeof page[method] !== "function") {
      return;
    }
    try {
      const result = page[method].apply(page, args || []);
      if (result && typeof result.catch === "function") {
        result.catch(function (error) {
          reportError(error, "Could not refresh the calendar");
        });
      }
    } catch (error) {
      reportError(error, "Could not refresh the calendar");
    }
  }

  /**
   * Derive the occurrence date (YYYY-MM-DD) of a serialised event or occurrence.
   * @param {Object} item
   * @returns {string|null}
   */
  function occurrenceDateOf(item) {
    if (!item || typeof item !== "object") {
      return null;
    }
    const raw = item.start || item.date || "";
    if (typeof raw === "string" && raw.length >= 10) {
      return raw.slice(0, 10);
    }
    return null;
  }

  /**
   * Open the detail view for an event picked in the search results (REQ-014).
   * Accepts either the event JSON or a bare event id.
   * @param {Object|number|string} result
   * @returns {void}
   */
  function openEventFromSearch(result) {
    if (result === null || result === undefined) {
      return;
    }
    let eventId = null;
    let occurrenceDate = null;
    if (typeof result === "number" || typeof result === "string") {
      eventId = result;
    } else if (typeof result === "object") {
      eventId = result.id;
      occurrenceDate = occurrenceDateOf(result);
    }
    if (eventId === null || eventId === undefined || !app.page) {
      return;
    }
    try {
      const pending = app.page.select_event(eventId, occurrenceDate);
      if (pending && typeof pending.catch === "function") {
        pending.catch(function (error) {
          reportError(error, "Could not open the event");
        });
      }
    } catch (error) {
      reportError(error, "Could not open the event");
    }
  }

  /**
   * Reload the grid currently shown after a create, edit or delete (REQ-001/REQ-004/REQ-005).
   * @returns {void}
   */
  function reloadCurrentView() {
    callPage("reload_current_view", []);
  }

  /**
   * Warn about browsers other than the current stable Google Chrome (NFR-005).
   * @returns {void}
   */
  function warnUnsupportedBrowser() {
    const userAgent = (window.navigator && window.navigator.userAgent) || "";
    const isChrome = /Chrome\//.test(userAgent) && !/Edg\//.test(userAgent) && !/OPR\//.test(userAgent);
    if (!isChrome && window.console && typeof window.console.warn === "function") {
      window.console.warn("This calendar app is only supported in the current stable Google Chrome (NFR-005).");
    }
  }

  /**
   * Build every frontend object, wire it up and start the reminder timer.
   * @returns {Object|null} The populated registry, or null when a script is missing.
   */
  function bootstrap() {
    if (app.started) {
      return app;
    }

    const requiredScripts = ["ReminderBanner", "SearchPanel", "EventFormDialog", "CalendarPage"];
    const missing = requiredScripts.filter(function (name) {
      return typeof window[name] !== "function";
    });
    if (missing.length > 0) {
      showStatus("The calendar frontend could not start because " + missing.join(", ") + " failed to load.");
      return null;
    }

    app.started = true;
    warnUnsupportedBrowser();

    // In-app reminder banner shown at the top of the page (REQ-016).
    app.reminderBanner = new window.ReminderBanner({});

    // Search panel; selecting a result opens the event's detail view (REQ-013/REQ-014).
    app.searchPanel = new window.SearchPanel({
      onSelect: openEventFromSearch,
      onResultClick: openEventFromSearch
    });

    // Create / edit / delete dialog; every successful change reloads the visible grid
    // so the month and week views stay in sync with the backend (REQ-001/REQ-004/REQ-005).
    app.formDialog = new window.EventFormDialog({
      onSaved: reloadCurrentView,
      onDeleted: reloadCurrentView,
      onChange: reloadCurrentView
    });

    // Calendar page controller: month and week grids, navigation, details and reminders
    // (REQ-006, REQ-007, REQ-008, REQ-011, REQ-014, REQ-016).
    app.page = new window.CalendarPage({
      formDialog: app.formDialog,
      eventFormDialog: app.formDialog,
      searchPanel: app.searchPanel,
      reminderBanner: app.reminderBanner,
      banner: app.reminderBanner
    });

    // Poll for due occurrences while the app is open (REQ-016).
    if (typeof app.page.start_reminders === "function") {
      try {
        app.page.start_reminders(REMINDER_INTERVAL_MS);
      } catch (error) {
        reportError(error, "Could not start the reminder timer");
      }
    }

    // Catch up immediately when the Owner returns to the tab instead of waiting a full tick.
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") {
        callPage("poll_reminders", []);
      }
    });

    // Stop the timer when the page goes away so no work is left behind.
    window.addEventListener("pagehide", function () {
      callPage("stop_reminders", []);
    });

    return app;
  }

  app.bootstrap = bootstrap;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
}());
