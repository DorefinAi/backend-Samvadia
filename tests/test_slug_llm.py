"""slug_llm: subject words from the local LLM, cleaned; [] on any failure so the rules answer. No network here:
every test passes a fake model call."""
import json
import logging

import httpx
import pytest

from app.services import slug_llm, slug_subject
from app.services.districts import seed_districts
from app.services.slug import build_slug, slug_error

SKIP = slug_subject.district_words(seed_districts())
STORY = """रिपोर्टर- संजय प्रजापत
मोबाइल 9000007002
एंकर- चूरू। सर्राफा बाजार में दिनदहाड़े चोरी, दुकानदारों ने हंगामा किया और दुकानें बंद रखीं।"""


def answering(*answers):
    """A fake model call that gives these answers in turn (an exception is raised), recording what it was sent."""
    sent = []

    def call(messages):
        sent.append(messages)
        a = answers[min(len(sent), len(answers)) - 1]
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, str) else json.dumps(a)
    call.sent = sent
    return call


def test_picks_the_models_words():
    call = answering({"subject": ["THEFT", "PROTEST"]})
    assert slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, call=call) == ["THEFT", "PROTEST"]
    assert len(call.sent) == 1


def test_the_model_reads_the_cleaned_opening_and_is_told_the_reporter():
    call = answering({"subject": ["THEFT"]})
    slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, call=call)
    system, user = call.sent[0]
    assert system["role"] == "system" and '{"subject"' in system["content"]
    assert "सर्राफा बाजार" in user["content"]
    assert "9000007002" not in user["content"] and "रिपोर्टर" not in user["content"]  # paperwork gone
    assert "Sanjay Prajapat" in user["content"]


@pytest.mark.parametrize("answer, expected", [
    ({"subject": ["road accident", "Jaipur"]}, ["ROAD", "ACCIDENT"]),  # split, place dropped
    ({"subject": "WATER PROTEST"}, ["WATER", "PROTEST"]),  # a string instead of a list
    ({"subject": ["THE", "NEWS", "2026", "AV", "PROTEST"]}, ["PROTEST"]),  # filler, numbers, story type
    ({"subject": ["SANJAY", "THEFT"]}, ["THEFT"]),  # the reporter's name
    ({"subject": ["चोरी"]}, ["CHORI"]),  # Hindi is transliterated
    ({"subject": ["THEFT", "THEFT", "theft"]}, ["THEFT"]),
    ({"subject": ["A", "B", "MEETING", "PROTEST", "WATER", "CRISIS"]}, ["MEETING", "PROTEST", "WATER"]),  # max_words
    ({"subject": ["SUPERCALIFRAGILISTIC", "FIRE"]}, ["FIRE"]),  # no runaway words
])
def test_answers_are_cleaned_to_slug_words(answer, expected):
    assert slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, call=answering(answer)) == expected


def test_words_fit_the_subject_length():
    got = slug_llm.pick(STORY, None, SKIP, 3, call=answering({"subject": ["INFRASTRUCTURE", "DEVELOPMENT", "REVIEW"]}))
    assert got == ["INFRASTRUCTURE", "DEVELOPMENT"]
    assert len("_".join(got)) <= slug_subject.SUBJECT_MAX_CHARS


@pytest.mark.parametrize("junk", ["not json", "", "[]", "null", json.dumps({"words": ["FIRE"]}),
                                  json.dumps({"subject": [1, None, {}]}), json.dumps({"subject": ["JAIPUR", "THE"]})])
def test_junk_twice_gives_nothing(junk):
    call = answering(junk)
    assert slug_llm.pick(STORY, None, SKIP, 3, call=call) == []
    assert len(call.sent) == 2  # one retry, no more


def test_junk_then_a_good_answer_is_retried_once():
    call = answering("oops", {"subject": ["FIRE"]})
    assert slug_llm.pick(STORY, None, SKIP, 3, call=call) == ["FIRE"]
    assert len(call.sent) == 2


def test_a_network_error_is_retried_once():
    call = answering(httpx.ConnectError("refused"), {"subject": ["FIRE"]})
    assert slug_llm.pick(STORY, None, SKIP, 3, call=call) == ["FIRE"]
    call = answering(httpx.ConnectError("refused"))
    assert slug_llm.pick(STORY, None, SKIP, 3, call=call) == []
    assert len(call.sent) == 2


def test_a_timeout_is_not_retried():
    call = answering(httpx.ReadTimeout("slow"), {"subject": ["FIRE"]})
    assert slug_llm.pick(STORY, None, SKIP, 3, call=call) == []
    assert len(call.sent) == 1


def test_any_other_error_gives_nothing_and_never_raises(caplog):
    caplog.set_level(logging.WARNING)
    assert slug_llm.pick(STORY, None, SKIP, 3, call=answering(ValueError("bug"))) == []
    assert "slug LLM failed" in caplog.text


def test_empty_text_asks_nothing():
    call = answering({"subject": ["FIRE"]})
    assert slug_llm.pick("", None, SKIP, 3, call=call) == [] and slug_llm.pick(None, None, SKIP, 3, call=call) == []
    assert call.sent == []


def test_the_words_build_a_valid_slug():
    from datetime import datetime, timezone
    words = slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, call=answering({"subject": ["THEFT", "PROTEST"]}))
    slug = build_slug(datetime(2026, 12, 8, 6, tzinfo=timezone.utc), "CHU", " ".join(words), "AV", "SANJAY")
    assert slug == "081226_CHU_THEFT_PROTEST_AV_SANJAY" and slug_error(slug) is None


def test_ollama_call_sends_think_false_json_and_a_bigger_num_predict(monkeypatch):
    sent = {}

    def fake_post(url, json=None, timeout=None):
        sent.update(url=url, json=json, timeout=timeout)
        return httpx.Response(200, json={"message": {"content": '{"subject": ["FIRE"]}'}},
                              request=httpx.Request("POST", url))
    monkeypatch.setattr(slug_llm.httpx, "post", fake_post)
    assert slug_llm.pick(STORY, None, SKIP, 3) == ["FIRE"]
    body = sent["json"]
    assert sent["url"].endswith("/api/chat") and body["think"] is False and body["format"] == "json"
    assert body["stream"] is False and body["options"]["num_predict"] >= 250
    assert body["model"] == "samvadia-slug:latest" and sent["timeout"] == 20


def test_ollama_5xx_is_retried_then_gives_nothing(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append(url)
        return httpx.Response(503, request=httpx.Request("POST", url))
    monkeypatch.setattr(slug_llm.httpx, "post", fake_post)
    assert slug_llm.pick(STORY, None, SKIP, 3) == []
    assert len(calls) == 2


def test_the_rules_words_are_a_hint_and_the_top_one_fills_the_last_place():
    call = answering({"subject": ["BAITHAK", "SARRAFA"]})
    got = slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, hint=["BETHAK", "HANGAMA", "DUKAN"], call=call)
    assert got == ["BAITHAK", "SARRAFA", "HANGAMA"]  # BETHAK is BAITHAK in another spelling: the next one is taken
    assert "BETHAK, HANGAMA, DUKAN" in call.sent[0][1]["content"]


def test_the_hint_never_offers_places_or_the_reporter():
    call = answering({"subject": ["CHORI"]})
    got = slug_llm.pick(STORY, "Sanjay Prajapat", SKIP, 3, hint=["CHURU", "SANJAY", "HANGAMA"], call=call)
    assert got == ["CHORI", "HANGAMA"]
    assert "CHURU" not in call.sent[0][1]["content"].split("best first")[1]


def test_merge_keeps_two_llm_words_and_the_length_limit():
    assert slug_llm.merge(["A1", "B2", "C3"], ["HANGAMA"], 3) == ["A1", "B2", "HANGAMA"]
    assert slug_llm.merge(["INFRASTRUCTURE", "DEVELOPMENT"], ["HANGAMA"], 3) == ["INFRASTRUCTURE", "DEVELOPMENT"]
    assert slug_llm.merge(["FIRE"], ["FIRE", "AAG"], 2) == ["FIRE", "AAG"]
    assert slug_llm.merge(["FIRE", "SHOP"], ["HANGAMA"], 2) == ["FIRE", "SHOP"]


def test_with_a_hint_a_failed_llm_still_gives_nothing():
    assert slug_llm.pick(STORY, None, SKIP, 3, hint=["HANGAMA"], call=answering("junk")) == []


# ---------------------------------------------------------------- intake._picked_subject: LLM first, rules as fallback
def _intake_case(monkeypatch, enabled: bool, llm_words):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from uuid import uuid4

    from app import intake
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "slug_llm_enabled", enabled)
    monkeypatch.setattr(intake, "_district_words", lambda db: SKIP)
    monkeypatch.setattr(intake, "_people", lambda db: frozenset())
    asked = []

    def fake_llm(text, reporter_name, district_words, max_words, *, received=None, hint=None, call=None):
        asked.append((reporter_name, max_words, received, hint))
        return list(llm_words)
    monkeypatch.setattr(intake.slug_llm, "pick", fake_llm)
    rules = SimpleNamespace(words=["CHORI", "HANGAMA"], candidates=[SimpleNamespace(word="HANGAMA"),
                                                                     SimpleNamespace(word="CHORI")])
    monkeypatch.setattr(intake.slug_subject, "pick", lambda *a, **k: rules)
    item = SimpleNamespace(id=uuid4(), body=STORY, headline=None, sender_contact=None,
                           received_at=datetime(2026, 12, 8, 6, tzinfo=timezone.utc))
    reporter = SimpleNamespace(name="Sanjay Prajapat", email_list=[])
    return intake._picked_subject(None, item, reporter), asked


def test_intake_off_uses_the_rules_and_never_asks_the_llm(monkeypatch):
    got, asked = _intake_case(monkeypatch, False, ["THEFT"])
    assert got == "CHORI HANGAMA" and asked == []


def test_intake_on_takes_the_llm_words(monkeypatch):
    from datetime import date
    got, asked = _intake_case(monkeypatch, True, ["THEFT", "PROTEST"])
    assert got == "THEFT PROTEST"
    assert asked == [("Sanjay Prajapat", 3, date(2026, 12, 8), ["HANGAMA", "CHORI"])]  # the rules' ranked words


def test_intake_on_falls_back_to_the_rules_when_the_llm_gives_nothing(monkeypatch):
    got, asked = _intake_case(monkeypatch, True, [])
    assert got == "CHORI HANGAMA" and len(asked) == 1


def test_the_setting_is_off_by_default():
    from app.config import Settings
    assert Settings().slug_llm_enabled is False
