"""Flask REST API for the local calendar application.

The :class:`ApiServer` serves the static browser frontend and exposes the JSON API
under ``/api``.  It delegates all business operations to :class:`EventService` and
maps domain errors to JSON HTTP responses.

Requirements implemented here:
- REQ-001 / REQ-004 event creation and update
- REQ-005 / REQ-012 scoped deletion and update
- REQ-013 title search
- REQ-014 event detail retrieval
- REQ-015 / REQ-017 local persistence access through the service layer
- NFR-004 only local same-origin requests are used
- NFR-006 binding is controlled by the caller (loopback by default)
"""

from __future__ import annotations

import calendar
from datetime import date, datetime
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    has_request_context,
    jsonify,
    request,
    send_from_directory,
)
from werkzeug.exceptions import HTTPException

from calendar_app.domain.errors import NotFoundError, ValidationError
from calendar_app.domain.event import Event
from calendar_app.domain.occurrence import Occurrence
from calendar_app.services.event_service import EventService

__all__ = ["ApiServer"]

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class ApiServer:
    """HTTP front end for the calendar application.

    The server owns a Flask application instance.  It serves ``index.html`` and the
    static assets from ``calendar_app/static`` and exposes the following JSON routes:

    ``GET    /api/events``                 occurrences overlapping a date range
    ``POST   /api/events``                 create an event
    ``GET    /api/events/<id>``            fetch a single event (REQ-014)
    ``PUT    /api/events/<id>``            update an event or a single occurrence
    ``DELETE /api/events/<id>``            delete an event or a single occurrence
    ``GET    /api/search?q=...``           case-insensitive title search (REQ-013)
    """

    def __init__(
        self,
        event_service: EventService,
        host: str = "127.0.0.1",
        port: int = 8000,
        static_folder: str | Path | None = None,
    ) -> None:
        """Create the Flask application around the given event service.

        ``host`` defaults to the loopback address so a direct ``python -m
        calendar_app`` run is only reachable locally (NFR-006).  The Docker
        entrypoint overrides it with ``0.0.0.0`` while publishing the port only on
        the host loopback.
        """
        self.event_service = event_service
        self.host = host
        self.port = int(port)
        self.static_folder = (
            Path(static_folder) if static_folder is not None else _STATIC_DIR
        )
        self.app = self._build_app()

    # ------------------------------------------------------------------
    # Flask application construction
    # ------------------------------------------------------------------
    def _build_app(self) -> Flask:
        """Build and configure the Flask application (REQ-017, NFR-004)."""
        app = Flask(
            __name__,
            static_folder=str(self.static_folder),
            static_url_path="",
        )

        # Keep response key ordering stable for easier debugging and tests.
        try:
            app.json.sort_keys = False
        except AttributeError:  # pragma: no cover - older Flask compatibility
            app.config["JSON_SORT_KEYS"] = False

        # Static page shell.
        app.add_url_rule(
            "/",
            endpoint="calendar_index",
            view_func=self._serve_index,
            methods=["GET"],
        )
        app.add_url_rule(
            "/index.html",
            endpoint="calendar_index_html",
            view_func=self._serve_index,
            methods=["GET"],
        )

        # JSON API routes.
        app.add_url_rule(
            "/api/events",
            endpoint="api_get_events",
            view_func=self._route_get_events,
            methods=["GET"],
        )
        app.add_url_rule(
            "/api/events",
            endpoint="api_post_event",
            view_func=self._route_post_event,
            methods=["POST"],
        )
        app.add_url_rule(
            "/api/events/<int:event_id>",
            endpoint="api_get_event",
            view_func=self._route_get_event,
            methods=["GET"],
        )
        app.add_url_rule(
            "/api/events/<int:event_id>",
            endpoint="api_put_event",
            view_func=self._route_put_event,
            methods=["PUT"],
        )
        app.add_url_rule(
            "/api/events/<int:event_id>",
            endpoint="api_delete_event",
            view_func=self._route_delete_event,
            methods=["DELETE"],
        )
        app.add_url_rule(
            "/api/search",
            endpoint="api_search",
            view_func=self._route_search,
            methods=["GET"],
        )
        app.add_url_rule(
            "/api/health",
            endpoint="api_health",
            view_func=self._route_health,
            methods=["GET"],
        )

        app.register_error_handler(NotFoundError, self.handle_error)
        app.register_error_handler(ValidationError, self.handle_error)
        app.register_error_handler(HTTPException, self.handle_error)
        app.register_error_handler(Exception, self.handle_error)
        return app

    # ------------------------------------------------------------------
    # Static frontend
    # ------------------------------------------------------------------
    def _serve_index(self) -> Response | tuple[Response, int]:
        """Serve the single-page frontend shell."""
        index_file = self.static_folder / "index.html"
        if not index_file.is_file():
            return jsonify({"error": "Frontend not found"}), 404
        return send_from_directory(str(self.static_folder), "index.html")

    # ------------------------------------------------------------------
    # Route handlers
    # ------------------------------------------------------------------
    def _route_get_events(self) -> Response:
        """Return occurrences for a requested date range (REQ-006, REQ-007)."""
        range_start, range_end = self._range_from_request()
        occurrences = self.get_events(range_start, range_end)
        return jsonify([occurrence.to_dict() for occurrence in occurrences])

    def _route_post_event(self) -> tuple[Response, int]:
        """Create a new event (REQ-001, REQ-009, REQ-010)."""
        data = self._read_json()
        event = self.post_event(data)
        return jsonify(event), 201

    def _route_get_event(self, event_id: int) -> Response:
        """Return one event including description and recurrence (REQ-014)."""
        return jsonify(self.get_event(int(event_id)))

    def _route_put_event(self, event_id: int) -> Response:
        """Update an event or a single occurrence of a series (REQ-004, REQ-012)."""
        data = self._read_json()
        scope = str(data.get("scope") or request.args.get("scope") or "series")
        occurrence_date = (
            data.get("occurrence_date") or request.args.get("occurrence_date")
        )
        event = self.put_event(int(event_id), data, scope, occurrence_date)
        return jsonify(event)

    def _route_delete_event(self, event_id: int) -> tuple[str, int]:
        """Delete an event or a single occurrence (REQ-005, REQ-012)."""
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        scope = str(
            data.get("scope")
            or request.args.get("scope")
            or "series"
        )
        occurrence_date = (
            data.get("occurrence_date") or request.args.get("occurrence_date")
        )
        self.delete_event(int(event_id), scope, occurrence_date)
        return "", 204

    def _route_search(self) -> Response:
        """Search events by title substring (REQ-013, NFR-002)."""
        query = (
            request.args.get("q")
            if request.args.get("q") is not None
            else request.args.get("query")
        )
        events = self.get_search(query or "")
        return jsonify([event.to_dict() for event in events])

    def _route_health(self) -> Response:
        """Small readiness endpoint used by the frontend and Docker checks."""
        return jsonify({"status": "ok"})

    # ------------------------------------------------------------------
    # Public API methods (mirroring the class diagram)
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start the Flask development server.

        ``threaded`` is disabled because the application is explicitly single-user
        and requests are handled sequentially.  The reloader and debugger are
        disabled so the process behaves predictably inside Docker.
        """
        self.app.run(
            host=self.host,
            port=self.port,
            debug=False,
            use_reloader=False,
            threaded=False,
        )

    def get_events(self, range_start: date, range_end: date) -> list[Occurrence]:
        """Return occurrences overlapping ``range_start`` through ``range_end``."""
        return self.event_service.list_occurrences(range_start, range_end)

    def get_event(self, event_id: int) -> dict[str, Any]:
        """Return one event as JSON data, or raise :class:`NotFoundError`."""
        event = self.event_service.get_event(int(event_id))
        return event.to_dict()

    def post_event(self, data: dict[str, Any]) -> dict[str, Any]:
        """Create an event and return its JSON representation."""
        event = self.event_service.create_event(data)
        return event.to_dict()

    def put_event(
        self,
        event_id: int,
        data: dict[str, Any],
        scope: str = "series",
        occurrence_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Update an event with the requested scope and return its JSON data."""
        event = self.event_service.update_event(
            int(event_id),
            data,
            scope,
            occurrence_date,
        )
        return event.to_dict()

    def delete_event(
        self,
        event_id: int,
        scope: str = "series",
        occurrence_date: date | str | None = None,
    ) -> None:
        """Delete an event or a single occurrence."""
        self.event_service.delete_event(int(event_id), scope, occurrence_date)

    def get_search(self, query: str | None) -> list[Event]:
        """Return events whose title contains ``query`` (REQ-013)."""
        return self.event_service.search_events(query)

    def handle_error(self, error: Exception) -> Response:
        """Map domain errors to JSON HTTP responses.

        ``NotFoundError`` becomes HTTP 404 and ``ValidationError`` becomes HTTP
        400 (REQ-002, REQ-003, REQ-004, REQ-005, REQ-014).  Werkzeug HTTP errors
        for JSON API paths are returned as JSON as well.
        """
        if isinstance(error, NotFoundError):
            return self._json_error(error.to_dict(), 404)

        if isinstance(error, ValidationError):
            return self._json_error(error.to_dict(), 400)

        if isinstance(error, HTTPException):
            if self._is_non_api_request():
                return error.get_response()
            return self._json_error(
                {"error": error.description or "HTTP error"},
                error.code or 500,
            )

        if self._is_non_api_request():
            return Response("Internal Server Error", status=500, mimetype="text/plain")

        return self._json_error({"error": "Internal server error"}, 500)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _json_error(payload: dict[str, Any], status: int) -> Response:
        """Build a JSON error response with an explicit HTTP status."""
        response = jsonify(payload)
        response.status_code = status
        return response

    @staticmethod
    def _is_non_api_request() -> bool:
        """Return whether the current request targets a non-API path."""
        return has_request_context() and not request.path.startswith("/api/")

    @staticmethod
    def _read_json() -> dict[str, Any]:
        """Read a JSON object from the request body.

        Raises a :class:`ValidationError` for a non-object or malformed JSON body
        so clients always receive a JSON error response.
        """
        data = request.get_json(silent=True)
        if data is None:
            if request.data:
                raise ValidationError("Invalid JSON body")
            return {}
        if not isinstance(data, dict):
            raise ValidationError("Invalid JSON body")
        return data

    def _range_from_request(self) -> tuple[date, date]:
        """Parse the ``start`` and ``end`` query parameters of ``/api/events``.

        When no range is supplied, the current month is used so that a plain
        ``GET /api/events`` still returns a JSON list (REQ-017).
        """
        start_raw = (
            request.args.get("start")
            or request.args.get("range_start")
            or request.args.get("from")
        )
        end_raw = (
            request.args.get("end")
            or request.args.get("range_end")
            or request.args.get("to")
        )

        today = date.today()
        if start_raw:
            range_start = self._parse_date(start_raw, "start")
        else:
            range_start = today.replace(day=1)

        if end_raw:
            range_end = self._parse_date(end_raw, "end")
        else:
            last_day = calendar.monthrange(range_start.year, range_start.month)[1]
            range_end = range_start.replace(day=last_day)

        if range_end < range_start:
            raise ValidationError("Invalid date range")
        return range_start, range_end

    @staticmethod
    def _parse_date(value: Any, parameter: str = "date") -> date:
        """Parse a date or ISO 8601 date-time string into a :class:`date`."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    return datetime.fromisoformat(text).date()
                except ValueError:
                    try:
                        return date.fromisoformat(text)
                    except ValueError:
                        pass
        raise ValidationError(f"Invalid {parameter}")
