"""User service: register, login, and issue JWT tickets.

Other services do not have a users table. They trust the signed token.
Demo accounts Anna and Ben are created automatically on first start.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from kompass_shared.auth import CurrentUser, create_token, hash_password, user_from_authorization, verify_password
from kompass_shared.config import get_settings
from kompass_shared.database import create_tables, make_engine, make_session_factory
from kompass_shared.events import EventBus

from .models import User

logger = logging.getLogger("user-service")
logging.basicConfig(level=logging.INFO)
settings = get_settings()


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=6, max_length=72)
    display_name: str = Field(min_length=2, max_length=100)


class LoginRequest(BaseModel):
    email: str
    password: str


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str


class TokenOut(BaseModel):
    token: str
    user: UserOut


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs once when the process starts, then once when it stops."""
    engine = make_engine(settings.database_url)
    app.state.engine = engine
    app.state.sessions = make_session_factory(engine)
    app.state.bus = EventBus(settings.rabbitmq_url, "user-service")
    await create_tables(engine, User.metadata)
    try:
        await app.state.bus.connect()
    except Exception:
        # App still starts: login works even if the event bus is down
        logger.exception("RabbitMQ not ready at startup; events will be dropped until reconnect")
    await _seed_demo_users(app.state.sessions)
    yield
    await app.state.bus.close()
    await engine.dispose()


app = FastAPI(title="Kompass User Service", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


async def get_session() -> AsyncSession:
    async with app.state.sessions() as session:
        yield session


async def current_user(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
    return user_from_authorization(authorization, settings.jwt_secret, settings.jwt_algorithm)


def to_out(user: User) -> UserOut:
    return UserOut(id=str(user.id), email=user.email, display_name=user.display_name)


async def _seed_demo_users(session_factory) -> None:
    """Create Anna and Ben only if the users table is empty."""
    async with session_factory() as session:
        existing = await session.scalar(select(User).limit(1))
        if existing:
            return
        for email, password, name in (
            ("anna@erasmus.test", "kompass", "Anna Kowalska"),
            ("ben@erasmus.test", "kompass", "Ben Müller"),
        ):
            session.add(User(email=email, password_hash=hash_password(password), display_name=name))
        await session.commit()
        logger.info("Seeded demo users anna@erasmus.test and ben@erasmus.test / password: kompass")


@app.get("/health")
async def health() -> dict:
    """Used by Docker and by the coloured pills in the UI."""
    return {"status": "ok", "service": "user-service"}


@app.post("/api/auth/register", response_model=TokenOut)
async def register(body: RegisterRequest, session: AsyncSession = Depends(get_session)) -> TokenOut:
    email = body.email.lower().strip()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email")
    user = User(email=email, password_hash=hash_password(body.password), display_name=body.display_name.strip())
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered") from exc
    await session.refresh(user)
    # Other services do not need this event to work; chat/UI may use it later
    await app.state.bus.publish(
        "user.created",
        {"user_id": str(user.id), "email": user.email, "display_name": user.display_name},
    )
    token = create_token(user.id, user.email, user.display_name, settings.jwt_secret, settings.jwt_algorithm)
    return TokenOut(token=token, user=to_out(user))


@app.post("/api/auth/login", response_model=TokenOut)
async def login(body: LoginRequest, session: AsyncSession = Depends(get_session)) -> TokenOut:
    user = await session.scalar(select(User).where(User.email == body.email.lower().strip()))
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    token = create_token(user.id, user.email, user.display_name, settings.jwt_secret, settings.jwt_algorithm)
    return TokenOut(token=token, user=to_out(user))


@app.get("/api/users/me", response_model=UserOut)
async def me(user: CurrentUser = Depends(current_user), session: AsyncSession = Depends(get_session)) -> UserOut:
    db_user = await session.get(User, user.id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    return to_out(db_user)


@app.get("/api/users/{user_id}", response_model=UserOut)
async def get_user(
    user_id: UUID,
    session: AsyncSession = Depends(get_session),
    _: CurrentUser = Depends(current_user),
) -> UserOut:
    db_user = await session.get(User, user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    return to_out(db_user)
