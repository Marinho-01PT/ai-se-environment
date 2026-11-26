from __future__ import annotations

import logging
import random
import threading
import time

logger = logging.getLogger(__name__)


class BackoffCircuitBreaker:
    """Per-station exponential backoff and circuit breaker.

    The breaker keeps independent state for every station so that one failing
    station neither blocks nor slows down the polling of another station
    (REQ-011).

    Circuit states:

    * ``closed``    -- requests are allowed and consecutive failures are counted.
    * ``open``      -- requests are rejected until ``open_seconds`` have elapsed.
    * ``half_open`` -- exactly one probe request is allowed. A successful probe
                       closes the circuit; a failed probe opens it again for
                       another ``open_seconds`` interval (REQ-010).

    Backoff delays start at one second, double per attempt, are capped at sixty
    seconds and receive a random jitter of plus or minus twenty percent
    (REQ-009).  Because the capped base may be jittered upwards, the largest
    possible delay is 72 seconds.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int = 5,
        open_seconds: int = 60,
        initial_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        jitter_ratio: float = 0.2,
    ) -> None:
        """Create a breaker with the configured thresholds and backoff values.

        Args:
            failure_threshold: Consecutive failures that open the circuit.
            open_seconds: Time in seconds the circuit remains open before one
                probe request is permitted.
            initial_backoff_seconds: First retry delay, doubled per attempt.
            max_backoff_seconds: Maximum base delay before jitter is applied.
            jitter_ratio: Fractional random jitter around the base delay.
        """
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if open_seconds < 0:
            raise ValueError("open_seconds must not be negative")
        if initial_backoff_seconds <= 0:
            raise ValueError("initial_backoff_seconds must be positive")
        if max_backoff_seconds < initial_backoff_seconds:
            raise ValueError(
                "max_backoff_seconds must be greater than or equal to "
                "initial_backoff_seconds"
            )
        if not 0.0 <= jitter_ratio <= 1.0:
            raise ValueError("jitter_ratio must be between 0 and 1")

        self.failure_threshold = int(failure_threshold)
        self.open_seconds = int(open_seconds)
        self.initial_backoff_seconds = float(initial_backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self.jitter_ratio = float(jitter_ratio)

        # Per-station breaker state, exposed as documented in the class model.
        self.consecutive_failures: dict[str, int] = {}
        self.state: dict[str, str] = {}
        self.opened_at: dict[str, float] = {}
        self.probe_in_flight: dict[str, bool] = {}

        # The ingest service uses asyncio, but the breaker itself is a small
        # synchronous object and may also be exercised from tests or helper
        # threads.  A re-entrant lock keeps state transitions atomic.
        self._lock = threading.RLock()

    @staticmethod
    def _now() -> float:
        """Return the monotonic clock used for circuit timing."""
        return time.monotonic()

    def _station_state_locked(self, station_id: str) -> str:
        """Return the station state, initializing new stations as closed."""
        state = self.state.get(station_id)
        if state is None:
            state = self.CLOSED
            self.state[station_id] = state
        self.consecutive_failures.setdefault(station_id, 0)
        self.probe_in_flight.setdefault(station_id, False)
        return state

    def allow_request(self, station_id: str) -> bool:
        """Return whether a request may be sent for ``station_id`` now.

        A closed circuit always allows the request.  An open circuit rejects
        requests until its cooldown has elapsed.  When the cooldown expires the
        circuit becomes half-open and exactly one probe request is allowed
        (REQ-010).  Other stations are completely independent (REQ-011).
        """
        with self._lock:
            state = self._station_state_locked(station_id)
            now = self._now()

            if state == self.CLOSED:
                return True

            if state == self.OPEN:
                opened_at = self.opened_at.get(station_id)
                if opened_at is None:
                    # Defensive recovery for manually manipulated state.
                    opened_at = now
                    self.opened_at[station_id] = opened_at

                if now - opened_at < self.open_seconds:
                    return False

                # The cooldown has elapsed: permit a single probe request.
                self.state[station_id] = self.HALF_OPEN
                self.probe_in_flight[station_id] = False
                state = self.HALF_OPEN
                logger.info(
                    "Circuit half-open for station %s; sending one probe request",
                    station_id,
                )

            if state == self.HALF_OPEN:
                if self.probe_in_flight.get(station_id, False):
                    return False
                self.probe_in_flight[station_id] = True
                return True

            # Unknown states are treated as closed rather than blocking a
            # healthy station forever.
            self.state[station_id] = self.CLOSED
            self.probe_in_flight[station_id] = False
            self.consecutive_failures[station_id] = 0
            return True

    def record_success(self, station_id: str) -> None:
        """Record a successful request and close/reset the station circuit."""
        with self._lock:
            previous_state = self._station_state_locked(station_id)
            self.state[station_id] = self.CLOSED
            self.consecutive_failures[station_id] = 0
            self.probe_in_flight[station_id] = False
            self.opened_at.pop(station_id, None)

            if previous_state != self.CLOSED:
                logger.info(
                    "Circuit closed for station %s after successful request",
                    station_id,
                )

    def record_failure(self, station_id: str) -> None:
        """Record a failed request and open the circuit after five failures.

        Five consecutive failures open the circuit for ``open_seconds``
        (REQ-010).  A failed half-open probe also re-opens the circuit.  A
        failure recorded while the circuit is already open does not extend the
        cooldown, because no new normal request should have been sent.
        """
        with self._lock:
            state = self._station_state_locked(station_id)
            now = self._now()

            if state == self.OPEN:
                # Late completion from a request issued before the circuit
                # opened.  Keep the original cooldown deadline.
                self.probe_in_flight[station_id] = False
                return

            failures = self.consecutive_failures.get(station_id, 0) + 1
            self.consecutive_failures[station_id] = failures
            self.probe_in_flight[station_id] = False

            if state == self.HALF_OPEN:
                self.state[station_id] = self.OPEN
                self.opened_at[station_id] = now
                logger.warning(
                    "Probe request failed for station %s; circuit re-opened "
                    "for %s seconds",
                    station_id,
                    self.open_seconds,
                )
                return

            if failures >= self.failure_threshold:
                self.state[station_id] = self.OPEN
                self.opened_at[station_id] = now
                logger.warning(
                    "Circuit opened for station %s after %s consecutive "
                    "failures; cooldown %s seconds",
                    station_id,
                    failures,
                    self.open_seconds,
                )

    def next_delay(self, attempt: int) -> float:
        """Return the jittered exponential backoff delay for an attempt.

        ``attempt`` is one-based: the first retry uses approximately one
        second, the second approximately two seconds, the third approximately
        four seconds, and so on.  The base delay is capped at sixty seconds
        before applying jitter of plus or minus twenty percent, keeping every
        delay below 72 seconds (REQ-009).
        """
        step = max(1, int(attempt))
        exponent = min(step - 1, 60)
        base = min(
            self.max_backoff_seconds,
            self.initial_backoff_seconds * (2.0**exponent),
        )
        jitter_factor = random.uniform(
            1.0 - self.jitter_ratio,
            1.0 + self.jitter_ratio,
        )
        return base * jitter_factor
