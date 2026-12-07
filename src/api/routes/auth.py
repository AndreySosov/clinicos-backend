from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException

from api.authentication import (
    CurrentPrincipalDep,
    authenticate_user,
    create_access_session,
)
from api.dependencies import SessionDep
from api.schemas import LoginRequest
from regulations.infrastructure.models import AuthSessionRow, OrganizationRow

router = APIRouter(prefix="/api/auth", tags=["Авторизация"])


@router.post("/login", summary="Войти")
def login(payload: LoginRequest, session: SessionDep) -> dict:
    user = authenticate_user(session, payload.email, payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Неверный email или пароль")
    organization = session.get(OrganizationRow, user.organization_id)
    if organization is None:
        raise HTTPException(status_code=401, detail="Учетная запись не настроена")
    token = create_access_session(session, user)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": None,
        "user": {"email": user.email, "organization": organization.name},
    }


@router.get("/me", summary="Текущий пользователь")
def current_user(principal: CurrentPrincipalDep, session: SessionDep) -> dict:
    organization = session.get(OrganizationRow, principal.organization_id)
    if organization is None:
        raise HTTPException(status_code=401, detail="Учетная запись не настроена")
    return {"email": principal.email, "organization": organization.name}


@router.post("/logout", summary="Выйти")
def logout(principal: CurrentPrincipalDep, session: SessionDep) -> dict[str, str]:
    auth_session = session.get(AuthSessionRow, principal.session_id)
    if auth_session is not None and auth_session.revoked_at is None:
        auth_session.revoked_at = datetime.now(UTC)
        session.commit()
    return {"status": "logged_out"}
