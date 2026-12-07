from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pwdlib import PasswordHash
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.dependencies import SessionDep
from regulations.infrastructure.models import AuthSessionRow, OrganizationRow, UserRow

password_hash = PasswordHash.recommended()
_DUMMY_PASSWORD_HASH = password_hash.hash("clinic-os-invalid-login-placeholder")
_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: UUID
    organization_id: UUID
    email: str
    session_id: UUID


def create_password_hash(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Пароль должен содержать не менее 12 символов")
    if len(password) > 1024:
        raise ValueError("Пароль слишком длинный")
    return password_hash.hash(password)


def create_access_session(session: Session, user: UserRow) -> str:
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    session.add(
        AuthSessionRow(
            id=uuid4(),
            user_id=user.id,
            token_sha256=hashlib.sha256(token.encode("utf-8")).hexdigest(),
            expires_at=None,
            created_at=now,
        )
    )
    session.commit()
    return token


def authenticate_user(session: Session, email: str, password: str) -> UserRow | None:
    normalized_email = email.strip().casefold()
    user = session.scalar(select(UserRow).where(UserRow.email == normalized_email))
    encoded = user.password_hash if user else _DUMMY_PASSWORD_HASH
    try:
        password_matches = password_hash.verify(password, encoded)
    except Exception:
        password_matches = False
    if user is None or not user.is_active or not password_matches:
        return None
    return user


def get_current_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
    session: SessionDep,
) -> Principal:
    if credentials is None or credentials.scheme.casefold() != "bearer":
        raise _unauthorized()
    token_hash = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
    row = session.execute(
        select(AuthSessionRow, UserRow)
        .join(UserRow, UserRow.id == AuthSessionRow.user_id)
        .where(
            AuthSessionRow.token_sha256 == token_hash,
            AuthSessionRow.revoked_at.is_(None),
            UserRow.is_active.is_(True),
        )
    ).first()
    if row is None:
        raise _unauthorized()
    auth_session, user = row
    expires_at = auth_session.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= datetime.now(UTC):
            raise _unauthorized()
    if session.get(OrganizationRow, user.organization_id) is None:
        raise _unauthorized()
    return Principal(
        user_id=user.id,
        organization_id=user.organization_id,
        email=user.email,
        session_id=auth_session.id,
    )


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Требуется вход в ClinicOS",
        headers={"WWW-Authenticate": "Bearer"},
    )


CurrentPrincipalDep = Annotated[Principal, Depends(get_current_principal)]
