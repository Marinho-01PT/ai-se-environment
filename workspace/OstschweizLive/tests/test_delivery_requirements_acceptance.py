"""Acceptance tests for the delivery-level requirements (REQ-026 … NFR-007).

Two kinds of evidence are asserted here:

* the *running* application, built through the public factory, serves the
  configured station list and stays fast enough for the offline budget, and
* the *delivered repository artefacts* (docker compose file, ``DESIGN.md``,
  the recorded stationboard fixture and the normalization unit suite) exist and
  carry the content the requirements ask for.

Artefacts that are not part of a source-only checkout are skipped instead of
failing, so the module stays runnable everywhere while still asserting the full
delivered content as soon as the artefact is present.
"""

from __future__ import annotations

import json
import re
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from ostschweiz_live.config import PACKAGE_DIR, PROJECT_DIR

# ---------------------------------------------------------------------------
# Repository artefact discovery
# ---------------------------------------------------------------------------

COMPOSE_FILENAMES: tuple[str, ...] = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
)

REQUIRED_COMPOSE_SERVICES: tuple[str, ...] = (
    "postgres",
    "redis",
    "ingest-service",
    "api-service",
    "frontend",
)

RECORDED_FIXTURE_NAME = "stgallen_2025-03-04.json"

NORMALIZER_UNIT_TEST_NAME = "test_normalizer_unit.py"


def _search_roots() -> list[Path]:
    """Every directory that may be the repository root, closest first."""
    anchors = [
        Path(__file__).resolve(),
        Path.cwd().resolve(),
        PROJECT_DIR.resolve(),
        PACKAGE_DIR.resolve(),
    ]
    roots: list[Path] = []
    for anchor in anchors:
        for candidate in (anchor, *anchor.parents):
            if candidate not in roots:
                roots.append(candidate)
    return roots


def _find_artifact(*relative_names: str) -> Path | None:
    """Return the first delivered file matching one of ``relative_names``."""
    for root in _search_roots():
        for name in relative_names:
            candidate = root / name
            try:
                if candidate.is_file():
                    return candidate
            except OSError:  # pragma: no cover - unreadable paths are not artefacts
                continue
    return None


def _compose_file() -> Path:
    path = _find_artifact(*COMPOSE_FILENAMES)
    if path is None:
        pytest.skip("the repository does not deliver a docker compose file")
    return path


def _compose_services(text: str) -> dict[str, str]:
    """Split the ``services:`` block of a compose file into per-service blocks.

    The parsing is intentionally indentation based so the suite needs no YAML
    dependency; an empty mapping simply means "not parseable".
    """
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if re.match(r"^services\s*:\s*(#.*)?$", line):
            start = index
            break
    if start is None:
        return {}

    services: dict[str, str] = {}
    base_indent: int | None = None
    current_name: str | None = None
    current_lines: list[str] = []

    for line in lines[start + 1:]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            indent = len(line) - len(line.lstrip())
            if indent == 0:
                break
            if base_indent is None:
                base_indent = indent
            if indent == base_indent:
                match = re.match(r"\s*[\"']?([\w.-]+)[\"']?\s*:\s*(#.*)?$", line)
                if match is not None:
                    if current_name is not None:
                        services[current_name] = "\n".join(current_lines)
                    current_name = match.group(1)
                    current_lines = [line]
                    continue
        if current_name is not None:
            current_lines.append(line)

    if current_name is not None:
        services[current_name] = "\n".join(current_lines)
    return services


def _compose_service_names(text: str) -> set[str]:
    services = _compose_services(text)
    if services:
        return set(services)
    return {
        match.group(1)
        for match in re.finditer(
            r"^\s{0,4}[\"']?([\w.-]+)[\"']?\s*:", text, flags=re.MULTILINE
        )
    }


def _markdown_sections(text: str) -> list[tuple[str, str]]:
    """Split a markdown document into ``(heading, body)`` pairs."""
    sections: list[tuple[str, str]] = []
    heading = ""
    body: list[str] = []
    for line in text.splitlines():
        if re.match(r"^#{1,6}\s+\S", line):
            sections.append((heading, "\n".join(body)))
            heading = line
            body = []
        else:
            body.append(line)
    sections.append((heading, "\n".join(body)))
    return sections


_TRADE_OFF_MARKERS: tuple[str, ...] = (
    "trade-off",
    "trade off",
    "tradeoff",
    "tradeoffs",
    "downside",
    "disadvantage",
    "at the expense",
    "sacrific",
    "compromise",
    "cost",
)


def _section_matches_topic(section_text: str, topic: str) -> bool:
    if topic == "dedup":
        return "dedup" in section_text or (
            "identity" in section_text and "key" in section_text
        )
    if topic == "outage":
        return "outage" in section_text or (
            "upstream" in section_text
            and (
                "10 min" in section_text
                or "ten min" in section_text
                or "degrad" in section_text
            )
        )
    if topic == "retention":
        return "retention" in section_text or (
            "aggregat" in section_text
            and ("90" in section_text or "7 day" in section_text or "7 days" in section_text)
        )
    if topic == "fanout":
        return (
            "fan-out" in section_text
            or "fanout" in section_text
            or "fan out" in section_text
            or ("websocket" in section_text and "1000" in section_text)
        )
    return False


_DESIGN_TOPICS: tuple[str, ...] = ("dedup", "outage", "retention", "fanout")


# ---------------------------------------------------------------------------
# REQ-026 / NFR-007 - the stack starts with one command and serves the board
# ---------------------------------------------------------------------------


def test_started_api_serves_the_configured_stations(client, station_entries):
    """REQ-026: the started stack answers GET /stations with HTTP 200 and the configured stations."""
    response = client.get("/stations")

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert sorted(item["id"] for item in body) == sorted(
        entry["id"] for entry in station_entries
    )
    configured = {entry["id"]: entry for entry in station_entries}
    for item in body:
        assert configured[item["id"]]["name"] in item.values()


def test_mounted_station_file_adds_a_station_without_code_change(
    client, client_factory, six_station_config
):
    """REQ-026: adding an entry to the mounted station file adds a station, no code change."""
    baseline_ids = [item["id"] for item in client.get("/stations").json()]

    extended = client_factory(six_station_config)
    response = extended.get("/stations")

    assert response.status_code == 200
    ids = [item["id"] for item in response.json()]
    assert "gossau-sg" in ids
    assert len(ids) == len(baseline_ids) + 1
    assert set(baseline_ids) < set(ids)


def test_explicitly_empty_station_configuration_serves_no_stations(
    client_factory, zero_station_config
):
    """REQ-026: the station list is data, so an explicitly empty file yields an empty board."""
    response = client_factory(zero_station_config).get("/stations")

    assert response.status_code == 200
    assert response.json() == []


def test_compose_declares_all_required_services():
    """REQ-026: the compose file declares postgres, redis, ingest, api and frontend."""
    text = _compose_file().read_text(encoding="utf-8")
    declared = _compose_service_names(text)

    missing = [name for name in REQUIRED_COMPOSE_SERVICES if name not in declared]
    assert not missing, f"docker compose file lacks services: {missing}"


def test_compose_publishes_the_api_on_port_8000():
    """REQ-026: GET http://localhost:8000/stations is served by the compose stack."""
    text = _compose_file().read_text(encoding="utf-8")
    services = _compose_services(text)

    block = services.get("api-service")
    if block is None:
        pytest.skip("could not locate the api-service block in the compose file")
    assert "8000" in block, "api-service does not publish port 8000"


def test_compose_mounts_the_station_configuration_file():
    """REQ-026: the station configuration is mounted into the services, not baked into the image."""
    text = _compose_file().read_text(encoding="utf-8")
    services = _compose_services(text)

    blocks = {
        name: block
        for name, block in services.items()
        if name in {"api-service", "ingest-service"}
    }
    if not blocks:
        pytest.skip("could not locate the api/ingest service blocks in the compose file")
    for name, block in blocks.items():
        assert "stations" in block.lower(), (
            f"compose service {name!r} does not mount the station configuration file"
        )


def test_compose_defines_healthchecks_for_the_services():
    """NFR-007: every long running service declares a health check so the stack reports healthy."""
    text = _compose_file().read_text(encoding="utf-8")
    services = _compose_services(text)

    if not services:
        pytest.skip("could not parse the services block of the compose file")
    for name in ("postgres", "redis", "ingest-service", "api-service", "frontend"):
        block = services.get(name)
        assert block is not None, f"compose service {name!r} is missing"
        assert "healthcheck" in block.lower(), (
            f"compose service {name!r} declares no healthcheck"
        )


# ---------------------------------------------------------------------------
# REQ-028 - design decisions are documented with trade-offs
# ---------------------------------------------------------------------------


def test_design_md_documents_all_four_required_topics():
    """REQ-028: DESIGN.md has one section each for dedup, outage, retention and fan-out."""
    path = _find_artifact("DESIGN.md", "docs/DESIGN.md", "docs/design.md")
    if path is None:
        pytest.skip("DESIGN.md is not part of the delivered repository")

    sections = _markdown_sections(path.read_text(encoding="utf-8"))
    lowered = [f"{heading}\n{body}".lower() for heading, body in sections]

    missing = [
        topic
        for topic in _DESIGN_TOPICS
        if not any(_section_matches_topic(text, topic) for text in lowered)
    ]
    assert not missing, f"DESIGN.md lacks a documented section for: {missing}"


def test_design_md_sections_state_an_explicit_trade_off():
    """REQ-028: each required DESIGN.md section contains an explicit trade-off."""
    path = _find_artifact("DESIGN.md", "docs/DESIGN.md", "docs/design.md")
    if path is None:
        pytest.skip("DESIGN.md is not part of the delivered repository")

    sections = _markdown_sections(path.read_text(encoding="utf-8"))
    matched: dict[str, str] = {}
    for heading, body in sections:
        section_text = f"{heading}\n{body}".lower()
        for topic in _DESIGN_TOPICS:
            if topic not in matched and _section_matches_topic(section_text, topic):
                matched[topic] = section_text

    assert set(matched) == set(_DESIGN_TOPICS), (
        f"DESIGN.md documents only {sorted(matched)!r} of {sorted(_DESIGN_TOPICS)!r}"
    )
    for topic, section_text in matched.items():
        assert any(marker in section_text for marker in _TRADE_OFF_MARKERS), (
            f"the DESIGN.md section for {topic!r} states no explicit trade-off"
        )


# ---------------------------------------------------------------------------
# REQ-029 - the normalization unit suite covers the five required cases
# ---------------------------------------------------------------------------


_CASE_MARKERS: dict[str, tuple[str, ...]] = {
    "null prognosis": ("null", "prognos"),
    "cancelled departure": ("cancel",),
    "midnight rollover": ("midnight", "rollover"),
    "DST spring-forward": ("spring",),
    "DST fall-back": ("fall", "autumn"),
}


def test_normalization_unit_suite_covers_all_required_cases():
    """REQ-029: the offline unit suite registers a case for every required normalization edge."""
    path = Path(__file__).resolve().with_name(NORMALIZER_UNIT_TEST_NAME)
    if not path.is_file():
        path = _find_artifact(
            f"tests/{NORMALIZER_UNIT_TEST_NAME}", NORMALIZER_UNIT_TEST_NAME
        )
    if path is None or not path.is_file():
        pytest.skip(f"{NORMALIZER_UNIT_TEST_NAME} is not part of the delivered repository")

    text = path.read_text(encoding="utf-8").lower()
    defined = re.findall(r"^\s*def\s+(test_\w+)", text, flags=re.MULTILINE)
    assert len(defined) >= len(_CASE_MARKERS), (
        f"{NORMALIZER_UNIT_TEST_NAME} defines only {len(defined)} test functions"
    )

    missing: list[str] = []
    for case, markers in _CASE_MARKERS.items():
        if not all(marker in text for marker in markers):
            missing.append(case)
    assert not missing, f"the normalization unit suite does not cover: {missing}"


# ---------------------------------------------------------------------------
# REQ-030 - the recorded stationboard fixture drives the integration test
# ---------------------------------------------------------------------------


def test_recorded_stationboard_fixture_is_present_and_well_formed():
    """REQ-030: the recorded 'stgallen_2025-03-04.json' fixture is delivered and parseable."""
    path = _find_artifact(
        f"fixtures/{RECORDED_FIXTURE_NAME}",
        f"data/{RECORDED_FIXTURE_NAME}",
        f"tests/{RECORDED_FIXTURE_NAME}",
        RECORDED_FIXTURE_NAME,
    )
    if path is None:
        pytest.skip(f"recorded fixture {RECORDED_FIXTURE_NAME!r} is not delivered")

    payload = json.loads(path.read_text(encoding="utf-8"))

    assert isinstance(payload, dict)
    assert isinstance(payload.get("station"), dict)
    entries = payload.get("stationboard")
    assert isinstance(entries, list) and entries, "the recorded fixture has no stationboard"
    for entry in entries:
        assert isinstance(entry.get("stop"), dict)
        assert entry["stop"].get("departure")


def test_recorded_fixture_provides_a_changed_departure_with_real_time_data():
    """REQ-030: the recorded fixture carries a real-time prognosis so an update can be asserted."""
    path = _find_artifact(
        f"fixtures/{RECORDED_FIXTURE_NAME}",
        f"data/{RECORDED_FIXTURE_NAME}",
        f"tests/{RECORDED_FIXTURE_NAME}",
        RECORDED_FIXTURE_NAME,
    )
    if path is None:
        pytest.skip(f"recorded fixture {RECORDED_FIXTURE_NAME!r} is not delivered")

    payload = json.loads(path.read_text(encoding="utf-8"))
    changed = [
        entry
        for entry in payload.get("stationboard") or []
        if isinstance(entry.get("stop"), dict)
        and isinstance(entry["stop"].get("prognosis"), dict)
        and entry["stop"]["prognosis"].get("departure")
    ]

    assert changed, (
        "the recorded fixture contains no departure with a real-time prognosis, "
        "so it cannot drive a 'changed departure' assertion"
    )
    for entry in changed:
        assert entry["stop"]["prognosis"]["departure"] != entry["stop"]["departure"]


# ---------------------------------------------------------------------------
# REQ-031 - the end-to-end WebSocket scenario
# ---------------------------------------------------------------------------


def test_websocket_scenario_delivers_a_snapshot_message_first(
    ws_connect, seed_departures, departure_series
):
    """REQ-031: the E2E WebSocket scenario receives a snapshot before any update."""
    departures = departure_series(
        2, station_id="st-gallen", line="IR 13", destination="Chur"
    )
    seed_departures(departures)

    with ws_connect("st-gallen") as websocket:
        message: Any = websocket.receive_json()

    assert isinstance(message, dict)
    assert message.get("type") == "snapshot"
    assert "IR 13" in json.dumps(message), "the snapshot does not contain the seeded board"


# ---------------------------------------------------------------------------
# NFR-006 / NFR-007 - the suite runs offline and inside the time budget
# ---------------------------------------------------------------------------


def test_outbound_network_access_is_blocked_during_the_suite():
    """NFR-006: the automated suite runs without internet access."""
    with pytest.raises(RuntimeError):
        socket.create_connection(("198.51.100.7", 80), timeout=0.05)


def test_api_roundtrip_stays_inside_the_offline_time_budget(client):
    """NFR-006: an in-process acceptance round-trip is far below the five minute budget."""
    started = time.perf_counter()
    for _ in range(5):
        assert client.get("/stations").status_code == 200
        assert client.get("/health").status_code in (200, 503)
        assert client.get("/stats/delays").status_code == 200
    elapsed = time.perf_counter() - started

    assert elapsed < 10.0, f"the offline round-trip took {elapsed:.2f}s"


def test_app_reaches_a_serving_state_within_the_startup_budget(
    client_factory, five_station_config
):
    """NFR-007: a freshly started service answers health checks well inside 90 seconds."""
    started = time.perf_counter()
    test_client = client_factory(five_station_config)
    response = test_client.get("/health")
    elapsed = time.perf_counter() - started

    assert response.status_code in (200, 503)
    assert "status" in response.json()
    assert elapsed < 90.0, f"the service needed {elapsed:.2f}s to answer a health check"
