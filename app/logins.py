"""Sign-in recording for Sentry (dev-docs/ops-status-contract.md section 5).

record() writes one login_event row on the login request's own session (the connection it already holds: never a
second one, so a burst of sign-ins cannot exhaust the pool). The caller has committed or has nothing pending, so the
row is committed on its own. It never raises: a sign-in is never refused because the record could not be written
(the failure is logged and rolled back).
"""
import logging
import uuid

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import LoginEvent, User
from app.security import client_ip

log = logging.getLogger("logins")

MAX_TEXT = 200  # username as typed (also capped at the input), user agent


def app_for(role: str | None, origin: str | None) -> str:
    """reporter-portal for a reporter login; for an unknown username, by the request's Origin
    (REPORTER_PORTAL_ORIGINS); assignment-desk otherwise. Both apps sign in through POST /auth/login."""
    if role is not None:
        return "reporter-portal" if role == "reporter" else "assignment-desk"
    if origin and origin.strip().rstrip("/").lower() in get_settings().reporter_portal_origin_list:
        return "reporter-portal"
    return "assignment-desk"


def record(db: Session, request: Request, typed: str, result: str, user: User | None = None,
           session_id: uuid.UUID | None = None) -> None:
    """One sign-in attempt, on the request's session `db`. `user` may be None (unknown, or not looked up yet: then it
    is looked up here)."""
    try:
        if user is None:
            user = db.scalar(select(User).where(User.username == typed.strip().lower()))
        db.add(LoginEvent(
            app=app_for(user.role if user else None, request.headers.get("origin")),
            username=typed.replace("\x00", "")[:MAX_TEXT], user_id=user.id if user else None,
            ip=client_ip(request) or None,
            user_agent=(request.headers.get("user-agent") or "").replace("\x00", "")[:MAX_TEXT] or None,
            result=result, session_id=session_id))
        db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        log.warning("could not record a sign-in attempt: %s", type(e).__name__)
