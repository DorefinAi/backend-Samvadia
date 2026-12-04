"""Which model answers: the champion adapter only when it was trained on the current PROMPT_VERSION, else the base model.

BRAIN_SERVING_DIR holds champion.txt (an adapter version, or "base") and adapters/<version>/train_meta.json with the
prompt_version it was trained on. llama-server loads the champion as adapter id 0 (serving/start_llama_server.sh); a
request that must use the base model turns it off with lora scale 0. Checked before every call (a file read), so a
promotion or a rollback needs no restart here.
"""
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from app.brain.prompt import PROMPT_VERSION
from app.config import get_settings

log = logging.getLogger("brain.serving")
BASE_MODEL = "qwen3-14b-q5km"


@dataclass(frozen=True)
class ActiveModel:
    model_version: str
    adapter_version: str | None  # None = base model
    lora: list[dict]  # llama-server per-request adapter scales ([] when no adapter is loaded)


def active_model() -> ActiveModel:
    folder = get_settings().brain_serving_dir
    if not folder:
        return ActiveModel(f"{BASE_MODEL}+base", None, [])
    root = Path(folder)
    try:
        champion = (root / "champion.txt").read_text(encoding="utf-8").strip() or "base"
    except FileNotFoundError:
        champion = "base"
    if champion == "base":
        return ActiveModel(f"{BASE_MODEL}+base", None, [])
    try:
        meta = json.loads((root / "adapters" / champion / "train_meta.json").read_text(encoding="utf-8"))
        trained_on = meta.get("prompt_version")
    except (FileNotFoundError, ValueError) as e:
        trained_on = None
        log.warning("champion %s has no readable train_meta.json (%s): using the base model", champion, e)
    if trained_on != PROMPT_VERSION:
        if trained_on is not None:
            log.warning("champion %s was trained on prompt %s, the prompt is now %s: using the base model",
                        champion, trained_on, PROMPT_VERSION)
        return ActiveModel(f"{BASE_MODEL}+base", None, [{"id": 0, "scale": 0.0}])
    return ActiveModel(f"{BASE_MODEL}+{champion}", champion, [{"id": 0, "scale": 1.0}])
