from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import live, logins
from app.config import get_settings
from app.db import get_db
from app.models import Reporter, User
from app.security import (
    PAGE_ROUTES, Caller, assignable_roles, client_ip, current, end_session, load_overrides, login_limiter,
    start_session, verify_password,
)
from app.serialize import reporter_out, user_out

router = APIRouter(tags=["auth"])


class LoginIn(BaseModel):
    username: str = Field(max_length=200)  # capped at the input: the sign-in log stores it as typed
    password: str = Field(max_length=200)


def me_out(caller: Caller) -> dict:
    return {
        "user": user_out(caller.user),
        # effective: a per-user override (owner console) if there is one, else the role; page.* keys included
        "permissions": caller.permissions,
        # the desk app routes this user may open, for its nav and page guard
        "pages": [route for key, route in PAGE_ROUTES.items()
                  if caller.can(key) and (key != "page.live" or get_settings().live_people)],
        "assignable_roles": assignable_roles(caller.user.role),
        "reporter": reporter_out(caller.reporter),
        "csrf_token": caller.session.csrf_token,
    }


@router.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    key = f"{body.username.lower()}|{client_ip(request)}"
    if login_limiter.blocked(key):
        if login_limiter.first_refusal(key):  # once per lockout window, not on every refused request
            logins.record(db, request, body.username, "locked")
        raise HTTPException(429, "Too many failed attempts. Try again in 15 minutes.")
    # Shared lock until the commit: a password change or removal at this very moment waits, then ends this session too,
    # or is done first and this sign-in is checked against it
    user = db.scalar(select(User).where(User.username == body.username.strip().lower()).with_for_update(read=True))
    if user is None or not user.active or not verify_password(user.password_hash, body.password):
        login_limiter.fail(key)
        # a switched-off account is "locked" whatever the password; the answer to the caller stays the same
        result = "unknown_user" if user is None else ("locked" if not user.active else "bad_password")
        logins.record(db, request, body.username, result, user)
        raise HTTPException(401, "Wrong username or password.")
    login_limiter.clear(key)
    session = start_session(db, user, response)
    db.commit()
    logins.record(db, request, body.username, "success", user, session.id)
    reporter = db.scalar(select(Reporter).where(Reporter.user_id == user.id))
    return me_out(Caller(user, session, reporter, load_overrides(db, user.id)))


@router.post("/auth/logout")
def logout(request: Request, response: Response, caller: Caller = Depends(current), db: Session = Depends(get_db)):
    end_session(db, request, response)
    db.commit()
    live.board.drop_session(caller.session.id)
    return {"ok": True}


@router.get("/me")
def me(caller: Caller = Depends(current)):
    return me_out(caller)
