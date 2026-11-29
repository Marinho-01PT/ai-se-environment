"""Environment driven configuration for the OstschweizLive services.

The API container and the ingest container share this package but run separate
processes (``python -m ostschweiz_live api`` / ``python -m ostschweiz_live ingest``).
Everything that differs between environments (database, Redis, station list,
poll interval, retention windows) is read from environment variables here so that
``docker compose up`` works on a clean machine without code changes (REQ-026) and
so that the station list can be swapped by editing a mounted file (REQ-027).

Requirement mapping:
- REQ-001: ``poll_interval_seconds`` defaults to 30 seconds.
- REQ-026: production defaults point at the compose service names (postgres/redis).
- REQ-027: ``station_config_path`` points at the mounted station configuration file.
- NFR-007: defaults are cheap enough to boot the whole stack on 2 vCPU / 4 GB.
- NFR-009: ``departure_retention_days`` (7) and ``aggregate_retention_days`` (90).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

# Paths are always derived from this file so nothing is hard-coded absolutely.
PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent

VALID_MODES: tuple[str, ...] = ("api", "ingest")

DEFAULT_HOST = "0.0.0.0"
DEFAULT_API_PORT = 8000
DEFAULT_INGEST_PORT = 8001

# Production defaults used by docker compose (service names, not localhost).
DEFAULT_DATABASE_URL = "postgresql://ostschweiz:ostschweiz@postgres:5432/ostschweiz"
DEFAULT_REDIS_URL = "redis://redis:6379/0"
DEFAULT_STATION_CONFIG_PATH = PACKAGE_DIR / "config" / "stations.json"
DEFAULT_UPSTREAM_BASE_URL = "https://transport.opendata.ch/v1/stationboard"

# REQ-001: one poll per station every 30 seconds.
DEFAULT_POLL_INTERVAL_SECONDS = 30
# NFR-009: run the retention task hourly unless configured otherwise.
DEFAULT_RETENTION_INTERVAL_SECONDS = 3600
# NFR-009: departure rows 7 days, hourly aggregates 90 days.
DEFAULT_DEPARTURE_RETENTION_DAYS = 7
DEFAULT_AGGREGATE_RETENTION_DAYS = 90
# REQ-002: the stationboard request timeout is 10 seconds.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0

SQLITE_FALLBACK_FILENAME = "ostschweiz_live.db"

_ALLOWED_DATABASE_SCHEMES = ("postgres", "postgresql", "sqlite")


def sqlite_fallback_url(filename: str = SQLITE_FALLBACK_FILENAME) -> str:
    """Return a ``sqlite:///`` URL next to the package for offline runs.

    The API and ingest containers always use Postgres, but the test suite and
    local debugging can run against a single SQLite file (NFR-006: tests must
    run without internet access and without extra infrastructure).
    """
    return f"sqlite:///{(PROJECT_DIR / filename).as_posix()}"


def _read_str(
    env: Mapping[str, str],
    name: str,
    default: str,
    *,
    allow_empty: bool = False,
) -> str:
    """Read a string environment variable, falling back to ``default``."""
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip()
    if not value and not allow_empty:
        return default
    return value


def _read_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    """Read an integer environment variable with range validation."""
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:  # pragma: no cover - defensive branch
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


def _read_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: Optional[float] = None,
) -> float:
    """Read a float environment variable with range validation."""
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:  # pragma: no cover - defensive branch
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


@dataclass(frozen=True)
class Settings:
    """Immutable runtime configuration shared by both service containers."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_API_PORT
    mode: str = "api"
    database_url: str = DEFAULT_DATABASE_URL
    redis_url: str = DEFAULT_REDIS_URL
    station_config_path: str = str(DEFAULT_STATION_CONFIG_PATH)
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    retention_interval_seconds: int = DEFAULT_RETENTION_INTERVAL_SECONDS
    departure_retention_days: int = DEFAULT_DEPARTURE_RETENTION_DAYS
    aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS
    upstream_base_url: str = DEFAULT_UPSTREAM_BASE_URL
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        """Validate the configuration eagerly so containers fail fast (NFR-007)."""
        if self.mode not in VALID_MODES:
            raise ValueError(
                f"MODE must be one of {VALID_MODES}, got {self.mode!r}"
            )
        if not 1 <= self.port <= 65535:
            raise ValueError(f"PORT must be between 1 and 65535, got {self.port}")
        if not self.database_url:
            raise ValueError("DATABASE_URL must not be empty")
        scheme = (
            self.database_url.split("://", 1)[0].lower()
            if "://" in self.database_url
            else ""
        )
        if scheme not in _ALLOWED_DATABASE_SCHEMES:
            raise ValueError(
                "DATABASE_URL must use a postgresql:// or sqlite:/// URL, "
                f"got {self.database_url!r}"
            )
        # REQ-001: the poll interval is the core contract of the ingest service.
        if self.poll_interval_seconds <= 0:
            raise ValueError(
                "POLL_INTERVAL_SECONDS must be positive, "
                f"got {self.poll_interval_seconds}"
            )
        if self.retention_interval_seconds <= 0:
            raise ValueError(
                "RETENTION_INTERVAL_SECONDS must be positive, "
                f"got {self.retention_interval_seconds}"
            )
        # NFR-009: both retention windows must be usable cutoffs.
        if self.departure_retention_days <= 0:
            raise ValueError(
                "DEPARTURE_RETENTION_DAYS must be positive, "
                f"got {self.departure_retention_days}"
            )
        if self.aggregate_retention_days <= 0:
            raise ValueError(
                "AGGREGATE_RETENTION_DAYS must be positive, "
                f"got {self.aggregate_retention_days}"
            )
        if self.request_timeout_seconds <= 0:
            raise ValueError(
                "REQUEST_TIMEOUT_SECONDS must be positive, "
                f"got {self.request_timeout_seconds}"
            )

    # ------------------------------------------------------------------
    # Convenience accessors used by the wiring / services.
    # ------------------------------------------------------------------
    @property
    def is_api(self) -> bool:
        """True when this process runs the read-only API container (REQ-013..020)."""
        return self.mode == "api"

    @property
    def is_ingest(self) -> bool:
        """True when this process runs the polling ingest container (REQ-001)."""
        return self.mode == "ingest"

    @property
    def uses_postgres(self) -> bool:
        """True when the configured database URL targets Postgres (REQ-007)."""
        return self.database_url.split("://", 1)[0].lower() in ("postgres", "postgresql")

    @property
    def uses_sqlite(self) -> bool:
        """True when the configured database URL targets the SQLite fallback."""
        return self.database_url.split("://", 1)[0].lower() == "sqlite"

    @property
    def redis_enabled(self) -> bool:
        """True when a Redis Pub/Sub bus is configured (REQ-008, REQ-018).

        An empty ``REDIS_URL`` selects the in-process bus used by tests and by
        single-process local runs.
        """
        return bool(self.redis_url)

    @property
    def station_config_file(self) -> Path:
        """The station configuration file as a :class:`~pathlib.Path` (REQ-027)."""
        return Path(self.station_config_path)

    # ------------------------------------------------------------------
    # Construction.
    # ------------------------------------------------------------------
    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        mode: Optional[str] = None,
    ) -> "Settings":
        """Build :class:`Settings` from environment variables (REQ-026, REQ-027).

        ``env`` defaults to :data:`os.environ`. An explicit ``mode`` argument
        (the ``api`` / ``ingest`` CLI argument of ``python -m ostschweiz_live``)
        takes precedence over the ``MODE`` environment variable.
        """
        source: Mapping[str, str] = os.environ if env is None else env

        resolved_mode = (mode or _read_str(source, "MODE", "api")).strip().lower()
        if resolved_mode not in VALID_MODES:
            raise ValueError(
                f"MODE must be one of {VALID_MODES}, got {resolved_mode!r}"
            )

        default_port = (
            DEFAULT_API_PORT if resolved_mode == "api" else DEFAULT_INGEST_PORT
        )
        # An empty REDIS_URL is meaningful: it selects the in-process bus.
        redis_url = _read_str(source, "REDIS_URL", DEFAULT_REDIS_URL, allow_empty=True)

        return cls(
            host=_read_str(source, "HOST", DEFAULT_HOST),
            port=_read_int(source, "PORT", default_port, minimum=1, maximum=65535),
            mode=resolved_mode,
            database_url=_read_str(source, "DATABASE_URL", DEFAULT_DATABASE_URL),
            redis_url=redis_url,
            station_config_path=_read_str(
                source,
                "STATION_CONFIG_PATH",
                str(DEFAULT_STATION_CONFIG_PATH),
            ),
            poll_interval_seconds=_read_int(
                source,
                "POLL_INTERVAL_SECONDS",
                DEFAULT_POLL_INTERVAL_SECONDS,
                minimum=1,
            ),
            retention_interval_seconds=_read_int(
                source,
                "RETENTION_INTERVAL_SECONDS",
                DEFAULT_RETENTION_INTERVAL_SECONDS,
                minimum=1,
            ),
            departure_retention_days=_read_int(
                source,
                "DEPARTURE_RETENTION_DAYS",
                DEFAULT_DEPARTURE_RETENTION_DAYS,
                minimum=1,
            ),
            aggregate_retention_days=_read_int(
                source,
                "AGGREGATE_RETENTION_DAYS",
                DEFAULT_AGGREGATE_RETENTION_DAYS,
                minimum=1,
            ),
            upstream_base_url=_read_str(
                source,
                "UPSTREAM_BASE_URL",
                DEFAULT_UPSTREAM_BASE_URL,
            ),
            request_timeout_seconds=_read_float(
                source,
                "REQUEST_TIMEOUT_SECONDS",
                DEFAULT_REQUEST_TIMEOUT_SECONDS,
                minimum=0.001,
            ),
        )


def get_settings(
    env: Optional[Mapping[str, str]] = None,
    *,
    mode: Optional[str] = None,
) -> Settings:
    """Return :class:`Settings` built from ``env`` (defaults to ``os.environ``)."""
    return Settings.from_env(env, mode=mode)
