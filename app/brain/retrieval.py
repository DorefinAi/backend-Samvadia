"""Layer 3, past examples: similar stories the desk already decided, shown to the model as examples. Not built in
phase 1: returns [] while LAYER3_PAST_EXAMPLES_ENABLED is off (it always is), and the prompt renders "none"."""
from app.config import get_settings


def past_examples(db, item, limit: int = 3) -> list[dict]:
    if not get_settings().layer3_past_examples_enabled:
        return []
    raise NotImplementedError("layer 3 retrieval is not built yet; keep LAYER3_PAST_EXAMPLES_ENABLED off")
