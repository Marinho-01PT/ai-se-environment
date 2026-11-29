from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from redis import asyncio as redis_asyncio

from ostschweiz_live.domain.normalizer import DepartureNormalizer

logger = logging.getLogger(__name__)

MessageHandler = Callable[[str, dict[str, Any]], Awaitable[None] | None]


class RedisBus:
    """Publish departure changes and fan out Redis Pub/Sub messages.

    The ingest service publishes changed departures on ``station:{station_id}``
    (REQ-008).  The API service subscribes to exactly one Redis channel per
    station and forwards every received message to the registered handler,
    which is normally the :class:`WebSocketHub` fan-out (REQ-018, NFR-001).

    When ``redis_url`` is empty the bus operates in an in-process mode.  This
    keeps unit and integration tests working without a Redis server while
    preserving the same JSON payload shape as the Redis-backed mode.  In local
    mode the logical per-station subscription is still tracked (so that
    ``active_subscriptions`` reflects the connected stations, REQ-020 /
    NFR-001) but delivery is performed directly by :meth:`publish_change`.
    """

    CHANNEL_PREFIX = "station:"

    def __init__(
        self,
        redis_url: str | None = None,
        normalizer: DepartureNormalizer | None = None,
    ) -> None:
        self.redis_url = (redis_url or "").strip()
        self._normalizer = normalizer or DepartureNormalizer()
        self.subscriptions: dict[str, asyncio.Task[None]] = {}
        self._handlers: dict[str, list[MessageHandler]] = {}
        self._client: redis_asyncio.Redis | None = None
        self._client_lock = asyncio.Lock()
        self._subscriptions_lock = asyncio.Lock()

    @property
    def is_local(self) -> bool:
        """Return ``True`` when no Redis URL is configured (in-process bus)."""
        return not self.redis_url

    @property
    def active_subscriptions(self) -> int:
        """Number of active per-station logical subscriptions (NFR-001)."""
        return len(self.subscriptions)

    @staticmethod
    def channel_name(station_id: str) -> str:
        """Return the Redis channel used for a station (REQ-008)."""
        return f"{RedisBus.CHANNEL_PREFIX}{station_id}"

    async def _get_client(self) -> redis_asyncio.Redis:
        """Lazily create the async Redis client."""
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is None:
                if not self.redis_url:
                    raise RuntimeError("RedisBus is in local mode and has no Redis client")
                self._client = redis_asyncio.from_url(
                    self.redis_url,
                    decode_responses=True,
                )
        return self._client

    async def publish_change(self, station_id: str, payload: Any) -> None:
        """Publish a changed departure payload for a station (REQ-008).

        Datetimes inside the payload are serialized with
        :meth:`DepartureNormalizer.to_utc_iso`, so every timestamp leaves the
        ingest service as UTC ISO-8601 with a ``Z`` suffix.
        """
        channel = self.channel_name(station_id)
        message = self._serialize(payload)

        if self.is_local:
            decoded = self._deserialize(message)
            if decoded is not None:
                await self._dispatch(station_id, decoded)
            return

        try:
            client = await self._get_client()
            await client.publish(channel, message)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A publish failure must not crash ingest; the board remains
            # durable in Postgres and clients keep the last known state.
            logger.exception(
                "Failed to publish change for station %s on channel %s",
                station_id,
                channel,
            )

    async def subscribe_station(self, station_id: str, handler: MessageHandler) -> None:
        """Subscribe to a station channel with exactly one listener (NFR-001).

        The first subscription for a station starts one background listener
        task; additional calls only register another handler for the same
        station and never create a second subscription.  Exactly one
        subscription per station is kept while at least one client is
        connected (REQ-018), in both Redis-backed and in-process mode.
        """
        async with self._subscriptions_lock:
            self._handlers.setdefault(station_id, []).append(handler)

            existing = self.subscriptions.get(station_id)
            if existing is not None and not existing.done():
                return

            listener = (
                self._listen_local(station_id)
                if self.is_local
                else self._listen(station_id)
            )
            task = asyncio.create_task(
                listener,
                name=f"redis-bus:{station_id}",
            )
            self.subscriptions[station_id] = task

    async def unsubscribe_station(self, station_id: str) -> None:
        """Remove a station subscription and cancel its listener (REQ-020)."""
        async with self._subscriptions_lock:
            self._handlers.pop(station_id, None)
            task = self.subscriptions.pop(station_id, None)

        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def ping(self) -> bool:
        """Return whether Redis is reachable (REQ-033 helper)."""
        if self.is_local:
            return True
        try:
            client = await self._get_client()
            return bool(await client.ping())
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def close(self) -> None:
        """Cancel all listeners and close the Redis client."""
        async with self._subscriptions_lock:
            tasks = list(self.subscriptions.values())
            self.subscriptions.clear()
            self._handlers.clear()

        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        client = self._client
        self._client = None
        if client is not None:
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()

    async def _listen_local(self, station_id: str) -> None:
        """Keep a logical subscription alive in in-process mode.

        No messages are read here: in local mode :meth:`publish_change`
        already dispatches straight to the registered handlers, so doing any
        delivery here would duplicate every message.  The task exists purely
        so that exactly one subscription per station is tracked while clients
        are connected (REQ-018, REQ-020, NFR-001) and so that
        ``unsubscribe_station``/``close`` can cancel it.
        """
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise

    async def _listen(self, station_id: str) -> None:
        """Background listener for one station channel (Redis-backed mode).

        Exactly one task per station is created by :meth:`subscribe_station`.
        The loop reconnects with capped backoff if Redis temporarily drops the
        connection.
        """
        channel = self.channel_name(station_id)
        backoff = 1.0

        while True:
            pubsub = None
            try:
                client = await self._get_client()
                pubsub = client.pubsub()
                await pubsub.subscribe(channel)
                logger.info("RedisBus subscribed to %s", channel)
                backoff = 1.0

                async for message in pubsub.listen():
                    if not message:
                        continue
                    if message.get("type") != "message":
                        continue
                    payload = self._deserialize(message.get("data"))
                    if payload is None:
                        continue
                    await self._dispatch(station_id, payload)

            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("RedisBus listener for %s failed", channel)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            finally:
                if pubsub is not None:
                    with contextlib.suppress(Exception):
                        await pubsub.unsubscribe(channel)
                    close = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
                    if close is not None:
                        with contextlib.suppress(Exception):
                            await close()

    async def _dispatch(self, station_id: str, payload: dict[str, Any]) -> None:
        """Invoke every registered handler for a station."""
        handlers = list(self._handlers.get(station_id, ()))
        for handler in handlers:
            try:
                result = handler(station_id, payload)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "RedisBus handler for station %s failed",
                    station_id,
                )

    def _serialize(self, payload: Any) -> str:
        """Serialize a payload to compact JSON using UTC ISO timestamps."""
        return json.dumps(
            payload,
            default=self._json_default,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def _json_default(self, value: Any) -> Any:
        """JSON fallback for datetimes and value objects."""
        if isinstance(value, datetime):
            return self._normalizer.to_utc_iso(value)
        if isinstance(value, date):
            return value.isoformat()
        if is_dataclass(value) and not isinstance(value, type):
            return asdict(value)
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            return to_dict()
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

    @staticmethod
    def _deserialize(data: Any) -> dict[str, Any] | None:
        """Decode a Redis message into a dictionary payload."""
        if data is None:
            return None
        if isinstance(data, (bytes, bytearray)):
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("RedisBus received a non-UTF-8 message")
                return None
        if not isinstance(data, str):
            data = str(data)
        try:
            decoded = json.loads(data)
        except (TypeError, ValueError):
            logger.warning("RedisBus received an invalid JSON message")
            return None
        if isinstance(decoded, dict):
            return decoded
        return {"payload": decoded}
