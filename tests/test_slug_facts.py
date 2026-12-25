"""A slug says only what its story says (owner, 22 Dec 2026), and the slug model stays in memory."""
import os
import threading
import time

import pytest

from app.services import slug_model as M
from app.services import slug_subject as S
from app.services.slug import dated
from app.services.slug_facts import unsaid

RESCUE = "उदयपुर की फतहसागर झील में नाव पलटने से दो पर्यटक घायल हो गए। गोताखोरों ने सभी को सुरक्षित बाहर निकाला।"
BODY = "गोताखोरों ने तालाब से युवक का शव निकाला।"


@pytest.mark.parametrize("word, story, wrong", [
    ("SHAV", RESCUE, True), ("SHAV", BODY, False), ("MOT", BODY, False), ("ACCIDENT", RESCUE, False),
    ("CHORI", "सीसीटीवी कैमरे लगाए गए", True), ("CHORI", "घर से जेवरात चुराए", False),
    ("ACB", "जयपुर में नई बीयूरो बैठक", True), ("ACB", "एसीबी ने पटवारी को पकड़ा", False),
    ("GIRAFTAR", "पुलिस ने आरोपी को दबोचा", False), ("HATYA", "युवक की मौत हो गई", True),
    ("FIRE", "दमकल ने आग बुझाई", False), ("AAG", "भीड़ पर काबू पाया", True), ("NAV", RESCUE, False), ("BODYBUILDER", RESCUE, False),
    ("SHAV", RESCUE.replace("सभी को", "तलाश कर सभी को"), True), ("SHAV", "केशव नगर में अमृत योजना, स्मृति वन", True),
    ("MOT", "आग लगी लेकिन कोई मौत नहीं हुई", True), ("MOT", "हादसे में किसी की मौत नहीं हुई", True), ("MOT", "युवक की मौत।", False), ("SHAV", "बॉडी मोर्चरी में रखवाई", False),
    ("AAG", "आगे की कार्रवाई, आगामी बैठक", True), ("ACCIDENT", "आरोपी गिरफ्तार", True), ("HATYA", "युवक ने आत्महत्या की", True),
    ("CHORI", "सड़क पार कर रहे थे", True), ("DEATH", "he studied here", True), ("ACB", "ए.सी.बी. की कार्रवाई", False),
    ("GIRAFTAR", "आरोपी को पकडा", False), ("GIRAFTAR", "आरोपी को पकड़ा", False), ("ACCIDENT", "बाइक फिसली", False),
    ("CHORAHA", "चौराहे पर जाम", False), ("SHAVITRI", "पूजा", False), ("DEADLINE", "अंतिम तारीख", False), ("LASHKAR", "x", False),
    ("AAGAMAN", "मुख्यमंत्री का दौरा", False), ("MOTI", "मेला भरा", False), ("LUTIYENS", "दिल्ली", False)])
def test_a_claim_needs_the_story_to_say_it(word, story, wrong):
    assert unsaid(word, story) is wrong


def _habit() -> S.Lexicon:
    s = S.stem(next(w for _, w in S.words_of("गोताखोरों")))
    return S.Lexicon({s: 60}, {s: 5}, {}, {s: ("SHAV", 30)})


def test_the_rules_leave_a_habit_out_when_the_story_does_not_say_it():
    said, unsaid_ = S.pick(BODY, words=_habit()), S.pick("गोताखोरों ने सभी को सुरक्षित बाहर निकाला।", words=_habit())
    assert "SHAV" in [c.word for c in said.candidates]
    words = [c.word for c in unsaid_.candidates]
    assert words and "SHAV" not in words


def test_what_the_story_says_further_down_counts():
    late = "पुलिस मौके पर पहुंची। " + "जांच जारी है। " * 60 + "\n" + "गोताखोरों ने तलाश की।\nयुवक की मौत हो गई।"
    assert not unsaid("SHAV", S.pick(late, words=_habit()).story)


def test_the_models_unsaid_word_is_left_out():
    rules = S.pick(RESCUE, words=S.Lexicon())
    assert M.model_words(rules, reporter="A", city="UDR", reporter_key=None, call=lambda _: "NAV_PALTI_SHAV") == ["NAV", "PALTI"]


@pytest.mark.parametrize("slug, name", [
    ("BUS_HADSA", "221226_BUS_HADSA"), ("221226_JPR_BUS_AV_X", "221226_JPR_BUS_AV_X"), ("22_12_26_Jpr_Mandi", "22_12_26_Jpr_Mandi"),
    ("JPR_BUS_22122026", "JPR_BUS_22122026"), ("22_DEC_BUS", "22_DEC_BUS"), ("302015_PIN", "221226_302015_PIN"), ("WARD_12_15_20_PANI", "221226_WARD_12_15_20_PANI"), ("5_MARKET_BAND", "221226_5_MARKET_BAND"),
    ("WARD_12_PANI", "221226_WARD_12_PANI")])
def test_an_undated_slug_gets_its_day_in_the_folder_name(slug, name):
    assert dated(slug, "221226") == name


class _Ollama:
    def __init__(self, monkeypatch, tmp_path, models):
        self.models, self.loads = models, 0
        monkeypatch.setattr(M, "hold_file", lambda: tmp_path / "hold")
        monkeypatch.setattr(M.httpx, "get", self.get)
        monkeypatch.setattr(M.httpx, "post", self.post)

    def raise_for_status(self): ...
    def json(self): return {"models": self.models}
    def get(self, url, timeout): return self

    def post(self, url, timeout, json):
        assert json["keep_alive"] == -1 and json["options"] == {"num_ctx": M.NUM_CTX}
        self.loads += 1
        return self


def _one_look():
    stop = threading.Event()
    stop.set()
    M.keep_loaded(stop)


@pytest.mark.parametrize("models, loads", [
    ([], 1), ([{"name": "samvadia-slug:latest", "expires_at": "2026-12-22T18:03:46+05:30"}], 1),
    ([{"name": "samvadia-slug:latest", "expires_at": "2319-04-03T17:25:19+05:30"}], 0)])
def test_the_model_is_put_back_when_it_is_gone_or_about_to_go(monkeypatch, tmp_path, models, loads):
    o = _Ollama(monkeypatch, tmp_path, models)
    _one_look()
    assert o.loads == loads


def test_training_holds_the_model_out_but_not_for_ever(monkeypatch, tmp_path):
    o = _Ollama(monkeypatch, tmp_path, [])
    (tmp_path / "hold").write_text("training")
    _one_look()
    assert o.loads == 0
    old = time.time() - 25 * 3600
    os.utime(tmp_path / "hold", (old, old))
    _one_look()
    assert o.loads == 1


def test_ollama_down_does_not_stop_the_keeper(monkeypatch, tmp_path):
    o = _Ollama(monkeypatch, tmp_path, [])

    def down(url, timeout): raise M.httpx.ConnectError("no")
    monkeypatch.setattr(M.httpx, "get", down)
    _one_look()
    assert o.loads == 0


def test_a_story_in_training_time_does_not_ask_the_model(monkeypatch, tmp_path):
    o = _Ollama(monkeypatch, tmp_path, [])
    (tmp_path / "hold").write_text("training")
    assert M.model_words(S.pick(BODY, words=S.Lexicon()), reporter="A", city="UDR", reporter_key=None) == [] and o.loads == 0


def test_an_odd_answer_from_ollama_still_loads_the_model(monkeypatch, tmp_path):
    o = _Ollama(monkeypatch, tmp_path, [{"name": "samvadia-slug:latest", "expires_at": "soon"}])
    _one_look()
    assert o.loads == 1


@pytest.mark.parametrize("old, new", [
    ("/Bhilwara/DEC/221226_BUS_HADSA", "/Bhilwara/DEC/221226_BUS_AAG"), ("/Vartamaan_DND/X", "/Vartamaan_DND/221226_BUS_AAG"),
    ("/A/DEC26/221226_BUS_HADSA", "/A/DEC26/221226_BUS_AAG"),
    ("/Jaipur/DEC/221226/BUS_HADSA", "/Jaipur/DEC/221226/BUS_AAG"), ("/SIKAR/DEC/04_DEC/X", "/SIKAR/DEC/04_DEC/BUS_AAG")])
def test_a_renamed_folder_keeps_its_day(old, new):
    from app.services.slug import renamed_folder
    assert renamed_folder(old, "BUS_AAG", "221226") == new


@pytest.mark.parametrize("word, story, wrong", [
    ("NHAI", "सड़क पर गड्ढे से हादसा", True), ("NHAI", "एनएचएआई ने टोल बढ़ाया", False), ("NHAI", "राष्ट्रीय राजमार्ग पर जाम", False),
    ("BJP", "भाजपा की बैठक", False), ("BJP", "पार्षद का धरना", True), ("CONGRESS", "कांग्रेस का प्रदर्शन", False),
    ("JDA", "जेडीए की कार्रवाई", False), ("JDA", "नगर निगम की कार्रवाई", True), ("PHED", "जलदाय विभाग की लापरवाही", False),
    ("CBI", "सी.बी.आई. ने छापा मारा", False), ("JDA", "जे. डी. ए. की टीम", False), ("NHAI", "N.H.A.I. ने कहा", False),
    ("PWD", "पी.डब्ल्यू.डी. की सड़क", False), ("BJP", "बी.जे.पी. की बैठक", False), ("SOG", "एस.ओ.जी. की दबिश", False),
    ("CBI", "जयपुर में सीबीएसई परीक्षा", True)])
def test_an_agency_is_only_named_when_the_story_names_it(word, story, wrong):
    assert unsaid(word, story) is wrong


def test_the_model_never_adds_a_name_the_story_does_not_have():
    story = "जयपुर में रमेश सिंह ने पानी की समस्या को लेकर धरना दिया और कलेक्टर को ज्ञापन सौंपा।"
    rules = S.pick(story)
    people = frozenset({"SINGH", "RAMESH", "DINESH"})
    ask = lambda _: "DINESH_RAMESH_DHARNA"  # noqa: E731
    assert M.model_words(rules, reporter="A", city="x", reporter_key=None, call=ask, people=people) == ["RAMESH", "DHARNA"]
    assert M.model_words(rules, reporter="A", city="x", reporter_key=None, call=lambda _: "SINGH_DHARNA", people=people) == ["SINGH", "DHARNA"]
