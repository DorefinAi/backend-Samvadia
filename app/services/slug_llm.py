"""The SUBJECT words of a house slug, asked of the local LLM (Ollama) for a story without a slug the reporter typed.

Off unless SLUG_LLM_ENABLED. When on, intake._picked_subject runs the rules (app/services/slug_subject.py) and then
asks this, handing over the rules' pick: the LLM's words come first and the rules' best-ranked word fills the last
place; the rules' pick stands alone whenever this gives nothing (the LLM is down, slower than
SLUG_LLM_TIMEOUT_SECONDS, or answers junk). Never raises.

The model reads the story's opening without the paperwork (slug_subject.clean_lines / opening) and the rules' ranked
words as a hint, and answers JSON {"subject": ["WORD1", "WORD2"]}: 1-2 keywords for WHAT happened, spelled the way
reporters type slugs (English where they use English: ACCIDENT, MEETING; else Hindi in Latin letters: CHORI,
BAITHAK). Plain English keywords matched reporters' slugs far less often (8 Dec 2026 test, 200 stories: 17% against
42%; with the hint 52%; with the hint and the rules' top word 63% against the rules' 61.5%). The answer is cleaned
the way the rules' words are: A-Z and 0-9 only, no district names, no reporter name, no filler, at most max_words
words and SUBJECT_MAX_CHARS characters joined.

Ollama notes (samvadia-model, Qwen3): "think": false, or the answer is spent on thinking; num_predict above the
Modelfile's 128; format json. About 3 s a call on the office GPU. One call at a time from intake (it runs in the
finalize job), one retry at most, and none after a timeout, so a story waits at most about twice the timeout.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import date

import httpx

from app.config import get_settings
from app.services import slug_subject
from app.services.slug import _ENGLISH_STOPWORDS
from app.services.translit import has_devanagari, transliterate

log = logging.getLogger(__name__)

PROMPT_CHARS = 1500  # the opening sent to the model; reporters take their slug words from the first lines
NUM_PREDICT = 250
NUM_CTX = 4096  # as slug_model: another size makes Ollama load the one model again
WORD_MAX_CHARS = 16
HINT_WORDS = 8  # the rules' ranked words shown to the model
LLM_WORDS = 2  # the LLM's words kept in front of the rules' top word

# Words that say nothing about WHAT happened, or are already elsewhere in the slug (type, desk words).
_JUNK = frozenset({
    *_ENGLISH_STOPWORDS, *slug_subject._REF_STOP, "AV", "PKG", "VO", "BYTE", "BITE", "PTC", "WT", "SOT", "GFX",
    "SUBJECT", "WORD", "WORD1", "WORD2", "KEYWORD", "KEYWORDS", "NONE", "NULL", "NA", "UNKNOWN", "RAJASTHAN", "INDIA",
    "DISTRICT", "CITY", "VILLAGE", "TODAY", "YESTERDAY", "LATEST", "UPDATE", "HINDI", "ENGLISH",
})

SYSTEM = """You write the SUBJECT part of a newsroom slug for a Hindi news story from Rajasthan.
Answer only JSON: {"subject": ["WORD1", "WORD2"]}
Rules:
- 1 or 2 keywords that name WHAT happened (the event or issue), most important first.
- Spell them the way the reporters type slugs: a common English word where reporters use English (ACCIDENT, MEETING,
  FIRE, MURDER, PROTEST, EXAM, ELECTION, ARREST), otherwise the Hindi word of the story in Latin capital letters
  (CHORI, HANGAMA, BAITHAK, JAGRUKTA, SAJA, KHANAN, GYAPAN, PEYJAL).
- Prefer a word that is in the story itself.
- Never the place, district, village or city; never a person's or reporter's name; no dates or numbers.
- One word per item, capital letters A-Z only, no spaces inside an item.
Examples:
"सर्राफा बाजार में दिनदहाड़े चोरी, दुकानदारों ने किया हंगामा" -> {"subject": ["CHORI", "HANGAMA"]}
"जिला कलेक्टर ने राजस्व प्रकरणों के निस्तारण को लेकर बैठक ली" -> {"subject": ["REVENUE", "MEETING"]}
"हाईवे पर ट्रक और बाइक की भिड़ंत, एक युवक की मौत" -> {"subject": ["ROAD", "ACCIDENT"]}
"बजरी के अवैध खनन पर कार्रवाई, तीन डंपर जब्त" -> {"subject": ["AVAIDH", "KHANAN"]}
"पेयजल संकट को लेकर ग्रामीणों ने कलेक्टर को ज्ञापन सौंपा" -> {"subject": ["PEYJAL", "GYAPAN"]}
"स्कूल में सड़क सुरक्षा जागरूकता कार्यक्रम आयोजित" -> {"subject": ["JAGRUKTA", "KARYAKRAM"]}"""

Call = Callable[[list[dict]], str]  # messages -> the model's raw answer text; raises on failure


class _Retry(Exception):
    """A failure worth one more try (network error, 5xx, junk answer)."""


def story_opening(text: str | None, received: date | None = None) -> str:
    """The story's opening without the paperwork, as the model reads it; the raw text if cleaning leaves nothing."""
    sentences = slug_subject.opening(slug_subject.clean_lines(text, received))
    body = "। ".join(sentences) if sentences else (text or "").strip()
    return body[:PROMPT_CHARS]


def messages_for(text: str, reporter_name: str | None = None, hint: list[str] | None = None) -> list[dict]:
    user = f"Story:\n{text}"
    if reporter_name:
        user += f"\n\nReporter (never use this name): {reporter_name}"
    if hint:
        user += ("\n\nWords reporters often put in slugs of stories like this, best first (use them when they fit, "
                 "else your own): " + ", ".join(hint[:HINT_WORDS]))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def merge(llm_words: list[str], rule_words: list[str], max_words: int = 3) -> list[str]:
    """The LLM's words (at most LLM_WORDS) first, then the rules' best-ranked word that is not one of them (same
    word in another spelling counts as one), within max_words and SUBJECT_MAX_CHARS."""
    out = list(llm_words[:min(LLM_WORDS, max_words)])
    for word in rule_words:
        if len(out) >= max_words:
            break
        if any(slug_subject.same_word(word, w) for w in out):
            continue
        if len("_".join(out + [word])) <= slug_subject.SUBJECT_MAX_CHARS:
            out.append(word)
        break  # only the top one
    return out


def clean(answer: str | None, skip: frozenset[str] = frozenset(), max_words: int = 3) -> list[str]:
    """The model's answer as slug subject words: uppercase A-Z0-9, no place / name / filler words, at most max_words
    words and SUBJECT_MAX_CHARS characters joined. [] for anything that is not the JSON asked for."""
    try:
        data = json.loads(answer or "")
    except (TypeError, ValueError):
        return []
    items = data.get("subject") if isinstance(data, dict) else None
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        raw = transliterate(item) if has_devanagari(item) else item
        for word in re.split(r"[^A-Z0-9]+", raw.upper()):
            if (len(word) < 2 or len(word) > WORD_MAX_CHARS or word.isdigit() or word in _JUNK or word in out
                    or word in skip or slug_subject.stem(word) in skip):
                continue
            if len(out) >= max_words or len("_".join(out + [word])) > slug_subject.SUBJECT_MAX_CHARS:
                return out
            out.append(word)
    return out


def ollama_call(messages: list[dict]) -> str:
    """One chat call to Ollama; raises httpx errors (a timeout too) or _Retry."""
    s = get_settings()
    payload = {"model": s.slug_llm_model, "messages": messages, "stream": False, "think": False, "format": "json",
               "options": {"temperature": 0.1, "num_predict": NUM_PREDICT, "num_ctx": NUM_CTX}}
    r = httpx.post(f"{s.slug_llm_url.rstrip('/')}/api/chat", json=payload, timeout=s.slug_llm_timeout_seconds)
    if r.status_code >= 500:
        raise _Retry(f"ollama answered {r.status_code}")
    r.raise_for_status()
    return ((r.json().get("message") or {}).get("content")) or ""


def pick(text: str | None, reporter_name: str | None = None, district_words: frozenset[str] = frozenset(),
         max_words: int = 3, *, received: date | None = None, hint: list[str] | None = None,
         call: Call | None = None) -> list[str]:
    """Subject words from the LLM, [] when it fails or gives nothing usable (the caller then uses the rules).
    district_words: slug_subject.district_words(...). hint: the rules' words, best-ranked first
    (SubjectPick.candidates): shown to the model, and the top one not already picked fills the last place.
    call: the model call (tests pass a fake)."""
    opening = story_opening(text, received)
    if not opening.strip():
        return []
    skip = district_words | slug_subject.name_words(reporter_name)
    hint = [w for w in (hint or []) if w not in skip]
    messages = messages_for(opening, reporter_name, hint)
    call = call or ollama_call
    started = time.monotonic()
    for attempt in (1, 2):
        try:
            words = clean(call(messages), skip, max_words)
            if words:
                return merge(words, hint, max_words) if hint else words
            reason = "no usable words in the answer"
        except httpx.TimeoutException:
            log.warning("slug LLM timed out after %.1fs", time.monotonic() - started)
            return []  # no retry: the story has waited long enough, the rules answer at once
        except (_Retry, httpx.TransportError) as e:
            reason = f"{type(e).__name__}: {e}"
        except Exception as e:  # noqa: BLE001  a 4xx, bad JSON from the server, a fake's bug: the rules take over
            log.warning("slug LLM failed: %s: %s", type(e).__name__, e)
            return []
        log.info("slug LLM attempt %d gave nothing (%s)", attempt, reason[:200])
    return []
