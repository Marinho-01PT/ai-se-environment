"""Normalization of raw stationboard entries into UTC departure records.

Implements REQ-003 (all timestamps in UTC ISO-8601 with ``Z``), REQ-004
(delay from the prognosis, ``None`` when absent), REQ-005 (cancelled flag),
REQ-006 (stable deduplication identity) and REQ-029 (DST-safe parsing).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ostschweiz_live.domain.models import Departure, Station

__all__ = ["DepartureNormalizer"]

# ISO-8601 offsets are frequently delivered without a colon (``+0100``).
_OFFSET_WITHOUT_COLON = re.compile(r"([+-])(\d{2})(\d{2})$")

_ENTRY_CONTAINER_KEYS = ("stationboard", "entries", "departures", "connections")

_FALLBACK_FORMATS = (
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%d %H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


class DepartureNormalizer:
    """Convert raw upstream stationboard data into normalized departures."""

    def __init__(self, now: Callable[[], datetime] | None = None) -> None:
        """Create a normalizer.

        ``now`` is injectable so tests can produce deterministic
        ``last_success_at`` values; production uses the current UTC time.
        """
        self._now: Callable[[], datetime] = now or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def normalize(self, raw: dict, station: Station) -> list[Departure]:
        """Normalize a stationboard response or a single raw departure entry.

        The upstream payload may be the whole response (``{"stationboard":
        [...]}``), a plain list of entries, or a single entry dictionary.
        Entries without a usable planned departure are skipped.
        """
        entries = self._extract_entries(raw)
        if not entries:
            return []

        poll_time = self._as_utc(self._now())
        departures: list[Departure] = []
        for entry in entries:
            departure = self._normalize_entry(entry, station, poll_time)
            if departure is not None:
                departures.append(departure)
        return departures

    @staticmethod
    def compute_delay(planned: datetime, prognosis: datetime | None) -> int | None:
        """Return the delay in seconds or ``None`` when there is no prognosis.

        REQ-004: the delay is derived exclusively from the prognosis time and
        must stay ``None`` when the upstream delivered no prognosis.
        """
        if planned is None or prognosis is None:
            return None
        planned_utc = DepartureNormalizer._as_utc(planned)
        prognosis_utc = DepartureNormalizer._as_utc(prognosis)
        delta = (prognosis_utc - planned_utc).total_seconds()
        return int(round(delta))

    @staticmethod
    def derive_has_real_time(prognosis: datetime | None, cancelled: bool) -> bool:
        """Return whether real-time information is available for a departure.

        A cancellation is a plan-level statement; no live prognosis is
        consumed for it (REQ-004 / REQ-005).
        """
        if cancelled:
            return False
        return prognosis is not None

    @staticmethod
    def to_utc_iso(value: datetime) -> str:
        """Serialize a datetime as UTC ISO-8601 with a trailing ``Z`` (REQ-003)."""
        if value is None:
            raise ValueError("cannot serialize None as an ISO-8601 timestamp")
        utc_value = DepartureNormalizer._as_utc(value).replace(microsecond=0)
        return utc_value.strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------
    # Entry extraction
    # ------------------------------------------------------------------
    def _extract_entries(self, raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if not isinstance(raw, dict):
            return []

        for key in _ENTRY_CONTAINER_KEYS:
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                nested = self._extract_entries(value)
                if nested:
                    return nested

        data = raw.get("data")
        if isinstance(data, (list, dict)):
            nested = self._extract_entries(data)
            if nested:
                return nested

        if self._looks_like_entry(raw):
            return [raw]
        return []

    @staticmethod
    def _looks_like_entry(raw: dict[str, Any]) -> bool:
        if any(key in raw for key in ("stop", "departure", "planned_departure", "prognosis")):
            return True
        if "line" in raw and ("to" in raw or "destination" in raw):
            return True
        return "name" in raw and ("to" in raw or "destination" in raw)

    # ------------------------------------------------------------------
    # Single entry normalization
    # ------------------------------------------------------------------
    def _normalize_entry(
        self,
        entry: dict[str, Any],
        station: Station,
        poll_time: datetime,
    ) -> Departure | None:
        stop = entry.get("stop")
        if not isinstance(stop, dict):
            stop = {}

        planned_raw = self._first_present(
            stop.get("departure"),
            stop.get("planned_departure"),
            stop.get("planned"),
            entry.get("planned_departure"),
            entry.get("departure"),
            entry.get("planned"),
        )
        planned = self._parse_datetime(planned_raw)
        if planned is None:
            # Without a planned departure the record cannot be identified or
            # displayed, so it is dropped rather than stored with a fake time.
            return None

        prognosis_raw = self._extract_prognosis(entry, stop)
        prognosis = self._parse_datetime(prognosis_raw)

        cancelled = (
            self._as_bool(stop.get("cancelled"))
            or self._as_bool(stop.get("canceled"))
            or self._as_bool(entry.get("cancelled"))
            or self._as_bool(entry.get("canceled"))
            or self._as_bool(entry.get("is_cancelled"))
        )

        line = self._extract_line(entry)
        destination = self._extract_destination(entry)

        delay_seconds = self.compute_delay(planned, prognosis)
        has_real_time = self.derive_has_real_time(prognosis, cancelled)

        departure_id = self._build_departure_id(station.id, line, destination, planned)

        return Departure(
            departure_id=departure_id,
            station_id=station.id,
            line=line,
            destination=destination,
            planned_departure=planned,
            expected_departure=prognosis,
            delay_seconds=delay_seconds,
            has_real_time=has_real_time,
            cancelled=cancelled,
            last_success_at=poll_time,
        )

    def _extract_prognosis(self, entry: dict[str, Any], stop: dict[str, Any]) -> Any:
        candidates: list[Any] = []
        for container in (stop, entry):
            prognosis = container.get("prognosis")
            if isinstance(prognosis, dict):
                candidates.extend(
                    (
                        prognosis.get("departure"),
                        prognosis.get("expected_departure"),
                        prognosis.get("planned_departure"),
                        prognosis.get("time"),
                    )
                )
            elif prognosis is not None:
                candidates.append(prognosis)
        candidates.extend(
            (
                entry.get("expected_departure"),
                entry.get("prognosis_departure"),
            )
        )
        return self._first_present(*candidates)

    def _extract_line(self, entry: dict[str, Any]) -> str:
        """Derive the display line label of an entry.

        The upstream API uses ``name`` for the train number (e.g. ``013624``),
        while the rider-facing line is ``category`` + ``number`` (``SN`` + ``22``
        -> ``SN22``). Priority order: explicit ``line``, then category+number,
        then category or number alone, then ``name`` as last resort, then ``?``.
        """
        line_text = self._text(entry.get("line"))
        if line_text:
            return line_text

        category = self._text(entry.get("category"))
        number = self._text(entry.get("number"))
        if category and number:
            if number.upper().startswith(category.upper()):
                return number
            return f"{category}{number}"
        if category or number:
            return category or number

        name = self._text(entry.get("name"))
        if name:
            return name

        return "?"

    def _extract_destination(self, entry: dict[str, Any]) -> str:
        for key in ("to", "destination", "towards", "target"):
            text = self._text(entry.get(key))
            if text:
                return text

        pass_list = entry.get("passList")
        if isinstance(pass_list, list) and pass_list:
            last = pass_list[-1]
            if isinstance(last, dict):
                return self._text(last.get("name")) or self._text(
                    (last.get("station") or {}).get("name")
                    if isinstance(last.get("station"), dict)
                    else None
                )
        return ""

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _first_present(*values: Any) -> Any:
        for value in values:
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
        return None

    @staticmethod
    def _text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, dict):
            for key in ("name", "label", "text", "value", "destination", "to", "id"):
                nested = value.get(key)
                if nested is not None and not isinstance(nested, (dict, list)):
                    text = str(nested).strip()
                    if text:
                        return text
        return ""

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "y", "cancelled", "canceled"}
        return False

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _parse_datetime(cls, value: Any) -> datetime | None:
        """Parse an upstream timestamp and return it as an aware UTC datetime.

        Explicit numeric offsets are preserved, which makes the ambiguous
        autumn hour unambiguous: ``+0200`` and ``+0100`` map to different UTC
        instants and therefore to distinct departures (REQ-003, REQ-029).
        """
        if value is None:
            return None

        if isinstance(value, datetime):
            return cls._as_utc(value)

        if isinstance(value, (int, float)):
            # Accept epoch seconds and epoch milliseconds defensively.
            seconds = float(value)
            if abs(seconds) > 1e11:
                seconds /= 1000.0
            return datetime.fromtimestamp(seconds, tz=timezone.utc)

        if not isinstance(value, str):
            return None

        text = value.strip()
        if not text:
            return None

        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"

        offset_match = _OFFSET_WITHOUT_COLON.search(text)
        if offset_match is not None:
            sign, hours, minutes = offset_match.groups()
            text = f"{text[: offset_match.start()]}{sign}{hours}:{minutes}"

        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
            for fmt in _FALLBACK_FORMATS:
                try:
                    parsed = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
            if parsed is None:
                return None

        return cls._as_utc(parsed)

    @staticmethod
    def _build_departure_id(
        station_id: str,
        line: str,
        destination: str,
        planned: datetime,
    ) -> str:
        """Build a stable id from the natural deduplication identity (REQ-006)."""
        identity = "|".join(
            (
                station_id,
                line,
                destination,
                DepartureNormalizer._as_utc(planned).isoformat(),
            )
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
