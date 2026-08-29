"""Group service: create a trip, share an invite code, check membership.

Itinerary / vote / chat call GET /api/groups/{id}/members/{userId} over HTTP
before they allow a write. That is a synchronous permission check.
"""

from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kompass_shared.auth import CurrentUser, user_from_authorization
from kompass_shared.config import get_settings
from kompass_shared.database import create_tables, make_engine, make_session_factory
from kompass_shared.events import EventBus

from .models import Group, GroupMember

logger = logging.getLogger("group-service")
logging.basicConfig(level=logging.INFO)
settings = get_settings()


class CreateGroupRequest(BaseModel):
    name: str = Field(min_length=2, max_length=140)


class JoinGroupRequest(BaseModel):
    invite_code: str = Field(min_length=4, max_length=12)


class MemberOut(BaseModel):
    user_id: str
    display_name: str


class GroupOut(BaseModel):
    id: str
    name: str
    invite_code: str
    owner_id: str
    member_count: int
    members: list[MemberOut]


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = make_engine(settings.database_url)
    app.state.sessions = make_session_factory(engine)
    app.state.bus = EventBus(settings.rabbitmq_url, "group-service")
    await create_tables(engine, Group.metadata)
    try:
        await app.state.bus.connect()
    except Exception:
        logger.exception("RabbitMQ not ready at startup")
    yield
    await app.state.bus.close()
    await engine.dispose()


app = FastAPI(title="Kompass Group Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_session() -> AsyncSession:
    async with app.state.sessions() as session:
        yield session


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    return user_from_authorization(authorization, settings.jwt_secret, settings.jwt_algorithm)


async def group_to_out(session: AsyncSession, group: Group) -> GroupOut:
    members = (await session.scalars(select(GroupMember).where(GroupMember.group_id == group.id))).all()
    return GroupOut(
        id=str(group.id),
        name=group.name,
        invite_code=group.invite_code,
        owner_id=str(group.owner_id),
        member_count=len(members),
        members=[MemberOut(user_id=str(m.user_id), display_name=m.display_name) for m in members],
    )


async def require_member(session: AsyncSession, group_id: UUID, user_id: UUID) -> GroupMember:
    member = await session.scalar(
        select(GroupMember).where(GroupMember.group_id == group_id, GroupMember.user_id == user_id)
    )
    if not member:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this group")
    return member


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "group-service"}


@app.post("/api/groups", response_model=GroupOut)
async def create_group(
    body: CreateGroupRequest,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> GroupOut:
    # 6 hex characters, e.g. A3F91C — short enough to read out to a friend
    group = Group(name=body.name.strip(), invite_code=secrets.token_hex(3).upper(), owner_id=user.id)
    session.add(group)
    await session.flush()
    session.add(GroupMember(group_id=group.id, user_id=user.id, display_name=user.display_name))
    await session.commit()
    await session.refresh(group)
    await app.state.bus.publish(
        "group.created",
        {"group_id": str(group.id), "name": group.name, "owner_id": str(user.id)},
    )
    await app.state.bus.publish(
        "group.member.joined",
        {"group_id": str(group.id), "user_id": str(user.id), "display_name": user.display_name},
    )
    return await group_to_out(session, group)


@app.get("/api/groups", response_model=list[GroupOut])
async def list_groups(
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> list[GroupOut]:
    memberships = (await session.scalars(select(GroupMember).where(GroupMember.user_id == user.id))).all()
    groups: list[GroupOut] = []
    for membership in memberships:
        group = await session.get(Group, membership.group_id)
        if group:
            groups.append(await group_to_out(session, group))
    return groups


@app.post("/api/groups/join", response_model=GroupOut)
async def join_group(
    body: JoinGroupRequest,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> GroupOut:
    code = body.invite_code.strip().upper()
    group = await session.scalar(select(Group).where(Group.invite_code == code))
    if not group:
        raise HTTPException(status_code=404, detail="Invite code not found")
    existing = await session.scalar(
        select(GroupMember).where(GroupMember.group_id == group.id, GroupMember.user_id == user.id)
    )
    if not existing:
        session.add(GroupMember(group_id=group.id, user_id=user.id, display_name=user.display_name))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
        await app.state.bus.publish(
            "group.member.joined",
            {"group_id": str(group.id), "user_id": str(user.id), "display_name": user.display_name},
        )
    group = await session.get(Group, group.id)
    return await group_to_out(session, group)


@app.get("/api/groups/{group_id}", response_model=GroupOut)
async def get_group(
    group_id: UUID,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> GroupOut:
    group = await session.get(Group, group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    await require_member(session, group_id, user.id)
    return await group_to_out(session, group)


@app.get("/api/groups/{group_id}/members/{user_id}")
async def check_member(
    group_id: UUID,
    user_id: UUID,
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Used by other services: 200 = member, 404 = not a member."""
    await require_member(session, group_id, user.id)
    member = await session.scalar(
        select(GroupMember).where(GroupMember.group_id == group_id, GroupMember.user_id == user_id)
    )
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    return {"ok": True, "user_id": str(member.user_id), "display_name": member.display_name, "group_id": str(group_id)}
