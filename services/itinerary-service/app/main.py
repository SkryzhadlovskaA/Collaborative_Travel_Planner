"""Itinerary service: proposals + the shared plan.

Important course idea (eventual consistency):
  vote-service saves the vote and publishes vote.completed.
  THIS service listens, then writes the itinerary row a moment later.
We do not write the itinerary inside the vote HTTP request.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kompass_shared.auth import CurrentUser, user_from_authorization
from kompass_shared.clients import require_group_member
from kompass_shared.config import get_settings
from kompass_shared.database import create_tables, make_engine, make_session_factory
from kompass_shared.events import EventBus

from .models import ItineraryItem, ItineraryProcessedEvent, Proposal

logger = logging.getLogger("itinerary-service")
logging.basicConfig(level=logging.INFO)
settings = get_settings()

ALLOWED_KINDS = {"destination", "transport", "accommodation", "activity"}


class ProposalCreate(BaseModel):
    group_id: UUID
    kind: str
    title: str = Field(min_length=2, max_length=180)
    description: str = Field(default="", max_length=2000)


class ManualItineraryCreate(BaseModel):
    group_id: UUID
    proposal_id: UUID | None = None
    kind: str | None = None
    title: str | None = None
    description: str = ""


class ProposalOut(BaseModel):
    id: str
    group_id: str
    author_id: str
    author_name: str
    kind: str
    title: str
    description: str
    status: str
    created_at: datetime


class ItineraryOut(BaseModel):
    id: str
    group_id: str
    proposal_id: str | None
    kind: str
    title: str
    description: str
    position: int


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = make_engine(settings.database_url)
    app.state.sessions = make_session_factory(engine)
    app.state.bus = EventBus(settings.rabbitmq_url, "itinerary-service")
    await create_tables(engine, Proposal.metadata)
    try:
        await app.state.bus.connect()
    except Exception:
        logger.exception("RabbitMQ not ready at startup")
    # Only this queue receives vote.completed — that is the eventual-consistency path
    await app.state.bus.consume(
        "itinerary.events",
        ["vote.completed"],
        handle_event,
    )
    yield
    await app.state.bus.close()
    await engine.dispose()


app = FastAPI(title="Kompass Itinerary Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_session() -> AsyncSession:
    async with app.state.sessions() as session:
        yield session


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    return user_from_authorization(authorization, settings.jwt_secret, settings.jwt_algorithm)


def proposal_out(row: Proposal) -> ProposalOut:
    return ProposalOut(
        id=str(row.id),
        group_id=str(row.group_id),
        author_id=str(row.author_id),
        author_name=row.author_name,
        kind=row.kind,
        title=row.title,
        description=row.description,
        status=row.status,
        created_at=row.created_at or datetime.now(timezone.utc),
    )


def item_out(row: ItineraryItem) -> ItineraryOut:
    return ItineraryOut(
        id=str(row.id),
        group_id=str(row.group_id),
        proposal_id=str(row.proposal_id) if row.proposal_id else None,
        kind=row.kind,
        title=row.title,
        description=row.description,
        position=row.position,
    )


async def _accept_proposal(session: AsyncSession, proposal: Proposal) -> ItineraryItem:
    proposal.status = "accepted"
    existing = await session.scalar(select(ItineraryItem).where(ItineraryItem.proposal_id == proposal.id))
    if existing:
        return existing
    max_pos = await session.scalar(
        select(func.coalesce(func.max(ItineraryItem.position), 0)).where(ItineraryItem.group_id == proposal.group_id)
    )
    item = ItineraryItem(
        group_id=proposal.group_id,
        proposal_id=proposal.id,
        kind=proposal.kind,
        title=proposal.title,
        description=proposal.description,
        position=(max_pos or 0) + 1,
    )
    session.add(item)
    return item


async def handle_event(event: dict[str, Any]) -> None:
    """Called by RabbitMQ when a vote reaches majority. Safe to run twice."""
    event_id = UUID(event["event_id"])
    payload = event.get("payload") or {}
    async with app.state.sessions() as session:
        already = await session.get(ItineraryProcessedEvent, event_id)
        if already:
            logger.info("Skipping duplicate event %s", event_id)
            return
        session.add(ItineraryProcessedEvent(event_id=event_id, event_type=event.get("event_type", "")))
        proposal_id = payload.get("proposal_id")
        if not proposal_id:
            await session.commit()
            return
        proposal = await session.get(Proposal, UUID(proposal_id))
        if not proposal:
            await session.commit()
            return
        item = await _accept_proposal(session, proposal)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return
        await app.state.bus.publish(
            "itinerary.updated",
            {
                "group_id": str(proposal.group_id),
                "proposal_id": str(proposal.id),
                "item_id": str(item.id),
                "title": proposal.title,
            },
        )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "itinerary-service"}


@app.post("/api/proposals", response_model=ProposalOut)
async def create_proposal(
    body: ProposalCreate,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> ProposalOut:
    kind = body.kind.strip().lower()
    if kind not in ALLOWED_KINDS:
        raise HTTPException(status_code=400, detail="kind must be destination, transport, accommodation, or activity")
    # Permission check is HTTP to group-service (we need a yes/no now)
    await require_group_member(settings.group_service_url, body.group_id, user.id, user.raw_token)
    row = Proposal(
        group_id=body.group_id,
        author_id=user.id,
        author_name=user.display_name,
        kind=kind,
        title=body.title.strip(),
        description=body.description.strip(),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    await app.state.bus.publish(
        "proposal.created",
        {
            "group_id": str(row.group_id),
            "proposal_id": str(row.id),
            "kind": row.kind,
            "title": row.title,
            "author_name": row.author_name,
        },
    )
    return proposal_out(row)


@app.get("/api/proposals", response_model=list[ProposalOut])
async def list_proposals(
    group_id: UUID = Query(...),
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> list[ProposalOut]:
    await require_group_member(settings.group_service_url, group_id, user.id, user.raw_token)
    rows = (
        await session.scalars(select(Proposal).where(Proposal.group_id == group_id).order_by(Proposal.created_at.desc()))
    ).all()
    return [proposal_out(row) for row in rows]


@app.get("/api/proposals/{proposal_id}", response_model=ProposalOut)
async def get_proposal(
    proposal_id: UUID,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> ProposalOut:
    row = await session.get(Proposal, proposal_id)
    if not row:
        raise HTTPException(status_code=404, detail="Proposal not found")
    await require_group_member(settings.group_service_url, row.group_id, user.id, user.raw_token)
    return proposal_out(row)


@app.get("/api/itinerary", response_model=list[ItineraryOut])
async def list_itinerary(
    group_id: UUID = Query(...),
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> list[ItineraryOut]:
    await require_group_member(settings.group_service_url, group_id, user.id, user.raw_token)
    rows = (
        await session.scalars(
            select(ItineraryItem).where(ItineraryItem.group_id == group_id).order_by(ItineraryItem.position.asc())
        )
    ).all()
    return [item_out(row) for row in rows]


@app.post("/api/itinerary", response_model=ItineraryOut)
async def add_to_itinerary(
    body: ManualItineraryCreate,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> ItineraryOut:
    await require_group_member(settings.group_service_url, body.group_id, user.id, user.raw_token)
    if body.proposal_id:
        proposal = await session.get(Proposal, body.proposal_id)
        if not proposal or proposal.group_id != body.group_id:
            raise HTTPException(status_code=404, detail="Proposal not found")
        item = await _accept_proposal(session, proposal)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            item = await session.scalar(select(ItineraryItem).where(ItineraryItem.proposal_id == proposal.id))
        await session.refresh(item)
        await app.state.bus.publish(
            "itinerary.updated",
            {"group_id": str(body.group_id), "proposal_id": str(proposal.id), "item_id": str(item.id), "title": item.title},
        )
        return item_out(item)

    kind = (body.kind or "activity").strip().lower()
    if kind not in ALLOWED_KINDS:
        raise HTTPException(status_code=400, detail="Invalid kind")
    if not body.title:
        raise HTTPException(status_code=400, detail="title is required")
    max_pos = await session.scalar(
        select(func.coalesce(func.max(ItineraryItem.position), 0)).where(ItineraryItem.group_id == body.group_id)
    )
    item = ItineraryItem(
        group_id=body.group_id,
        kind=kind,
        title=body.title.strip(),
        description=body.description.strip(),
        position=(max_pos or 0) + 1,
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    await app.state.bus.publish(
        "itinerary.updated",
        {"group_id": str(body.group_id), "item_id": str(item.id), "title": item.title},
    )
    return item_out(item)
