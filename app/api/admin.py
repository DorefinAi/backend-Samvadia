"""User accounts: desk staff and reporter logins. Same rules as assignment-desk/src/lib/rbac.ts."""
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import ROLES, Audit, Reporter, User
from app.security import (
    ROLE_RANK, Caller, assignable_roles, effective_permissions, end_all_sessions, hash_password, leaves_an_admin,
    load_overrides, lock_admin_changes, require, uncovered,
)
from app.serialize import user_out

router = APIRouter(prefix="/admin", tags=["admin"])

EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=200)
    role: str
    email: str | None = None
    reporter_id: uuid.UUID | None = None  # required when role is reporter


class UserPatch(BaseModel):
    role: str | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=200)


def _may_manage(caller: Caller, target_role: str) -> bool:
    if caller.user.role == "super_admin":
        return True
    return ROLE_RANK.index(target_role) > ROLE_RANK.index(caller.user.role)


@router.get("/users")
def list_users(caller: Caller = Depends(require("users.manage", ("page.access",))), db: Session = Depends(get_db)):
    return {"users": [user_out(u) for u in db.scalars(select(User).order_by(User.name))]}


@router.post("/users")
def create_user(body: UserIn, caller: Caller = Depends(require("users.manage")), db: Session = Depends(get_db)):
    if body.role not in ROLES or body.role not in assignable_roles(caller.user.role):
        raise HTTPException(403, "You cannot give this role.")
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Type the person's name.")
    email = (body.email or "").strip().lower() or None
    if email and not EMAIL.fullmatch(email):
        raise HTTPException(422, "That email address does not look right.")
    username = body.username.lower()
    taken = db.scalar(select(User).where(User.username == username))
    if taken is not None:
        raise HTTPException(409, "That username is taken." if taken.active else
                            f"That username belongs to a removed login ({taken.name}). Restore it instead.")
    reporter = None
    if body.role == "reporter":
        reporter = db.get(Reporter, body.reporter_id) if body.reporter_id else None
        if reporter is None:
            raise HTTPException(422, "A reporter login must be linked to a reporter (reporter_id).")
        if reporter.user_id:
            raise HTTPException(409, "This reporter already has a login.")
    user = User(org_id=get_settings().org_id, name=name, username=username, email=email,
                password_hash=hash_password(body.password), role=body.role)
    db.add(user)
    db.flush()
    if reporter:
        reporter.user_id = user.id
    db.add(Audit(actor_id=caller.user.id, action="user.add", target_type="user", target_id=str(user.id), after=user_out(user)))
    db.commit()
    return {"user": user_out(user)}


@router.patch("/users/{user_id}")
def update_user(user_id: uuid.UUID, body: UserPatch, caller: Caller = Depends(require("users.manage")),
                db: Session = Depends(get_db)):
    lock_admin_changes(db)
    # read after the lock (and past the identity map: the caller may be editing themselves)
    user = db.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(404, "User not found.")
    # one's own login: only the password may change (the next check refuses the rest)
    if user.id != caller.user.id and not _may_manage(caller, user.role):
        raise HTTPException(403, "You can only change people below your own role.")
    if user.id == caller.user.id and ((body.role is not None and body.role != user.role)
                                      or (body.active is not None and body.active != user.active)):
        raise HTTPException(403, "You cannot change your own role or remove your own login. Ask another admin.")
    if body.role is not None and body.role not in assignable_roles(caller.user.role):
        raise HTTPException(403, "You cannot give this role.")
    role = body.role if body.role is not None else user.role
    active = body.active if body.active is not None else user.active
    overrides = load_overrides(db, user.id)
    # an override can give someone more than their role: an admin may only change people whose access they hold
    missing = uncovered(caller.permissions, effective_permissions(user.role, overrides)
                        + effective_permissions(role, overrides))
    if missing:
        raise HTTPException(403, f"This person has access you do not have: {', '.join(dict.fromkeys(missing))}.")
    if not leaves_an_admin(db, user, role, active, overrides):
        raise HTTPException(409, "This is the last active super admin. Make someone else super admin first.")
    before = user_out(user)
    user.role, user.active = role, active
    if body.password:
        user.password_hash = hash_password(body.password)
    if not active or body.password:
        # signed out everywhere at once; changing your own password keeps the session you did it from
        end_all_sessions(db, user.id, keep=caller.session.id if user.id == caller.user.id and active else None)
    db.add(Audit(actor_id=caller.user.id, action="user.edit", target_type="user", target_id=str(user.id),
                 before=before, after={**user_out(user), **({"password_changed": True} if body.password else {})}))
    db.commit()
    return {"user": user_out(user)}
