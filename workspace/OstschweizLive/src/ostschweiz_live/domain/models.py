"""Domain value objects for OstschweizLive.

This module contains the two immutable-in-spirit value objects exchanged between
the ingest pipeline, the persistence layer and the REST read model:

* :class:`Station` - a configured station (REQ-013, REQ-027).
* :class:`Departure` - one normalized departure with a precise deduplication
  identity (REQ-003, REQ-004, REQ-005, REQ-006, REQ-014).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

__all__ = ["Station", "Departure"]


def _to_utc(value: datetime) -> datetime:
    """Return ``value`` as a timezone-aware UTC datetime (REQ-003).

    Naive datetimes are interpreted as UTC so that the value objects always
    maintain the invariant required by the API contract.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_iso(value: datetime) -> str:
    """Serialize a datetime as ISO-8601 UTC with a trailing ``Z`` (REQ-003)."""
    text = _to_utc(value).isoformat()
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    return text


@dataclass(slots=True)
class Station:
    """A station configured in the mounted station configuration file.

    Attributes:
        id: Internal station id used in URLs and database rows, e.g. ``gss``.
        name: Display name shown in the rider UI, e.g. ``St. Gallen``.
        upstream_id: Station id used when calling the external API.
    """

    id: str
    name: str
    upstream_id: str

    def __post_init__(self) -> None:
        # Configuration files are hand-edited; trimming avoids accidental
        # whitespace becoming part of ids or display names (REQ-027).
        self.id = self.id.strip()
        self.name = self.name.strip()
        self.upstream_id = self.upstream_id.strip()

    def to_dict(self) -> dict[str, str]:
        """Return the public JSON representation used by ``GET /stations``."""
        return {"id": self.id, "name": self.name}


@dataclass(slots=True)
class Departure:
    """One normalized departure.

    All datetime attributes are stored as timezone-aware UTC datetimes
    (REQ-003). ``delay_seconds`` is ``None`` when the upstream response has no
    prognosis for the departure (REQ-004). ``cancelled`` preserves the upstream
    cancellation flag (REQ-005).

    The deduplication identity is the tuple of station id, line, destination and
    planned departure in UTC. :meth:`identity_key` renders that tuple for
    logging and tests; the database enforces it with a UNIQUE constraint
    (REQ-006).
    """

    departure_id: str
    station_id: str
    line: str
    destination: str
    planned_departure: datetime
    expected_departure: datetime | None = None
    delay_seconds: int | None = None
    has_real_time: bool = False
    cancelled: bool = False
    last_success_at: datetime | None = None

    def __post_init__(self) -> None:
        # Keep the value object normalized no matter which layer constructs it.
        # This guards the persistence and serialization layers against a naive
        # datetime leaking out of the parser (REQ-003).
        self.planned_departure = _to_utc(self.planned_departure)
        if self.expected_departure is not None:
            self.expected_departure = _to_utc(self.expected_departure)
        if self.last_success_at is not None:
            self.last_success_at = _to_utc(self.last_success_at)

        if self.delay_seconds is not None:
            self.delay_seconds = int(self.delay_seconds)

        self.has_real_time = bool(self.has_real_time)
        self.cancelled = bool(self.cancelled)

    def identity_key(self) -> str:
        """Return the deduplication identity as a stable string (REQ-006).

        The tuple is station id, line, final destination and planned departure
        time in UTC. The planned time is rendered with the same ISO-8601 ``Z``
        format used by the public API so the key is human-readable and stable
        across polls.
        """
        return "|".join(
            (
                self.station_id,
                self.line,
                self.destination,
                _utc_iso(self.planned_departure),
            )
        )

    def is_cancelled(self) -> bool:
        """Return whether the departure is cancelled (REQ-005)."""
        return self.cancelled

    def has_delay(self) -> bool:
        """Return whether a real-time delay is known (REQ-004)."""
        return self.delay_seconds is not None
