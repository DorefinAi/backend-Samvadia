"""The trained slug-subject model (Ollama model `samvadia-slug`, QLoRA on Qwen3-14B, v002 of 9 Dec 2026) and the MIX.

Off unless SLUG_MODEL_ENABLED. When on, intake._picked_subject asks this first; the rules (slug_subject.pick) always run
and stand alone when this gives nothing (model down, slower than SLUG_LLM_TIMEOUT_SECONDS, junk answer). Never raises.

The model is shown exactly what it was trained on (samvadia-model/training/prompt.py, PROMPT_VERSION below must match):
the cleaned opening, the ranker's top candidate words (* = reporters have used it), the rules' pick, the reporter's
earlier subjects and subjects of earlier similar stories. Its answer is mixed with the rules, the mix that was fixed on
the validation days and scored ONCE on the 599 test stories of 3-7 Dec 2026: ranker's top candidate first, then the
model's words, unique, at most max_words:   rules 65.9% / 24.4%   model 65.8% / 35.1%   mix 69.3% / 35.1%
(share one word / two words with the reporter's own slug).

The "earlier subjects" and "similar stories" come from a context file (SLUG_MODEL_CONTEXT_FILE) built by
`python -m app.cli build-slug-context`; the reporter's latest subjects are topped up from the database.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import httpx

from app.config import get_settings
from app.services import slug_subject as S
from app.services.slug_facts import unsaid

log = logging.getLogger(__name__)

PROMPT_VERSION = "slug-1"  # the training prompt this file reproduces (samvadia-model/training/prompt.py)
SUBJECT_MAX_CHARS = 30
MAX_WORDS = 3
OPENING_CHARS = 900
USUAL_N = 6
SIMILAR_N = 3
SIMILAR_MIN_SCORE = 6.0
POSTINGS_CAP = 300
QUERY_WORDS = 30
CANDIDATES_SHOWN = 6
NUM_PREDICT = 24
NUM_CTX = 4096
REPETITION_PENALTY = 1.05
DEFAULT_CONTEXT = Path(r"C:\vartmaan\data\samvadia-cache\slug-model\context.json")

SYSTEM = (
    "You write the SUBJECT words of a Hindi news desk slug.\n"
    "Slug format: DDMMYY_CITY_SUBJECT_TYPE_REPORTER. You write only SUBJECT: 2 or 3 words, UPPERCASE Latin letters and "
    "digits, joined with underscores, at most 30 characters. Hindi words are written in Latin letters the way "
    "reporters type them. It says what the news is (event, person, place of the incident).\n"
    "Never use: the city or district name, the reporter's name, the date, numbers, the story type (AV, PKG, WT...), "
    "filler (POLICE, NEWS, KHABAR) unless nothing else fits.\n"
    "You are given the story opening, CANDIDATES (words a ranker found, * = reporters have used it in a slug before), "
    "RULE_PICK (the rules' answer), REPORTER_USUAL (this reporter's earlier subjects) and SIMILAR_PAST (subjects of "
    "earlier similar stories). Keep the house spelling. Use the rule pick when it is right; fix it when it is not.\n"
    "Answer with the subject only, nothing else."
)


# ---------------------------------------------------------------- the prompt (a copy of training/prompt.py)
def subject_text(words: list[str]) -> str:
    out: list[str] = []
    for w in words:
        w = re.sub(r"[^A-Z0-9]", "", w.upper())
        if not w or w in out:
            continue
        if len("_".join(out + [w])) > SUBJECT_MAX_CHARS or len(out) >= MAX_WORDS:
            break
        out.append(w)
    return "_".join(out)


def user_text(*, reporter: str, city: str, opening: list[str], candidates: list[tuple[str, bool]], rule_pick: list[str],
              usual: list[str], similar: list[str]) -> str:
    shown, used = [], 0
    for i, sentence in enumerate(opening, 1):
        line = f"{i}. {sentence.strip()}"
        if used + len(line) > OPENING_CHARS and shown:
            break
        shown.append(line[: OPENING_CHARS - used] if not shown else line)
        used += len(line)
    cand = ", ".join(w + ("*" if known else "") for w, known in candidates) or "-"
    return (f"REPORTER: {reporter or '-'}\nCITY: {city or '-'}\nSTORY OPENING:\n" + "\n".join(shown) + "\n"
            f"CANDIDATES: {cand}\nRULE_PICK: {'_'.join(rule_pick) or '-'}\n"
            f"REPORTER_USUAL: {' | '.join(usual) or '-'}\nSIMILAR_PAST: {' | '.join(similar) or '-'}")


def clean_answer(text: str | None) -> list[str]:
    """The model's answer as words: thinking block, quotes and a SUBJECT: label removed, A-Z0-9 only, at most 3, 30 chars."""
    t = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    first = next((ln for ln in t.splitlines() if ln.strip()), "")
    first = first.strip().strip("`'\" ").replace("SUBJECT:", "").replace("Subject:", "").strip()
    return [w for w in subject_text(re.split(r"[^A-Za-z0-9]+", first)).split("_") if w]


def mix(rule_candidates: list[str], model_words: list[str], skip: frozenset[str] = frozenset(),
        max_words: int = MAX_WORDS) -> list[str]:
    """The ranker's top candidate first, then the model's words; one entry per word (another spelling counts as the same),
    never a district or the reporter's name, within max_words and SUBJECT_MAX_CHARS. Fixed on validation, tested once."""
    out: list[str] = []
    for w in rule_candidates[:1] + model_words:
        if not w or w in skip or S.stem(w) in skip or any(S.same_word(w, x) for x in out):
            continue
        if len(out) >= max_words or len("_".join(out + [w])) > SUBJECT_MAX_CHARS:
            break
        out.append(w)
    return out


# ---------------------------------------------------------------- the context file
def stems_of(sentences: list[str]) -> set[str]:
    return {S.stem(w) for line in sentences for _, w in S.words_of(line)
            if len(w) >= 3 and not w[0].isdigit() and w not in S._STOP}


class Context:
    """Reporters' earlier subjects and an idf index of earlier stories (stems -> subject)."""

    def __init__(self, usual: dict[str, list[str]] | None = None, subjects: list[str] | None = None,
                 stem_lists: list[set[str]] | None = None):
        self.usual = usual or {}
        self.subjects = list(subjects or [])
        self.post: dict[str, list[int]] = defaultdict(list)
        self.df: Counter = Counter()
        for i, stems in enumerate(stem_lists or []):
            for s in stems:
                self.df[s] += 1
                lst = self.post[s]
                lst.append(i)
                if len(lst) > POSTINGS_CAP:
                    del lst[0]

    def similar(self, stems: set[str]) -> list[str]:
        n = len(self.subjects)
        idf = {s: math.log((n + 1) / (self.df[s] + 1)) for s in stems if self.df[s] >= 2}
        query = sorted(idf, key=lambda s: -idf[s])[:QUERY_WORDS]
        score: dict[int, float] = defaultdict(float)
        for s in query:
            for i in self.post[s]:
                score[i] += idf[s]
        out: list[str] = []
        for i, sc in sorted(score.items(), key=lambda kv: (-kv[1], -kv[0])):
            if sc < SIMILAR_MIN_SCORE:
                break
            subj = self.subjects[i]
            if subj and subj not in out:
                out.append(subj)
            if len(out) >= SIMILAR_N:
                break
        return out

    def usual_for(self, key: str | None) -> list[str]:
        return self.usual.get(key or "", [])[-USUAL_N:][::-1]

    def to_json(self, stem_lists: list[set[str]]) -> dict:
        vocab = sorted({s for st in stem_lists for s in st})
        index = {s: i for i, s in enumerate(vocab)}
        return {"version": 1, "prompt_version": PROMPT_VERSION, "usual": self.usual, "subjects": self.subjects,
                "vocab": vocab, "stems": [sorted(index[s] for s in st) for st in stem_lists]}

    @classmethod
    def from_json(cls, data: dict) -> "Context":
        vocab = data["vocab"]
        return cls(data.get("usual"), data["subjects"], [{vocab[i] for i in row} for row in data["stems"]])


def build_context(stories) -> tuple[Context, list[set[str]]]:
    """stories: (opening sentences, subject words, reporter key) in time order -> the reporters' last subjects and the index."""
    usual: dict[str, list[str]] = defaultdict(list)
    subjects: list[str] = []
    stem_lists: list[set[str]] = []
    for sentences, words, key in stories:
        answer = subject_text(words)
        if not answer:
            continue
        st = stems_of(sentences)
        if st:
            subjects.append(answer)
            stem_lists.append(st)
        if key and answer not in usual[key][-USUAL_N:]:
            usual[key].append(answer)
            del usual[key][:-USUAL_N * 2]
    return Context(dict(usual), subjects, stem_lists), stem_lists


_context: tuple[str, int, Context | None] | None = None


def context_stamp() -> int:
    """The context file's change time (0 when there is none): part of the choices' cache key."""
    try:
        return Path(get_settings().slug_model_context_file or DEFAULT_CONTEXT).stat().st_mtime_ns
    except OSError:
        return 0


def context() -> Context | None:
    """The context file, read again only when it changes. None when there is none or it cannot be read (the prompt then
    shows '-' for the reporter and similar-story lines); a bad file is logged once per change, not once per story."""
    global _context
    path = Path(get_settings().slug_model_context_file or DEFAULT_CONTEXT)
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return None
    if _context and _context[0] == str(path) and _context[1] == stamp:
        return _context[2]
    try:
        ctx: Context | None = Context.from_json(json.loads(path.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001  truncated JSON, a missing key, a bad index: the model still works without it
        log.exception("slug model context file %s cannot be read; using none until it changes", path)
        ctx = None
    _context = (str(path), stamp, ctx)
    return ctx


# ---------------------------------------------------------------- the call
Call = Callable[[list[dict]], str]


KEEP_LOADED = -1  # the one model stays in memory: the desk's Generate button must answer at once (owner, 22 Dec 2026)


KEEP_EVERY_SECONDS = 60
HOLD_HOURS = 24


def hold_file() -> Path:
    """Training needs the whole graphics card: while this file is there (and not forgotten), the model is left out."""
    return Path(get_settings().slug_model_context_file or DEFAULT_CONTEXT).with_name("hold")


def held() -> bool:
    try:
        return time.time() - hold_file().stat().st_mtime < HOLD_HOURS * 3600
    except OSError:
        return False


def stays_loaded() -> bool:
    """Ollama has the model in memory with no time to leave it. Raises when Ollama does not answer."""
    s = get_settings()
    r = httpx.get(f"{s.slug_llm_url.rstrip('/')}/api/ps", timeout=10)
    r.raise_for_status()
    name = s.slug_model_name.removesuffix(":latest")
    mine = next((m for m in r.json().get("models") or [] if str(m.get("name", "")).removesuffix(":latest") == name), None)
    year = str((mine or {}).get("expires_at") or "")[:4]
    return year.isdigit() and int(year) > datetime.now().year + 1


def keep_loaded(stop: threading.Event | None = None) -> None:
    """Runs for as long as the API does: whatever unloads the model or gives it a time to leave (another program's call,
    a restart of Ollama), it is back within a minute."""
    stop, down = stop or threading.Event(), False
    while True:
        try:
            down = not held() and not stays_loaded() and not load(quiet=down)
        except Exception as e:  # noqa: BLE001  Ollama is down: said once, not every minute
            if not down:
                log.warning("slug model cannot be checked: %s: %s", type(e).__name__, e)
            down = True
        if stop.wait(KEEP_EVERY_SECONDS):
            return


def load(quiet: bool = False) -> bool:
    """Put the model in memory (no words asked). True when it is. Never raises: without it the
    first Generate is only slower. quiet: a failure was said already."""
    s = get_settings()
    try:
        httpx.post(f"{s.slug_llm_url.rstrip('/')}/api/generate", timeout=120, json={
            "model": s.slug_model_name, "keep_alive": KEEP_LOADED, "options": {"num_ctx": NUM_CTX}}).raise_for_status()
        log.info("slug model %s is loaded", s.slug_model_name)
        return True
    except Exception as e:  # noqa: BLE001
        if not quiet:
            log.warning("slug model not loaded: %s: %s", type(e).__name__, e)
        return False


def ollama_call(messages: list[dict], temperature: float = 0) -> str:
    s = get_settings()
    payload = {"model": s.slug_model_name, "messages": messages, "stream": False, "think": False, "keep_alive": KEEP_LOADED,
               "options": {"temperature": temperature, "num_predict": NUM_PREDICT, "num_ctx": NUM_CTX,
                           "repeat_penalty": REPETITION_PENALTY}}
    r = httpx.post(f"{s.slug_llm_url.rstrip('/')}/api/chat", json=payload, timeout=s.slug_llm_timeout_seconds)
    r.raise_for_status()
    return ((r.json().get("message") or {}).get("content")) or ""


def _named(word: str, rules: "S.SubjectPick") -> bool:
    """The story has this name, in any spelling: सिंह is SINH here and SINGH in the slugs."""
    spelling = S.lexicon().spelling
    said = {c.word for c in rules.candidates}
    for _, w in S.words_of(rules.story):
        said.update((w, S.stem(w), spelling.get(S.stem(w)) or w))
    return any(S.same_word(word, w) for w in said)


def model_words(rules: "S.SubjectPick", *, reporter: str | None, city: str | None, reporter_key: str | None,
                db_usual: list[str] | None = None, call: Call | None = None, temperature: float = 0,
                people: frozenset[str] = frozenset()) -> list[str]:
    """The model's own subject words (before the mix), [] when it fails or says nothing usable. Never raises.
    temperature > 0 gives a different answer each time (the desk's magic button); 0 is the answer the slug is built from.
    rules: slug_subject.pick(...) for this story. db_usual: the reporter's latest subjects from the database, newest first.
    people: every reporter's name words; one of them is only used when the story has it (it is habit otherwise)."""
    if not rules.sentences or not rules.candidates:
        return []
    if call is None and held():  # training has the graphics card: asking would load the model beside it
        return []
    started = time.monotonic()
    try:
        ctx = context()
        usual = list(db_usual or [])
        for u in (ctx.usual_for(reporter_key) if ctx else []):
            if u not in usual:
                usual.append(u)
        user = user_text(reporter=(reporter or "").upper(), city=city or "", opening=rules.sentences,
                         candidates=[(c.word, c.known) for c in rules.candidates[:CANDIDATES_SHOWN]], rule_pick=rules.words,
                         usual=usual[:USUAL_N], similar=ctx.similar(stems_of(rules.sentences)) if ctx else [])
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
        send = call or (ollama_call if temperature == 0 else (lambda msgs: ollama_call(msgs, temperature)))
        return [w for w in clean_answer(send(messages))
                if not rules.story or not (unsaid(w, rules.story) or w in people and not _named(w, rules))]
    except httpx.TimeoutException:
        log.warning("slug model timed out after %.1fs", time.monotonic() - started)
    except Exception as e:  # noqa: BLE001  the model is down, a 4xx, bad JSON: the rules answer at once
        log.warning("slug model failed: %s: %s", type(e).__name__, e)
    return []


def pick(rules: "S.SubjectPick", *, reporter: str | None, city: str | None, reporter_key: str | None,
         db_usual: list[str] | None = None, skip: frozenset[str] = frozenset(), max_words: int = MAX_WORDS,
         call: Call | None = None, people: frozenset[str] = frozenset()) -> list[str]:
    """The mixed subject words, [] when the model gives nothing (the caller then uses the rules' words)."""
    words = model_words(rules, reporter=reporter, city=city, reporter_key=reporter_key, db_usual=db_usual, call=call,
                        people=people)
    return mix([c.word for c in rules.candidates], words, skip, max_words) if words else []
