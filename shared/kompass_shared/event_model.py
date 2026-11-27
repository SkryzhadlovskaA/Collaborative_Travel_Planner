"""Event envelope — the message shape, without a broker.

Services publish this dict over RabbitMQ. Tests lock the fields here so the
contract exists independently of aio-pika.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4


def json_default(value: Any) -> Any:
    """JSON cannot store UUID or datetime objects — turn them into strings."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value)}")


def build_event(
    routing_key: str,
    payload: dict[str, Any],
    producer: str,
    event_id: UUID | None = None,
    occurred_at: datetime | None = None,
) -> tuple[UUID, dict[str, Any]]:
    """Build one domain event. The same event_id must mean the same fact."""
    event_id = event_id or uuid4()
    occurred_at = occurred_at or datetime.now(timezone.utc)
    body = {
        "event_id": str(event_id),
        "event_type": routing_key,
        "producer": producer,
        "occurred_at": occurred_at.isoformat(),
        "payload": payload,
    }
    return event_id, body
