"""Vote service: yes/no, majority, then publish vote.completed.

This service does NOT write the itinerary. After a majority it only
puts a letter on RabbitMQ. Itinerary-service reads that letter later.
That gap is eventual consistency (and the CAP trade-off during a partition).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kompass_shared.auth import CurrentUser, user_from_authorization
from kompass_shared.clients import get_group_member_count, get_proposal, require_group_member
from kompass_shared.config import get_settings
from kompass_shared.database import create_tables, make_engine, make_session_factory
from kompass_shared.events import EventBus

from .models import Vote

logger = logging.getLogger("vote-service")
logging.basicConfig(level=logging.INFO)
settings = get_settings()


class VoteCreate(BaseModel):
    proposal_id: UUID
    value: str = Field(pattern="^(yes|no)$")


class VoteTally(BaseModel):
    proposal_id: str
    group_id: str
    yes: int
    no: int
    member_count: int
    majority_reached: bool
    my_vote: str | None


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = make_engine(settings.database_url)
    app.state.sessions = make_session_factory(engine)
    app.state.bus = EventBus(settings.rabbitmq_url, "vote-service")
    await create_tables(engine, Vote.metadata)
    try:
        await app.state.bus.connect()
    except Exception:
        logger.exception("RabbitMQ not ready at startup")
    yield
    await app.state.bus.close()
    await engine.dispose()


app = FastAPI(title="Kompass Vote Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_session() -> AsyncSession:
    async with app.state.sessions() as session:
        yield session


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    return user_from_authorization(authorization, settings.jwt_secret, settings.jwt_algorithm)


async def tally(session: AsyncSession, proposal_id: UUID, group_id: UUID, member_count: int, user_id: UUID) -> VoteTally:
    votes = (await session.scalars(select(Vote).where(Vote.proposal_id == proposal_id))).all()
    yes = sum(1 for vote in votes if vote.value == "yes")
    no = sum(1 for vote in votes if vote.value == "no")
    mine = next((vote.value for vote in votes if vote.user_id == user_id), None)
    return VoteTally(
        proposal_id=str(proposal_id),
        group_id=str(group_id),
        yes=yes,
        no=no,
        member_count=member_count,
        # Strict majority: 1 of 1 is enough; 2 people both need yes (1*2 > 2 is false)
        majority_reached=yes * 2 > member_count,
        my_vote=mine,
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "vote-service"}


@app.post("/api/votes", response_model=VoteTally)
async def cast_vote(
    body: VoteCreate,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> VoteTally:
    # We do not store proposals here — ask itinerary-service, then check membership
    proposal = await get_proposal(settings.itinerary_service_url, body.proposal_id, user.raw_token)
    group_id = UUID(proposal["group_id"])
    await require_group_member(settings.group_service_url, group_id, user.id, user.raw_token)
    if proposal.get("status") == "accepted":
        member_count = await get_group_member_count(settings.group_service_url, group_id, user.raw_token)
        return await tally(session, body.proposal_id, group_id, member_count, user.id)

    existing = await session.scalar(select(Vote).where(Vote.proposal_id == body.proposal_id, Vote.user_id == user.id))
    if existing:
        existing.value = body.value
    else:
        session.add(Vote(proposal_id=body.proposal_id, group_id=group_id, user_id=user.id, value=body.value))
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            existing = await session.scalar(
                select(Vote).where(Vote.proposal_id == body.proposal_id, Vote.user_id == user.id)
            )
            if existing:
                existing.value = body.value
    await session.commit()

    member_count = await get_group_member_count(settings.group_service_url, group_id, user.raw_token)
    result = await tally(session, body.proposal_id, group_id, member_count, user.id)
    await app.state.bus.publish(
        "vote.cast",
        {
            "group_id": str(group_id),
            "proposal_id": str(body.proposal_id),
            "user_id": str(user.id),
            "value": body.value,
            "yes": result.yes,
            "no": result.no,
        },
    )
    if result.majority_reached:
        # HTTP already saved the vote. This event is how the itinerary "catches up".
        await app.state.bus.publish(
            "vote.completed",
            {
                "group_id": str(group_id),
                "proposal_id": str(body.proposal_id),
                "title": proposal.get("title"),
                "kind": proposal.get("kind"),
                "description": proposal.get("description"),
                "yes": result.yes,
                "member_count": member_count,
            },
        )
    return result


@app.get("/api/votes", response_model=VoteTally)
async def get_votes(
    proposal_id: UUID = Query(...),
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> VoteTally:
    proposal = await get_proposal(settings.itinerary_service_url, proposal_id, user.raw_token)
    group_id = UUID(proposal["group_id"])
    await require_group_member(settings.group_service_url, group_id, user.id, user.raw_token)
    member_count = await get_group_member_count(settings.group_service_url, group_id, user.raw_token)
    return await tally(session, proposal_id, group_id, member_count, user.id)
