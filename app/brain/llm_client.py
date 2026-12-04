"""One call to llama-server (llama.cpp, OpenAI-style /v1/chat/completions): thinking off, temperature 0.1, the answer
held to the JSON schema. A timeout (BRAIN_LLM_TIMEOUT_SECONDS) and one retry on a network error or a 5xx; anything
else is returned as errors, never raised, so a failed call only means the story shows without a suggestion."""
import time
from dataclasses import dataclass, field

import httpx

from app.brain.prompt import parse_output
from app.config import get_settings

MAX_TOKENS = 500


@dataclass
class CallResult:
    raw: str = ""
    parsed: dict | None = None
    errors: list[str] = field(default_factory=list)
    latency_ms: int = 0


def _retryable(e: Exception) -> bool:
    if isinstance(e, httpx.TransportError):
        return True
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500


def call(messages: list[dict], schema: dict, lora: list[dict] | None = None, *, attempts: int = 2) -> CallResult:
    s = get_settings()
    payload = {
        "messages": messages,
        "temperature": 0.1,
        "top_p": 0.8,
        "max_tokens": MAX_TOKENS,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_object", "schema": schema},
    }
    if lora:
        payload["lora"] = lora
    started = time.monotonic()
    result = CallResult()
    for attempt in range(1, attempts + 1):
        try:
            r = httpx.post(f"{s.brain_llm_url.rstrip('/')}/v1/chat/completions", json=payload,
                           timeout=s.brain_llm_timeout_seconds)
            r.raise_for_status()
            result.raw = r.json()["choices"][0]["message"]["content"] or ""
            result.parsed = parse_output(result.raw)
            result.errors = []
            break
        except Exception as e:  # every failure is recorded on the run; the desk carries on without a suggestion
            result.errors = [f"llm_error (attempt {attempt}): {type(e).__name__}: {e}"[:500]]
            if attempt < attempts and _retryable(e):
                continue
            break
    result.latency_ms = int((time.monotonic() - started) * 1000)
    return result
