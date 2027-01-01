"""POST /live/here: a desk tab says it is open, what it shows and, while somebody else looks, where its cursor is.
Everyone on the desk may look, as in a shared document; only page.live also gets each person's last action.
Kept in memory only (app/live.py); the others hear of it on GET /events?app=desk."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import live
from app.config import get_settings
from app.security import ANY_DESK_PAGE, PAGE_ROUTES, Caller, require


def switched_on() -> None:
    if not get_settings().live_people:
        raise HTTPException(404, "Not found")


# The switch is a dependency of the router, so it answers before the session and the body are looked at
router = APIRouter(tags=["live people"], dependencies=[Depends(switched_on)])
Share = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]  # of the tab's width or height
Pixels = Annotated[int, Field(ge=1, le=20000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegionIn(Strict):
    name: str = Field(pattern=r"^[a-z-]{1,24}$")
    x: Share
    y: Share
    w: Share
    h: Share


class ScreenIn(Strict):
    w: Pixels
    h: Pixels
    regions: list[RegionIn] = Field(default=[], max_length=8)


class PointIn(Strict):
    t: int = Field(ge=0, le=5000)
    x: Share
    y: Share


class AnchorIn(Strict):
    """The message, story or row under the cursor and where in it, so it is drawn right on any window size or scroll."""
    id: str = Field(pattern=r"^[a-z]{1,12}:[A-Za-z0-9_-]{1,64}$")
    x: Share
    y: Share


class HereIn(Strict):
    client_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    page: str | None = Field(default=None, max_length=100)
    item_id: UUID | None = None
    chat_key: str | None = Field(default=None, max_length=200)
    mode: Literal["view", "work"] = "view"
    hidden: bool = False
    watch: bool = False
    leave: bool = False
    action: Literal["open_chat", "add_story", "edit_story", "generate_slug", "pick_folder", "attach_files", "send",
                    "reject", "search"] | None = None
    screen: ScreenIn | None = None
    cursor: list[PointIn] = Field(default=[], max_length=40)
    anchor: AnchorIn | None = None


@router.post("/live/here")
def here(body: HereIn, caller: Caller = Depends(require("desk.view", ANY_DESK_PAGE))):
    if not live.board.allow(caller.session.id):
        raise HTTPException(429, "Too many requests.")
    user_id = str(caller.user.id)
    if body.leave:
        watched = live.board.leave(body.client_id, user_id)
    else:
        try:
            watched = live.board.here(
                body.client_id, caller.session.id,
                {"user_id": user_id, "name": caller.user.name, "role": caller.user.role},
                # a route we do not know is left out, never passed on
                page=body.page if body.page in PAGE_ROUTES.values() else None,
                item_id=str(body.item_id) if body.item_id else None, chat_key=body.chat_key, mode=body.mode,
                hidden=body.hidden, watch=body.watch, action=body.action,
                screen=body.screen.model_dump() if body.screen else None,
                cursor=[p.model_dump() for p in body.cursor],
                anchor=body.anchor.model_dump() if body.anchor else None)
        except live.TooManyTabs:
            raise HTTPException(429, "Too many tabs are open.") from None
        except live.TabTaken:
            raise HTTPException(409, "This client_id is in use.") from None
    return {"watched": watched, "beat": live.BEAT_SECONDS}
