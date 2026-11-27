"""Collaboration rules that exist independently of FastAPI and RabbitMQ.

The course asks for a model-first approach: these functions are the contract
(majority, first-delivery idempotency). Services and tests both use them.
"""

from __future__ import annotations

from uuid import UUID


def majority_reached(yes_votes: int, member_count: int) -> bool:
    """Strict majority: yes * 2 > members.

    One member: a single yes is enough.
    Two members: both must vote yes (1 * 2 > 2 is false).
    """
    if member_count <= 0:
        return False
    return yes_votes * 2 > member_count


def first_delivery(processed_ids: set[UUID], event_id: UUID) -> bool:
    """Return True the first time this event_id is seen, False if it is a duplicate.

    This is the idempotency interface of the itinerary consumer.
    The service stores the same idea in the itinerary_processed_events table.
    """
    if event_id in processed_ids:
        return False
    processed_ids.add(event_id)
    return True
