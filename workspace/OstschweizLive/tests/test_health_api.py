"""Acceptance tests for the health endpoints of both containers (REQ-033)."""

from __future__ import annotations

import pytest

from ostschweiz_live.api.rest import get_health_service
from ostschweiz_live.services.health_service import DependencyProbe, HealthService


class StubProbe(DependencyProbe):
    """A deterministic DependencyProbe with configurable reachability."""

    def __init__(self, *, postgres_ok: bool = True, redis_ok: bool = True) -> None:
        super().__init__(pg_pool=None, redis_client=None)
        self.postgres_ok = postgres_ok
        self.redis_ok = redis_ok

    def ping_postgres(self) -> bool:
        return self.postgres_ok

    def ping_redis(self) -> bool:
        return self.redis_ok


class ExplodingRepository:
    """Fails loudly if a health check accidentally touches the read model."""

    def __getattr__(self, name: str):
        raise AssertionError(
            f"REQ-033: /health must not touch query repository attribute {name!r}"
        )


def _force_health_service(app, service: HealthService) -> None:
    """Make ``app`` use ``service`` for /health.

    The health endpoint may resolve the service either from the shared
    ``app.state.core`` container or via the REST router's dependency.  Cover
    both wiring styles so the test does not depend on an implementation detail.
    """
    state = getattr(app, "state", None)
    if state is not None:
        core = getattr(state, "core", None)
        if core is not None:
            core.health_service = service
        if hasattr(state, "health_service"):
            state.health_service = service

    overrides = getattr(app, "dependency_overrides", None)
    if overrides is not None:
        overrides[get_health_service] = lambda: service


def _dependency_status(body, dependency: str) -> str | None:
    """Extract the reported status of ``dependency`` from a health payload.

    The requirement only fixes the dependency names (postgres, redis) and the
    status words (ok, down); the surrounding JSON shape is an implementation
    detail.  Search the payload for the dependency and return its status.
    """
    aliases = {dependency.lower()}
    if dependency == "postgres":
        aliases.update({"postgresql", "database", "db", "pg"})
    if dependency == "redis":
        aliases.add("cache")

    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            # Shape: [{"name": "postgres", "status": "ok"}, ...]
            node_name = node.get("name") or node.get("dependency")
            if isinstance(node_name, str) and node_name.lower() in aliases:
                status = node.get("status")
                if isinstance(status, str):
                    return status

            for key, value in node.items():
                key_lower = key.lower() if isinstance(key, str) else key
                if key_lower in aliases:
                    if isinstance(value, str):
                        return value
                    if isinstance(value, bool):
                        return "ok" if value else "down"
                    if isinstance(value, dict):
                        status = value.get("status")
                        if isinstance(status, str):
                            return status
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)

    return None


def test_api_health_ok_with_wired_dependencies(client):
    """REQ-033: API GET /health returns 200 and reports postgres and redis ok."""
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert _dependency_status(body, "postgres") == "ok"
    assert _dependency_status(body, "redis") == "ok"


def test_api_health_returns_503_when_redis_down(api_app, client):
    """REQ-033: when Redis is unreachable, GET /health returns 503 and redis is down."""
    service = HealthService(probe=StubProbe(postgres_ok=True, redis_ok=False))
    _force_health_service(api_app, service)

    response = client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert _dependency_status(body, "postgres") == "ok"
    assert _dependency_status(body, "redis") == "down"


def test_ingest_health_ok_with_wired_dependencies(ingest_client):
    """REQ-033: the ingest service exposes GET /health returning 200 when both dependencies are up."""
    response = ingest_client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert _dependency_status(body, "postgres") == "ok"
    assert _dependency_status(body, "redis") == "ok"


def test_ingest_health_returns_503_when_redis_down(ingest_app, ingest_client):
    """REQ-033: the ingest service reports redis down with HTTP 503 when Redis is unreachable."""
    service = HealthService(probe=StubProbe(postgres_ok=True, redis_ok=False))
    _force_health_service(ingest_app, service)

    response = ingest_client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert _dependency_status(body, "postgres") == "ok"
    assert _dependency_status(body, "redis") == "down"


def test_both_health_endpoints_share_the_same_payload_schema(
    api_app, client, ingest_app, ingest_client
):
    """REQ-033: the API and ingest /health endpoints expose the same payload schema."""
    service = HealthService(probe=StubProbe(postgres_ok=True, redis_ok=True))
    _force_health_service(api_app, service)
    _force_health_service(ingest_app, service)

    api_body = client.get("/health").json()
    ingest_body = ingest_client.get("/health").json()

    assert set(api_body) == set(ingest_body)


def test_ingest_health_does_not_touch_query_repositories(ingest_app, ingest_client):
    """REQ-033: /health probes dependencies only and never queries the read model."""
    core = getattr(getattr(ingest_app, "state", None), "core", None)
    if core is None:
        pytest.skip("the ingest app does not expose CoreComponents on app.state")

    core.departure_repository = ExplodingRepository()
    core.delay_stats_repository = ExplodingRepository()

    response = ingest_client.get("/health")

    assert response.status_code == 200
