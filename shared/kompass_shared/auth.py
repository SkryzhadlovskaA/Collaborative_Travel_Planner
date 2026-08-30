"""Login tickets (JWT) and password hashing.

After login, user-service gives the browser a signed token. Other services
do not store passwords and do not call user-service on every request: they
check the token with the same JWT secret.

Password hashing uses bcrypt so a stolen database does not reveal real passwords.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

import bcrypt
import jwt
from fastapi import Header, HTTPException, status


@dataclass
class CurrentUser:
    """Who is making this request — decoded from the JWT, not from the database."""

    id: UUID
    email: str
    display_name: str
    raw_token: str  # kept so we can forward it when we call another service


def hash_password(password: str) -> str:
    # bcrypt only looks at the first 72 bytes
    data = password.encode("utf-8")[:72]
    return bcrypt.hashpw(data, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    data = password.encode("utf-8")[:72]
    return bcrypt.checkpw(data, password_hash.encode("utf-8"))


def create_token(user_id: UUID, email: str, display_name: str, secret: str, algorithm: str) -> str:
    """Build a signed ticket that expires after 7 days."""
    payload = {
        "sub": str(user_id),  # "subject" = who this token is for
        "email": email,
        "display_name": display_name,
        "exp": datetime.now(timezone.utc) + timedelta(days=7),
    }
    return jwt.encode(payload, secret, algorithm=algorithm)


def decode_token(token: str, secret: str, algorithm: str) -> CurrentUser:
    try:
        payload = jwt.decode(token, secret, algorithms=[algorithm])
        return CurrentUser(
            id=UUID(payload["sub"]),
            email=payload["email"],
            display_name=payload["display_name"],
            raw_token=token,
        )
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token") from exc


def user_from_authorization(authorization: str | None, secret: str, algorithm: str) -> CurrentUser:
    """Read 'Authorization: Bearer <token>' from the HTTP header."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    return decode_token(authorization.split(" ", 1)[1].strip(), secret, algorithm)


def auth_dependency(secret: str, algorithm: str):
    """FastAPI helper: put this on an endpoint to require a logged-in user."""

    async def _inner(authorization: Annotated[str | None, Header()] = None) -> CurrentUser:
        return user_from_authorization(authorization, secret, algorithm)

    return _inner
