"""bge-m3 embeddings for stage B (1,024 numbers per story). The model is loaded only on the GPU machine, only when
BRAIN_EMBEDDINGS_ENABLED is on; tests never load it (they write fixed vectors)."""
from functools import lru_cache

from app.brain import NotEnabled
from app.config import get_settings

DIM = 1024
TEXT_CHARS = 4000


@lru_cache(maxsize=1)
def _model():
    from FlagEmbedding import BGEM3FlagModel  # only installed on the GPU machine
    return BGEM3FlagModel("BAAI/bge-m3", use_fp16=True)


def embed(text: str) -> list[float]:
    if not get_settings().brain_embeddings_enabled:
        raise NotEnabled("BRAIN_EMBEDDINGS_ENABLED is off")
    vec = _model().encode([(text or "")[:TEXT_CHARS]], return_dense=True)["dense_vecs"][0]
    return [float(x) for x in vec]
