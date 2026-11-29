"""Unit tests for OstschweizLive departure normalization.

Covers REQ-003, REQ-004, REQ-005, REQ-006 and the required normalization
cases of REQ-029: null prognosis, cancelled departures, midnight rollover,
DST spring-forward and DST fall-back.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from ostschweiz_live.domain.models import Departure, Station
from ostschweiz_live.domain.normalizer import DepartureNormalizer

UTC = timezone.utc
CET = timezone(timedelta(hours=1))
CEST = timezone(timedelta(hours=2))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _st_gallen(stations: list[Station]) -> Station:
    """Return the configured St. Gallen station used by the upstream builder."""
    return next(station for station in stations if station.id == "st-gallen")


def _raw_entry(
    stationboard: Any,
    *,
    planned: str,
    prognosis: str | None = None,
    cancelled: bool = False,
    line: str = "IR 13",
    destination: str = "Chur",
) -> dict[str, Any]:
    """Build one raw upstream entry and override its JSON timestamps exactly."""
    entry = stationboard.entry(
        line=line,
        destination=destination,
        planned=datetime(2030, 1, 7, 9, 10, tzinfo=CET),
        cancelled=cancelled,
    )
    stop = entry["stop"]
    stop["departure"] = planned
    stop.pop("delay", None)
    stop.pop("prognosis", None)

    if prognosis is not None:
        stop["prognosis"] = {"departure": prognosis}

    if cancelled:
        entry["cancelled"] = True
        stop["cancelled"] = True
    else:
        entry.pop("cancelled", None)
        stop.pop("cancelled", None)

    return entry


def _normalize(
    stationboard: Any,
    station: Station,
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[Departure]:
    """Normalize entries through the real normalizer."""
    normalizer = DepartureNormalizer(now=(lambda: now) if now is not None else None)
    return normalizer.normalize(stationboard.payload(*entries), station)


# ---------------------------------------------------------------------------
# REQ-003: UTC conversion
# ---------------------------------------------------------------------------


def test_normalize_converts_winter_offset_to_utc_z(stationboard, stations):
    """REQ-003: '2025-03-04T08:15:00+0100' becomes '2025-03-04T07:15:00Z'."""
    station = _st_gallen(stations)
    entry = _raw_entry(stationboard, planned="2025-03-04T08:15:00+0100")

    departures = _normalize(stationboard, station, [entry])

    assert len(departures) == 1
    departure = departures[0]
    assert departure.planned_departure == datetime(2025, 3, 4, 7, 15, tzinfo=UTC)
    assert departure.planned_departure.utcoffset() == timedelta(0)
    assert DepartureNormalizer.to_utc_iso(departure.planned_departure) == "2025-03-04T07:15:00Z"
    assert departure.station_id == station.id


def test_normalize_first_ambiguous_autumn_hour_to_utc(stationboard, stations):
    """REQ-003: the first 2025-10-26T02:30 occurrence is 2025-10-26T00:30Z."""
    station = _st_gallen(stations)
    entry = _raw_entry(stationboard, planned="2025-10-26T02:30:00+0200")

    departures = _normalize(stationboard, station, [entry])

    assert len(departures) == 1
    assert DepartureNormalizer.to_utc_iso(departures[0].planned_departure) == "2025-10-26T00:30:00Z"


def test_normalize_second_ambiguous_autumn_hour_to_utc_and_keep_distinct(stationboard, stations):
    """REQ-003: the second 2025-10-26T02:30 occurrence is 01:30Z and distinct."""
    station = _st_gallen(stations)
    first_occurrence = _raw_entry(stationboard, planned="2025-10-26T02:30:00+0200")
    second_occurrence = _raw_entry(stationboard, planned="2025-10-26T02:30:00+0100")

    departures = _normalize(
        stationboard,
        station,
        [first_occurrence, second_occurrence],
    )

    assert len(departures) == 2
    assert {
        DepartureNormalizer.to_utc_iso(departure.planned_departure)
        for departure in departures
    } == {"2025-10-26T00:30:00Z", "2025-10-26T01:30:00Z"}
    assert len({departure.identity_key() for departure in departures}) == 2


def test_normalize_midnight_rollover_uses_previous_utc_date(stationboard, stations):
    """REQ-003: 2025-03-04T00:05+0100 is 2025-03-03T23:05Z, also at poll time."""
    station = _st_gallen(stations)
    poll_time = datetime(2025, 3, 3, 23, 55, tzinfo=UTC)
    entry = _raw_entry(stationboard, planned="2025-03-04T00:05:00+0100")

    departures = _normalize(stationboard, station, [entry], now=poll_time)

    assert len(departures) == 1
    assert departures[0].planned_departure == datetime(2025, 3, 3, 23, 5, tzinfo=UTC)
    assert DepartureNormalizer.to_utc_iso(departures[0].planned_departure) == "2025-03-03T23:05:00Z"


def test_normalize_spring_forward_uses_explicit_summer_offset(stationboard, stations):
    """REQ-003/REQ-029: a spring-forward CEST departure is converted to UTC."""
    station = _st_gallen(stations)
    entry = _raw_entry(stationboard, planned="2025-03-30T03:30:00+0200")

    departures = _normalize(stationboard, station, [entry])

    assert len(departures) == 1
    assert DepartureNormalizer.to_utc_iso(departures[0].planned_departure) == "2025-03-30T01:30:00Z"


def test_to_utc_iso_always_emits_z_suffix():
    """REQ-003: the serializer emits ISO-8601 UTC with a Z suffix for any offset."""
    cases = [
        (datetime(2025, 3, 4, 8, 15, tzinfo=CET), "2025-03-04T07:15:00Z"),
        (datetime(2025, 7, 8, 9, 10, tzinfo=CEST), "2025-07-08T07:10:00Z"),
        (datetime(2025, 3, 4, 7, 15, tzinfo=UTC), "2025-03-04T07:15:00Z"),
        (
            datetime(2025, 3, 4, 12, 45, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "2025-03-04T07:15:00Z",
        ),
    ]

    for value, expected in cases:
        serialized = DepartureNormalizer.to_utc_iso(value)
        assert serialized == expected
        assert serialized.endswith("Z")
        assert "+" not in serialized


# ---------------------------------------------------------------------------
# REQ-004: delay from prognosis
# ---------------------------------------------------------------------------


def test_compute_delay_returns_seconds_between_planned_and_prognosis():
    """REQ-004: a prognosis three minutes later yields delay_seconds 180."""
    planned = datetime(2025, 3, 4, 8, 15, tzinfo=CET)
    prognosis = datetime(2025, 3, 4, 8, 18, tzinfo=CET)

    assert DepartureNormalizer.compute_delay(planned, prognosis) == 180


def test_compute_delay_returns_none_when_prognosis_missing():
    """REQ-004: no prognosis means a null delay."""
    planned = datetime(2025, 3, 4, 8, 15, tzinfo=CET)

    assert DepartureNormalizer.compute_delay(planned, None) is None


def test_derive_has_real_time_requires_prognosis():
    """REQ-004: has_real_time is true only when a prognosis exists."""
    prognosis = datetime(2025, 3, 4, 8, 18, tzinfo=CET)

    assert DepartureNormalizer.derive_has_real_time(prognosis, False) is True
    assert DepartureNormalizer.derive_has_real_time(None, False) is False


def test_normalize_prognosis_sets_delay_and_real_time_flag(stationboard, stations):
    """REQ-004: a prognosis yields delay_seconds 180 and has_real_time true."""
    station = _st_gallen(stations)
    entry = _raw_entry(
        stationboard,
        planned="2025-03-04T08:15:00+0100",
        prognosis="2025-03-04T08:18:00+0100",
    )

    departures = _normalize(stationboard, station, [entry])

    assert len(departures) == 1
    departure = departures[0]
    assert departure.delay_seconds == 180
    assert departure.has_real_time is True
    assert departure.expected_departure == datetime(2025, 3, 4, 7, 18, tzinfo=UTC)


def test_normalize_absent_or_null_prognosis_yields_null_delay(stationboard, stations):
    """REQ-004/REQ-029: absent and explicit-null prognoses give null delay."""
    station = _st_gallen(stations)

    absent = _raw_entry(
        stationboard,
        planned="2025-03-04T08:15:00+0100",
        prognosis=None,
    )
    explicit_null = _raw_entry(
        stationboard,
        planned="2025-03-04T08:45:00+0100",
        prognosis=None,
    )
    explicit_null["stop"]["prognosis"] = None

    departures = _normalize(stationboard, station, [absent, explicit_null])

    assert len(departures) == 2
    for departure in departures:
        assert departure.delay_seconds is None
        assert departure.has_real_time is False
        assert departure.expected_departure is None


# ---------------------------------------------------------------------------
# REQ-005: cancelled departures
# ---------------------------------------------------------------------------


def test_normalize_preserves_cancelled_flag(stationboard, stations):
    """REQ-005/REQ-029: an upstream cancelled departure stays cancelled."""
    station = _st_gallen(stations)
    entry = _raw_entry(
        stationboard,
        planned="2025-03-04T08:15:00+0100",
        cancelled=True,
    )

    departures = _normalize(stationboard, station, [entry])

    assert len(departures) == 1
    departure = departures[0]
    assert departure.cancelled is True
    assert departure.is_cancelled() is True


# ---------------------------------------------------------------------------
# REQ-006: deduplication identity
# ---------------------------------------------------------------------------


def test_identity_key_uses_utc_planned_instant(departure_factory):
    """REQ-006: the same instant in CET and UTC produces one identity key."""
    cet_value = departure_factory(
        planned=datetime(2030, 1, 7, 8, 10, tzinfo=CET),
        departure_id="first",
    )
    utc_value = departure_factory(
        planned=datetime(2030, 1, 7, 7, 10, tzinfo=UTC),
        departure_id="second",
    )

    assert cet_value.planned_departure == utc_value.planned_departure
    assert cet_value.identity_key() == utc_value.identity_key()


def test_identity_key_ignores_prognosis_and_cancelled_state(departure_factory):
    """REQ-006: identity depends only on station, line, destination and planned UTC."""
    planned = datetime(2030, 1, 7, 8, 10, tzinfo=UTC)

    first = departure_factory(
        planned=planned,
        departure_id="first",
        delay_seconds=0,
        cancelled=False,
    )
    second = departure_factory(
        planned=planned,
        departure_id="second",
        delay_seconds=300,
        cancelled=True,
    )

    assert first.identity_key() == second.identity_key()


@pytest.mark.parametrize(
    "overrides",
    [
        {"station_id": "wil-sg"},
        {"line": "IC 1"},
        {"destination": "Zurich"},
    ],
)
def test_identity_key_changes_when_a_key_field_changes(departure_factory, overrides):
    """REQ-006: station id, line and destination are part of the identity."""
    planned = datetime(2030, 1, 7, 8, 10, tzinfo=UTC)

    base = departure_factory(planned=planned)
    other = departure_factory(planned=planned, **overrides)

    assert base.identity_key() != other.identity_key()


def test_identity_key_differs_for_departures_ten_minutes_apart(departure_factory):
    """REQ-006: two departures to the same destination ten minutes apart stay distinct."""
    first_planned = datetime(2030, 1, 7, 8, 10, tzinfo=UTC)
    second_planned = first_planned + timedelta(minutes=10)

    first = departure_factory(planned=first_planned)
    second = departure_factory(planned=second_planned)

    assert first.identity_key() != second.identity_key()


def test_reingested_departure_with_changed_prognosis_keeps_identity_key(
    stationboard, stations
):
    """REQ-006: a later poll with a new prognosis updates the same identity."""
    station = _st_gallen(stations)
    normalizer = DepartureNormalizer()

    first_poll = normalizer.normalize(
        stationboard.payload(
            _raw_entry(
                stationboard,
                planned="2025-03-04T08:15:00+0100",
                prognosis="2025-03-04T08:18:00+0100",
            )
        ),
        station,
    )[0]
    second_poll = normalizer.normalize(
        stationboard.payload(
            _raw_entry(
                stationboard,
                planned="2025-03-04T08:15:00+0100",
                prognosis="2025-03-04T08:25:00+0100",
            )
        ),
        station,
    )[0]

    assert first_poll.identity_key() == second_poll.identity_key()
    assert first_poll.delay_seconds == 180
    assert second_poll.delay_seconds == 600


# ---------------------------------------------------------------------------
# REQ-003 / REQ-004: a real recorded stationboard response
# ---------------------------------------------------------------------------


def test_normalize_real_recorded_stgallen_stationboard():
    """REQ-003/REQ-004: a real recording normalizes to 30 UTC departures."""
    recording_path = (
        Path(__file__).resolve().parents[1]
        / "recordings"
        / "stationboard_stgallen_2026-11-29.json"
    )
    raw = json.loads(recording_path.read_text(encoding="utf-8"))
    station = Station(id="gss", name="St. Gallen", upstream_id="8506302")

    departures = DepartureNormalizer().normalize(raw, station)

    assert len(departures) == 30
    assert len({departure.identity_key() for departure in departures}) == 30
    assert sum(1 for departure in departures if departure.delay_seconds is not None) == 11

    first = departures[0]
    assert first.line == "SN22"
    assert first.destination == "Winterthur"
    assert first.planned_departure == datetime(2026, 11, 29, 0, 40, tzinfo=UTC)
    assert first.delay_seconds == 0

    entries = raw["stationboard"]
    assert len(entries) == len(departures)
    for entry, departure in zip(entries, departures):
        expected_line = f"{entry.get('category') or ''}{entry.get('number') or ''}"
        assert departure.line == expected_line
        assert departure.line != entry.get("name")
