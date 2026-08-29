"""Chat service: message history + live WebSocket.

This service is NOT critical. If it dies, people can still propose and vote.
The UI also polls the board every few seconds, so browsers still converge.

It also listens to vote/itinerary events and pushes them to open browsers
so the board updates without a full page reload.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from kompass_shared.auth import CurrentUser, decode_token, user_from_authorization
from kompass_shared.clients import require_group_member
from kompass_shared.config import get_settings
from kompass_shared.database import create_tables, make_engine, make_session_factory
from kompass_shared.events import EventBus

from .models import ChatMessage

logger = logging.getLogger("chat-service")
logging.basicConfig(level=logging.INFO)
settings = get_settings()


class MessageOut(BaseModel):
    id: str
    group_id: str
    user_id: str
    author_name: str
    content: str
    created_at: datetime


class ConnectionManager:
    """In-memory rooms: group_id → set of open WebSocket connections."""

    def __init__(self) -> None:
        self.rooms: dict[str, set[WebSocket]] = {}

    async def connect(self, group_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        self.rooms.setdefault(group_id, set()).add(websocket)

    def disconnect(self, group_id: str, websocket: WebSocket) -> None:
        room = self.rooms.get(group_id)
        if not room:
            return
        room.discard(websocket)
        if not room:
            self.rooms.pop(group_id, None)

    async def broadcast(self, group_id: str, payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for websocket in list(self.rooms.get(group_id, set())):
            try:
                await websocket.send_json(payload)
            except Exception:
                dead.append(websocket)
        for websocket in dead:
            self.disconnect(group_id, websocket)


manager = ConnectionManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = make_engine(settings.database_url)
    app.state.sessions = make_session_factory(engine)
    app.state.bus = EventBus(settings.rabbitmq_url, "chat-service")
    await create_tables(engine, ChatMessage.metadata)
    try:
        await app.state.bus.connect()
    except Exception:
        logger.exception("RabbitMQ not ready at startup")
    # Fan-out: any of these events is forwarded to browsers in that group
    await app.state.bus.consume(
        "chat.events",
        [
            "proposal.created",
            "vote.cast",
            "vote.completed",
            "itinerary.updated",
            "group.member.joined",
        ],
        handle_event,
    )
    yield
    await app.state.bus.close()
    await engine.dispose()


app = FastAPI(title="Kompass Chat Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_session() -> AsyncSession:
    async with app.state.sessions() as session:
        yield session


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    return user_from_authorization(authorization, settings.jwt_secret, settings.jwt_algorithm)


def message_out(row: ChatMessage) -> MessageOut:
    return MessageOut(
        id=str(row.id),
        group_id=str(row.group_id),
        user_id=str(row.user_id),
        author_name=row.author_name,
        content=row.content,
        created_at=row.created_at or datetime.now(timezone.utc),
    )


async def handle_event(event: dict[str, Any]) -> None:
    payload = event.get("payload") or {}
    group_id = payload.get("group_id")
    if not group_id:
        return
    await manager.broadcast(
        group_id,
        {"type": "event", "event_type": event.get("event_type"), "payload": payload},
    )


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "chat-service"}


@app.get("/api/messages", response_model=list[MessageOut])
async def list_messages(
    group_id: UUID = Query(...),
    user: CurrentUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> list[MessageOut]:
    await require_group_member(settings.group_service_url, group_id, user.id, user.raw_token)
    rows = (
        await session.scalars(
            select(ChatMessage).where(ChatMessage.group_id == group_id).order_by(ChatMessage.created_at.asc())
        )
    ).all()
    return [message_out(row) for row in rows]


@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    group_id: str = Query(...),
    token: str = Query(...),
) -> None:
    # Browsers cannot send Authorization headers on WebSockets, so the token is a query param
    try:
        user = decode_token(token, settings.jwt_secret, settings.jwt_algorithm)
        await require_group_member(settings.group_service_url, UUID(group_id), user.id, token)
    except HTTPException:
        await websocket.close(code=4401)
        return
    except Exception:
        await websocket.close(code=4400)
        return

    await manager.connect(group_id, websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {"content": raw}
            content = str(data.get("content") or "").strip()
            if not content:
                continue
            async with app.state.sessions() as session:
                row = ChatMessage(group_id=UUID(group_id), user_id=user.id, author_name=user.display_name, content=content[:2000])
                session.add(row)
                await session.commit()
                await session.refresh(row)
                body = message_out(row).model_dump(mode="json")
            await app.state.bus.publish(
                "chat.message.sent",
                {"group_id": group_id, "message": body},
            )
            await manager.broadcast(group_id, {"type": "chat", "message": body})
    except WebSocketDisconnect:
        manager.disconnect(group_id, websocket)
    except Exception:
        logger.exception("WebSocket error")
        manager.disconnect(group_id, websocket)
