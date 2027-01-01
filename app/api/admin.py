"""User accounts: desk staff and reporter logins. Same rules as assignment-desk/src/lib/rbac.ts."""
import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import ROLES, Audit, Reporter, User
from app.security import (
    ROLE_RANK, Caller, assignable_roles, client_ip, effective_permissions, end_all_sessions, hash_password,
    leaves_an_admin, load_caller, load_overrides, lock_admin_changes, own_password_limiter, require, uncovered, verify_password,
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
    current_password: str | None = Field(default=None, max_length=200)  # needed for one's own new password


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


def _caller_now(db: Session, request: Request) -> Caller:
    """Wait for changes to users under way, then read who is asking again: somebody removed, signed out or made less in
    the meantime must not get one more change through."""
    lock_admin_changes(db)
    db.expire_all()
    caller = load_caller(db, request)
    if not caller.can("users.manage"):
        raise HTTPException(403, "Your role cannot do this.")
    return caller


def _check_own_password(user: User, typed: str | None, request: Request) -> None:
    """An unlocked desk is not enough to take the login over. Guesses are limited as at sign-in."""
    key = f"{user.id}|{client_ip(request)}"
    if own_password_limiter.blocked(key):
        raise HTTPException(429, "Too many wrong tries. Try again in 15 minutes.")
    if not typed:
        raise HTTPException(422, "Type your current password.")
    if not verify_password(user.password_hash, typed):
        own_password_limiter.fail(key)
        raise HTTPException(422, "Your current password is not right.")
    own_password_limiter.clear(key)


def _may_manage(caller: Caller, target_role: str) -> bool:
    if caller.user.role == "super_admin":
        return True
    return ROLE_RANK.index(target_role) > ROLE_RANK.index(caller.user.role)


@router.get("/users")
def list_users(caller: Caller = Depends(require("users.manage", ("page.access",))), db: Session = Depends(get_db)):
    return {"users": [user_out(u) for u in db.scalars(select(User).order_by(User.name))]}


@router.post("/users")
def create_user(body: UserIn, request: Request, _: Caller = Depends(require("users.manage")), db: Session = Depends(get_db)):
    caller = _caller_now(db, request)
    if body.role not in ROLES or body.role not in assignable_roles(caller.user.role):
        raise HTTPException(403, "You cannot give this role.")
    # what the owner took from someone does not come back through a login they make themselves
    missing = uncovered(caller.permissions, effective_permissions(body.role, {}))
    if missing:
        raise HTTPException(403, f"This role has access you do not have: {', '.join(missing)}.")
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
def update_user(user_id: uuid.UUID, body: UserPatch, request: Request,
                _: Caller = Depends(require("users.manage")), db: Session = Depends(get_db)):
    caller = _caller_now(db, request)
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
    if body.password and user.id == caller.user.id:
        _check_own_password(user, body.current_password, request)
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
