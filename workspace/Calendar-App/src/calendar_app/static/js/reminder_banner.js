/*
 * In-app reminder banner (REQ-016).
 *
 * The CalendarPage polls due occurrences and passes them to check_due.
 * Every occurrence is de-duplicated by an event_id/occurrence_date key so the
 * banner shows "Reminder: <title>" only once per occurrence while the app is open.
 */
(function () {
    "use strict";

    class ReminderBanner {
        constructor() {
            this.bannerElement = document.getElementById("reminder-banner");
            this.messageElement = document.getElementById("reminder-message");
            this.dismissButton = document.getElementById("reminder-dismiss");

            this.message = "";
            this.notified_keys = new Set();

            if (this.dismissButton) {
                this.dismissButton.addEventListener("click", () => this.hide());
            }

            // The banner starts hidden until an occurrence becomes due (REQ-016).
            this.hide();
        }

        /**
         * Hide the banner without clearing the notified keys, so a dismissed
         * reminder is not shown again for the same occurrence.
         */
        hide() {
            if (!this.bannerElement) {
                return;
            }
            this.bannerElement.hidden = true;
            this.bannerElement.style.display = "none";
            this.bannerElement.classList.remove("is-visible");
        }

        /**
         * Return the de-duplication key for an occurrence.
         * The key is based on event_id and occurrence date (REQ-016).
         *
         * @param {Object} occurrence Occurrence JSON returned by the API.
         * @returns {string} Stable string key.
         */
        _occurrence_key(occurrence) {
            if (!occurrence) {
                return "";
            }

            const eventId = occurrence.event_id;
            const occurrenceDate = this._occurrence_date(occurrence);

            if (eventId === undefined || eventId === null || !occurrenceDate) {
                return "";
            }

            return `${eventId}|${occurrenceDate}`;
        }

        /**
         * Resolve the occurrence date as an ISO date string.
         *
         * @param {Object} occurrence Occurrence JSON returned by the API.
         * @returns {string} Date in YYYY-MM-DD form, or an empty string.
         */
        _occurrence_date(occurrence) {
            if (!occurrence) {
                return "";
            }

            if (typeof occurrence.date === "string" && occurrence.date.length >= 10) {
                return occurrence.date.slice(0, 10);
            }

            if (occurrence.date instanceof Date && !Number.isNaN(occurrence.date.getTime())) {
                return occurrence.date.toISOString().slice(0, 10);
            }

            if (typeof occurrence.start === "string" && occurrence.start.length >= 10) {
                return occurrence.start.slice(0, 10);
            }

            return "";
        }

        /**
         * Resolve an occurrence start as a Date.
         *
         * @param {Object} occurrence Occurrence JSON returned by the API.
         * @returns {Date|null} Parsed start date or null when unavailable.
         */
        _start_date(occurrence) {
            if (!occurrence || occurrence.start === undefined || occurrence.start === null) {
                return null;
            }

            if (occurrence.start instanceof Date) {
                return Number.isNaN(occurrence.start.getTime()) ? null : occurrence.start;
            }

            const parsed = new Date(occurrence.start);
            return Number.isNaN(parsed.getTime()) ? null : parsed;
        }

        /**
         * An occurrence is due when its start time has been reached.
         *
         * @param {Object} occurrence Occurrence JSON returned by the API.
         * @param {Date} now Current local time.
         * @returns {boolean} True when the occurrence start is not in the future.
         */
        _is_due(occurrence, now) {
            const start = this._start_date(occurrence);
            if (!start) {
                return false;
            }
            return start.getTime() <= now.getTime();
        }

        /**
         * Check due occurrences and show one reminder per newly due occurrence.
         * Already-notified occurrences are skipped via notified_keys (REQ-016).
         *
         * @param {Array<Object>} occurrences Occurrences returned by the API.
         */
        check_due(occurrences) {
            if (!Array.isArray(occurrences) || occurrences.length === 0) {
                return;
            }

            const now = new Date();

            for (const occurrence of occurrences) {
                if (!occurrence) {
                    continue;
                }

                const key = this._occurrence_key(occurrence);
                if (!key || this.notified_keys.has(key)) {
                    continue;
                }

                if (!this._is_due(occurrence, now)) {
                    continue;
                }

                // Mark before showing so an exception in the DOM cannot cause
                // the same reminder to be emitted repeatedly on later polls.
                this.mark_notified(key);
                this.show(occurrence.title);
            }
        }

        /**
         * Remember that an occurrence has been notified.
         *
         * @param {string|Array<string|number>} key Key tuple/string for the occurrence.
         */
        mark_notified(key) {
            if (key === undefined || key === null) {
                return;
            }

            const normalisedKey = Array.isArray(key) ? key.join("|") : String(key);
            if (normalisedKey) {
                this.notified_keys.add(normalisedKey);
            }
        }

        /**
         * Show the reminder banner with the required text "Reminder: <title>".
         *
         * @param {string} title Event title.
         */
        show(title) {
            const safeTitle = title === undefined || title === null ? "" : String(title);
            this.message = `Reminder: ${safeTitle}`;

            if (this.messageElement) {
                this.messageElement.textContent = this.message;
            }

            if (this.bannerElement) {
                this.bannerElement.hidden = false;
                this.bannerElement.style.display = "";
                this.bannerElement.classList.add("is-visible");
            }
        }
    }

    window.ReminderBanner = ReminderBanner;
})();
