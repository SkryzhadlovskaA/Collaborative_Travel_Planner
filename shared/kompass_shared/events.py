"""RabbitMQ event bus — how services talk without calling each other for writes.

Picture a post office:
  - publish()  = put a letter in the box (for example vote.completed)
  - consume()  = sit at a mailbox and run a function for each letter

If RabbitMQ is down, HTTP still succeeds. We log and drop (or retry later).
That is graceful degradation: the user request is not failed just because
the live-update path is broken.

Every letter has an event_id so a consumer can ignore duplicates (idempotency).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import aio_pika
from aio_pika import ExchangeType, Message
from aio_pika.abc import AbstractIncomingMessage

logger = logging.getLogger(__name__)

# One shared "topic" exchange: publishers name a routing key, consumers bind to keys they care about
EXCHANGE_NAME = "kompass.events"

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


def json_default(value: Any) -> Any:
    """JSON cannot store UUID or datetime objects — turn them into strings."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value)}")


class EventBus:
    def __init__(self, url: str, service_name: str):
        self.url = url
        self.service_name = service_name
        self._connection: aio_pika.RobustConnection | None = None
        self._channel = None
        self._exchange = None
        self._consumer_task: asyncio.Task | None = None

    async def connect(self) -> None:
        # connect_robust will reconnect if the broker restarts
        self._connection = await aio_pika.connect_robust(self.url)
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=16)
        self._exchange = await self._channel.declare_exchange(EXCHANGE_NAME, ExchangeType.TOPIC, durable=True)
        logger.info("%s connected to RabbitMQ", self.service_name)

    async def close(self) -> None:
        if self._consumer_task:
            self._consumer_task.cancel()
        if self._connection:
            await self._connection.close()

    async def publish(self, routing_key: str, payload: dict[str, Any], event_id: UUID | None = None) -> UUID:
        """Send one event. Never raises to the caller — REST must still succeed."""
        event_id = event_id or uuid4()
        body = {
            "event_id": str(event_id),
            "event_type": routing_key,
            "producer": self.service_name,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        if self._exchange is None:
            logger.warning("RabbitMQ unavailable; dropping event %s", routing_key)
            return event_id
        try:
            await self._exchange.publish(
                Message(
                    body=json.dumps(body, default=json_default).encode("utf-8"),
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,  # survive a broker restart
                    content_type="application/json",
                    message_id=str(event_id),
                ),
                routing_key=routing_key,
            )
        except Exception:
            logger.exception("Failed to publish %s; REST request still succeeded", routing_key)
        return event_id

    async def consume(self, queue_name: str, routing_keys: list[str], handler: EventHandler) -> None:
        """Listen in the background. Each service has its own queue name."""

        async def _run() -> None:
            while True:
                try:
                    if self._channel is None or self._exchange is None:
                        await self.connect()
                    queue = await self._channel.declare_queue(queue_name, durable=True)
                    for key in routing_keys:
                        await queue.bind(self._exchange, routing_key=key)
                    logger.info("%s consuming on %s keys=%s", self.service_name, queue_name, routing_keys)
                    async with queue.iterator() as iterator:
                        async for message in iterator:
                            await self._handle_message(message, handler)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Event consumer disconnected; retrying in 3s")
                    await asyncio.sleep(3)

        self._consumer_task = asyncio.create_task(_run())

    async def _handle_message(self, message: AbstractIncomingMessage, handler: EventHandler) -> None:
        # requeue=True: if our handler crashes, RabbitMQ will deliver the letter again
        async with message.process(requeue=True):
            event = json.loads(message.body.decode("utf-8"))
            await handler(event)
