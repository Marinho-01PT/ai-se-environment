"""Domain exceptions used across the calendar application.

Two small exception types are shared by the domain entities, the services and the
API layer:

* :class:`ValidationError` carries a single user-facing validation message such as
  ``"Title is required"`` (REQ-002), ``"End must be after start"`` (REQ-003) or a
  recurrence message (REQ-010). The API layer maps it to an HTTP 400 JSON body.
* :class:`NotFoundError` is raised whenever an event id cannot be resolved
  (REQ-004, REQ-005, REQ-014) and is mapped to an HTTP 404 JSON body.
"""

from __future__ import annotations


class ValidationError(Exception):
    """Raised when user input fails a validation rule.

    The ``message`` attribute always contains the exact, user-facing text that the
    frontend displays, e.g. ``"Title is required"`` (REQ-002),
    ``"Title must be at most 120 characters"`` (REQ-002),
    ``"End must be after start"`` (REQ-003) or the recurrence rule messages
    (REQ-010).
    """

    def __init__(self, message: str) -> None:
        """Store the user-facing validation message (REQ-002, REQ-003, REQ-010)."""
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict:
        """Serialise the error for a JSON error body."""
        return {"error": self.message}

    def __str__(self) -> str:
        """Return the user-facing message."""
        return self.message


class NotFoundError(Exception):
    """Raised when an event id cannot be found (REQ-004, REQ-005, REQ-014).

    ``EventService.get_event``, ``update_event`` and ``delete_event`` raise this
    exception when ``EventRepository.find_by_id`` returns ``None``;
    ``ApiServer.handle_error`` maps it to an HTTP 404 response with a JSON error
    body.
    """

    def __init__(self, message: str = "Event not found") -> None:
        """Store the user-facing not-found message."""
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict:
        """Serialise the error for a JSON error body."""
        return {"error": self.message}

    def __str__(self) -> str:
        """Return the user-facing message."""
        return self.message
