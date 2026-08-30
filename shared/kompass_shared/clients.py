"""Synchronous HTTP reads to other services.

We use HTTP when we need an answer NOW (example: "is this user in the group?").
We use RabbitMQ events when the other service can update a moment later
(example: add an item to the itinerary after a vote).
"""

from __future__ import annotations

from uuid import UUID

import httpx
from fastapi import HTTPException, status


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def require_group_member(group_service_url: str, group_id: UUID, user_id: UUID, token: str) -> dict:
    """Ask group-service. 404 → not a member. If group-service is down → 503."""
    url = f"{group_service_url.rstrip('/')}/api/groups/{group_id}/members/{user_id}"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url, headers=_auth_header(token))
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Group service is unavailable",
        ) from exc
    if response.status_code == 404:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this group")
    if response.status_code >= 400:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot verify group membership")
    return response.json()


async def get_group_member_count(group_service_url: str, group_id: UUID, token: str) -> int:
    """How many people are in the group — needed to decide if a vote has a majority."""
    url = f"{group_service_url.rstrip('/')}/api/groups/{group_id}"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url, headers=_auth_header(token))
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Group service is unavailable",
        ) from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot load group")
    data = response.json()
    return int(data.get("member_count") or len(data.get("members") or []))


async def get_proposal(itinerary_service_url: str, proposal_id: UUID, token: str) -> dict:
    """Vote-service does not store proposals; it asks itinerary-service."""
    url = f"{itinerary_service_url.rstrip('/')}/api/proposals/{proposal_id}"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url, headers=_auth_header(token))
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Itinerary service is unavailable",
        ) from exc
    if response.status_code == 404:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Proposal not found")
    if response.status_code >= 400:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot load proposal")
    return response.json()
