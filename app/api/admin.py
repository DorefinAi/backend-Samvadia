"""User accounts: desk staff and reporter logins. Same rules as assignment-desk/src/lib/rbac.ts."""
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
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

USERNAME = r"^[A-Za-z0-9._-]+$"
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    username: str = Field(min_length=3, max_length=64, pattern=USERNAME)
    password: str = Field(min_length=8, max_length=200)
    role: str
    email: str | None = Field(default=None, max_length=254)
    reporter_id: uuid.UUID | None = None  # required when role is reporter


class UserPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    username: str | None = Field(default=None, min_length=3, max_length=64, pattern=USERNAME)
    email: str | None = Field(default=None, max_length=254)  # sent as null or "": taken away
    role: str | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=200)


def _name(raw: str | None) -> str:
    name = (raw or "").strip()
    if not name:
        raise HTTPException(422, "Type the person's name.")
    return name


def _email(raw: str | None) -> str | None:
    email = (raw or "").strip().lower() or None
    if email and not EMAIL.fullmatch(email):
        raise HTTPException(422, "That email address does not look right.")
    return email


def _free_username(db: Session, raw: str, but: uuid.UUID | None = None) -> str:
    """The username as stored; 409 when another login (also a removed one) has it."""
    username = raw.lower()
    taken = db.scalar(select(User).where(User.username == username, User.id != but))
    if taken is not None:
        raise HTTPException(409, "That username is taken." if taken.active else
                            f"That username belongs to a removed login ({taken.name}). Restore it instead.")
    return username


def _save_user(db: Session) -> None:
    """Two people taking one username at the same moment: the second is told, as in _free_username."""
    try:
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, "That username is taken.") from e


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
    name, email, username = _name(body.name), _email(body.email), _free_username(db, body.username)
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
    _save_user(db)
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
    # one's own login: the details and password may change, not the role or active flag (the next check)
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
    # sessions hold the user's id, so a new name, username or email signs nobody out
    sent = body.model_fields_set
    if "name" in sent:
        user.name = _name(body.name)
    if "email" in sent:
        user.email = _email(body.email)
    if body.username is not None:
        user.username = _free_username(db, body.username, but=user.id)
    _save_user(db)
    if body.password:
        user.password_hash = hash_password(body.password)
    if not active or body.password:
        # signed out everywhere at once; changing your own password keeps the session you did it from
        end_all_sessions(db, user.id, keep=caller.session.id if user.id == caller.user.id and active else None)
    db.add(Audit(actor_id=caller.user.id, action="user.edit", target_type="user", target_id=str(user.id),
                 before=before, after={**user_out(user), **({"password_changed": True} if body.password else {})}))
    db.commit()
    return {"user": user_out(user)}
