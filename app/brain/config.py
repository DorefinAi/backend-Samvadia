"""The brain's editable lists: beats, urgency, sensitivity triggers and the slug rule (brain_config.json), and the
reject reason codes (the backend's reject_reasons table, so the model can only answer with codes the desk has)."""
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

HERE = Path(__file__).resolve().parent
URGENCY = ("BREAKING", "TODAY", "CAN_WAIT")
SENSITIVITY = ("NORMAL", "VERIFY", "LEGAL")
ACTIONS = ("APPROVE", "REJECT", "HOLD")


@dataclass(frozen=True)
class BrainConfig:
    beats: tuple[str, ...]
    urgency: dict
    triggers: dict  # {"VERIFY": [...], "LEGAL": [...]}
    slug_rule: str
    status: str


def config_path() -> Path:
    return Path(get_settings().brain_config_path or HERE / "brain_config.json")


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> BrainConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return BrainConfig(beats=tuple(raw["beats"]), urgency=dict(raw["urgency"]), triggers=dict(raw["sensitivity"]),
                       slug_rule=raw["slug_rule"], status=raw.get("status", ""))


def load() -> BrainConfig:
    """The current file (re-read when it changes on disk, so a desk edit needs no restart)."""
    path = config_path()
    return _load(str(path), path.stat().st_mtime)


def reject_codes(db) -> dict[str, str]:
    """{code: English label} of the active reject reasons."""
    from sqlalchemy import select

    from app.models import RejectReason
    return dict(db.execute(select(RejectReason.code, RejectReason.label_en).where(RejectReason.active)
                           .order_by(RejectReason.sort_order)).all())
