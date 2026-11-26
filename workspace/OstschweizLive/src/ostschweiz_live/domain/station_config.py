"""Station configuration loading and lookups (REQ-013, REQ-015, REQ-019, REQ-027).

The station list is data, not code: it is read from a JSON file that is mounted
into both containers, so that adding or removing a station only requires a
restart - never a code change (REQ-027).  When no file is mounted the built-in
default list of the five St. Gallen area stations is used, which keeps a clean
``docker compose up`` working out of the box (REQ-026, REQ-027).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ostschweiz_live.domain.models import Station

__all__ = ["DEFAULT_STATIONS", "StationConfig", "UnknownStationError"]

logger = logging.getLogger(__name__)

#: Built-in fallback list used when no configuration file is mounted (REQ-027).
#: Each entry is ``(station id, display name, upstream station id)``.
DEFAULT_STATIONS: tuple[tuple[str, str, str], ...] = (
    ("gss", "St. Gallen", "8506302"),
    ("stfiden", "St. Fiden", "8506303"),
    ("wittenbach", "Wittenbach", "8506305"),
    ("gossau", "Gossau SG", "8506311"),
    ("rorschach", "Rorschach", "8506313"),
)

# Accepted key spellings so that a hand-written config file is forgiving.
_ID_KEYS: tuple[str, ...] = ("id", "station_id", "stationId")
_NAME_KEYS: tuple[str, ...] = ("name", "display_name", "displayName", "label", "title")
_UPSTREAM_KEYS: tuple[str, ...] = (
    "upstream_id",
    "upstreamId",
    "upstream",
    "external_id",
    "externalId",
    "stationboard_id",
    "stationboardId",
)
_LIST_KEYS: tuple[str, ...] = ("stations", "stops", "station_list")


class UnknownStationError(KeyError):
    """Raised when a station id is not part of the configured station list.

    Subclasses :class:`KeyError` so callers can use the usual ``except KeyError``
    idiom; the API layer turns it into HTTP 404 for REST (REQ-015) and into a
    close code 4404 for WebSockets (REQ-019).
    """

    def __init__(self, station_id: str) -> None:
        self.station_id = station_id
        super().__init__(f"Unknown station id: {station_id!r}")

    def __str__(self) -> str:  # avoid KeyError's extra repr quoting
        return f"Unknown station id: {self.station_id!r}"


@dataclass
class StationConfig:
    """Loads, validates and caches the configured stations (REQ-013, REQ-027).

    ``path`` points at the mounted JSON configuration file.  The file either
    contains a JSON array of station objects::

        [{"id": "gss", "name": "St. Gallen", "upstream_id": "8506302"}]

    or an object wrapping that array under a ``stations`` key::

        {"stations": [{"id": "gss", "name": "St. Gallen", "upstream_id": "8506302"}]}

    The list is loaded once and cached, because a change of the station list is
    applied by restarting the stack (REQ-027).
    """

    path: str = ""
    _stations: list[Station] | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Normalize the configured path to a plain string."""
        if self.path is None:  # tolerated: means "use the built-in defaults"
            self.path = ""
        elif not isinstance(self.path, str):
            self.path = str(self.path)
        self._stations = None

    # ------------------------------------------------------------------ public

    def load(self) -> list[Station]:
        """Return all configured stations as a fresh list (REQ-013, REQ-027)."""
        if self._stations is None:
            self._stations = self._load_stations()
        return list(self._stations)

    def get_station(self, station_id: str) -> Station:
        """Return the station with ``station_id`` or raise :class:`UnknownStationError`.

        Rejecting unknown ids here is what lets the API answer with HTTP 404
        (REQ-015) and the WebSocket route close with 4404 (REQ-019).
        """
        for station in self.load():
            if station.id == station_id:
                return station
        raise UnknownStationError(station_id)

    def list_stations(self) -> list[Station]:
        """Return all configured stations (REQ-013)."""
        return self.load()

    # ----------------------------------------------------------------- private

    def _load_stations(self) -> list[Station]:
        """Read the config file and build the station objects (REQ-027)."""
        entries = self._read_entries()
        if entries is None:
            logger.info(
                "No station configuration available (%s); using the built-in default "
                "station list with %d stations",
                self.path or "<no path>",
                len(DEFAULT_STATIONS),
            )
            return [
                Station(id=station_id, name=name, upstream_id=upstream_id)
                for station_id, name, upstream_id in DEFAULT_STATIONS
            ]
        return self._build_stations(entries, self.path)

    def _read_entries(self) -> list[Any] | None:
        """Return the raw list of station entries, or ``None`` to use the defaults."""
        if not self.path:
            return None

        config_path = Path(self.path)
        if not config_path.is_file():
            logger.warning(
                "Station configuration file %r does not exist; falling back to the "
                "built-in default station list",
                self.path,
            )
            return None

        try:
            text = config_path.read_text(encoding="utf-8")
        except OSError as exc:  # unreadable mount: degrade to the defaults
            logger.warning(
                "Station configuration file %r could not be read (%s); falling back "
                "to the built-in default station list",
                self.path,
                exc,
            )
            return None

        text = text.strip()
        if not text:
            logger.warning(
                "Station configuration file %r is empty; falling back to the "
                "built-in default station list",
                self.path,
            )
            return None

        try:
            data: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Invalid station configuration file {self.path!r}: not valid JSON ({exc})"
            ) from exc

        if isinstance(data, dict):
            for key in _LIST_KEYS:
                if key in data:
                    data = data[key]
                    break
            else:
                raise ValueError(
                    f"Invalid station configuration file {self.path!r}: expected a JSON "
                    "array of stations or an object with a 'stations' array"
                )

        if not isinstance(data, list):
            raise ValueError(
                f"Invalid station configuration file {self.path!r}: expected a JSON "
                "array of stations"
            )
        # An explicitly empty array is a valid configuration: "no station is
        # configured" must yield an empty station list, not the defaults (REQ-013).
        if not data:
            logger.warning("Station configuration file %r contains no stations", self.path)
            return []
        return data

    def _build_stations(self, entries: list[Any], source: str) -> list[Station]:
        """Validate every entry and build the station objects (REQ-027)."""
        stations: list[Station] = []
        seen: dict[str, int] = {}

        for index, entry in enumerate(entries):
            if isinstance(entry, Station):
                station = entry
            elif isinstance(entry, dict):
                station = self._build_station(entry, index, source)
            else:
                raise ValueError(
                    f"Invalid station configuration {source!r}: entry {index} must be an "
                    f"object, got {type(entry).__name__}"
                )

            previous = seen.get(station.id)
            if previous is not None:
                raise ValueError(
                    f"Invalid station configuration {source!r}: duplicate station id "
                    f"{station.id!r} in entries {previous} and {index}"
                )
            seen[station.id] = index
            stations.append(station)

        return stations

    def _build_station(self, entry: dict[str, Any], index: int, source: str) -> Station:
        """Turn one configuration mapping into a :class:`Station` (REQ-027)."""
        station_id = self._pick(entry, _ID_KEYS)
        if not station_id:
            raise ValueError(
                f"Invalid station configuration {source!r}: entry {index} has no station id"
            )

        name = self._pick(entry, _NAME_KEYS)
        if not name:
            raise ValueError(
                f"Invalid station configuration {source!r}: station {station_id!r} has no "
                "display name"
            )

        upstream_id = self._pick(entry, _UPSTREAM_KEYS)
        if not upstream_id:
            # The upstream API also accepts the internal id, so fall back to it
            # instead of failing the whole stack for one incomplete entry.
            logger.warning(
                "Station %r in %r has no upstream station id; using the station id",
                station_id,
                source,
            )
            upstream_id = station_id

        return Station(id=station_id, name=name, upstream_id=upstream_id)

    @staticmethod
    def _pick(entry: dict[str, Any], keys: tuple[str, ...]) -> str:
        """Return the first non-empty value of ``entry`` for one of ``keys``."""
        for key in keys:
            if key not in entry:
                continue
            value = entry[key]
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return ""
