"""slug_subject: the SUBJECT words of a house slug, picked from story text the way reporters pick them."""
import json
import random

import pytest

from app.services import slug_subject as ss
from app.services.districts import seed_districts
from app.services.slug import build_slug, slug_error

SKIP = ss.district_words(seed_districts())
# A small word list in the shape `learn-slug-words` writes: (seen, slugged, spelling) per stem
WORDS = ss.Lexicon.from_json({"words": {
    "BAITHAK": [40, 20, "BAITHAK"], "CHOR": [26, 11, "CHORI"], "HANGAM": [9, 7, "HANGAMA"], "PULIS": [233, 1, ""],
    "BATAY": [225, 0, ""], "ADHIKAR": [175, 2, ""], "MANDIR": [30, 4, ""]}})

WHATSAPP = """नमस्ते सर
रिपोर्टर- संजय प्रजापत
लोकेशन- चूरू
मोबाइल 9000007002
एंकर- चूरू। सर्राफा बाजार में दिनदहाड़े चोरी, पुलिस ने बताया अधिकारी मौके पर पहुंचे।
वीओ- बाजार में दुकानदारों ने हंगामा किया और चोरी के विरोध में दुकानें बंद रखीं।"""


def test_paperwork_labels_dateline_and_phones_are_dropped():
    lines = ss.clean_lines(WHATSAPP)
    assert lines[0].startswith("सर्राफा बाजार")  # label line, greeting, "एंकर-" and "चूरू।" gone
    assert not any("रिपोर्टर" in l or "लोकेशन" in l or "90000" in l or "नमस्ते" in l for l in lines)


def test_the_slug_line_itself_is_paperwork():
    assert ss.clean_lines("021226_JPR_REVENUE_MEETING_AV_RITURAJ\nराजस्व प्रकरणों के त्वरित निस्तारण पर जोर दिया गया") \
        == ["राजस्व प्रकरणों के त्वरित निस्तारण पर जोर दिया गया"]


def test_picks_topic_words_not_greeting_place_police_or_reporter():
    got = ss.pick(WHATSAPP, skip=SKIP | ss.name_words("Sanjay Prajapat"), words=WORDS)
    assert "CHORI" in got.words  # the house spelling of चोरी
    assert not {"NAMASTE", "CHURU", "PULIS", "BATAYA", "SANJAY", "ENKAR"} & set(got.words)
    assert 1 <= len(got.words) <= 3 and len("_".join(got.words)) <= 30


def test_words_come_back_in_text_order():
    # हंगामा scores above बैठक but comes after it: the best two, put back in text order
    got = ss.pick("मंदिर के पास बैठक के बाद व्यापारियों का हंगामा हुआ", words=WORDS, max_words=2)
    assert WORDS.score("HANGAM") > WORDS.score("BAITHAK")
    assert got.words == ["BAITHAK", "HANGAMA"]


def test_a_word_reporters_never_slug_is_skipped_even_when_first():
    assert "PULIS" not in ss.pick("पुलिस ने बताया कि गांव में आग लगी और मकान जला", words=WORDS).words


def test_the_opening_sentence_counts_most():
    # the same word list score in both sentences: the opening one wins
    words = ss.Lexicon.from_json({"words": {"KALASH": [10, 5, ""], "BHAJAN": [10, 5, ""]}})
    text = "गांव में कलश यात्रा निकाली गई। मंदिर में भजन संध्या का आयोजन हुआ।"
    assert ss.pick(text, words=words, max_words=1).words == ["KALASH"]


def test_numbers_and_ordinals_are_not_subject_words():
    words = ss.pick("27वें पोलो सीजन का आगाज 2026 में होगा जोधपुर", words=ss.Lexicon()).words
    assert not any(w[0].isdigit() for w in words)


@pytest.mark.parametrize("text", ["", None, "नमस्ते सर", "एंकर-", "9000007002", "Visuals in whatsapp"])
def test_nothing_usable_gives_no_words(text):
    assert ss.pick(text, words=WORDS).words == []


def test_the_pick_builds_a_valid_house_slug():
    from datetime import datetime, timezone
    words = ss.pick(WHATSAPP, skip=SKIP, words=WORDS).words
    slug = build_slug(datetime(2026, 12, 2, 6, tzinfo=timezone.utc), "CHU", " ".join(words), "AV", "SANJAY")
    assert slug_error(slug) is None and slug.startswith("021226_CHU_")


def test_llm_hint_carries_the_opening_the_ranked_words_and_the_pick():
    hint = ss.pick(WHATSAPP, skip=SKIP, words=WORDS).llm_hint()
    assert hint["opening"][0].startswith("सर्राफा बाजार")
    assert hint["rule_pick"] and hint["candidates"][0]["score"] >= hint["candidates"][-1]["score"]
    assert {"word", "written", "score", "sentence", "reporters_use_it"} <= set(hint["candidates"][0])
    json.dumps(hint, ensure_ascii=False)  # plain data, ready for a prompt


@pytest.mark.parametrize("a, b", [("BAITHAK", "BETHAK"), ("BHAIRAW", "BHAIRAV"), ("MAHILAAARAKSHAN", "AARAKSHAN"),
                                  ("GIRFTAR", "GIRAPHTAR"), ("CHORI", "CHORI")])
def test_same_word_across_spellings(a, b):
    assert ss.same_word(a, b)


@pytest.mark.parametrize("a, b", [("CHORI", "HADSA"), ("AAG", "AAJ"), ("MELA", "MAHILA")])
def test_different_words(a, b):
    assert not ss.same_word(a, b)


def test_learn_counts_and_takes_the_reporters_spelling():
    story = ("{slug}\nएंकर- गांव में दिनदहाड़े चोरी की वारदात, पुलिस ने बताया जांच जारी है।", "CHORI VARDAT", "RAM",
             "{slug}")
    stories = [(t.format(slug=f"0{d}1226_JPR_CHORI_VARDAT_AV_RAM"), s, r, k.format(slug=f"0{d}1226_JPR_CHORI_VARDAT_AV_RAM"))
               for d in range(1, 4) for t, s, r, k in [story]]
    words, used = ss.learn(stories)
    assert used == 3
    assert words.slugged[ss.stem("CHORI")] == 3 and words.spelling[ss.stem("CHORI")] == "CHORI"
    assert ss.stem("PULIS") in words.seen and ss.stem("PULIS") not in words.slugged
    assert ss.evaluate(stories, words)["one_word"] == 3


def test_word_list_round_trips_and_ships_with_the_app(monkeypatch):
    monkeypatch.delenv(ss.LEXICON_ENV, raising=False)  # the shipped list, whatever this machine sets
    words, _ = ss.learn([("गांव में चोरी की वारदात हुई और जांच जारी है", "CHORI", None, None)] * 2)
    again = ss.Lexicon.from_json(json.loads(json.dumps(words.to_json(2))))
    assert again.score(ss.stem("CHORI")) == words.score(ss.stem("CHORI"))
    shipped = ss.lexicon()
    assert len(shipped.seen) > 1000 and shipped.never(ss.stem("PULIS"))


def test_a_broken_word_list_falls_back_to_none(tmp_path, monkeypatch):
    bad = tmp_path / "slug_words.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(ss.LEXICON_ENV, str(bad))
    assert ss.lexicon().seen == {} and ss.pick(WHATSAPP).words  # still picks, unweighted
    monkeypatch.setenv(ss.LEXICON_ENV, str(tmp_path / "missing.json"))
    assert ss.lexicon().seen == {}


def test_never_raises(monkeypatch):
    monkeypatch.delenv(ss.LEXICON_ENV, raising=False)
    rng = random.Random(11)
    alphabet = "एंकर-:।. \nचोरीपुलिसबैठक0123456789ABCslug_/\"'()नमस्ते"
    for _ in range(1500):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
        ss.pick(text, skip=SKIP).llm_hint()


def test_label_words_do_not_swallow_real_opening_lines():
    """Review 2 Dec 2026: नोट matched नोटबंदी, जिला matched जिला कलेक्टर, खबर cut खबरों; real openers were lost."""
    from app.services.slug_subject import clean_lines

    kept = ["स्थानीय पुलिस ने आज सुबह शहर में बड़ी कार्रवाई की", "जिला कलेक्टर ने आज बैठक में अधिकारियों को निर्देश दिए",
            "तहसीलदार ने आज मौके पर पहुंचकर जांच शुरू की", "नोटबंदी के बाद व्यापारियों की हालत खराब रही है"]
    for line in kept:
        assert clean_lines(line) == [line]
    assert clean_lines("खबरों के अनुसार शहर में आग लगी आज सुबह") == ["खबरों के अनुसार शहर में आग लगी आज सुबह"]
    for paperwork in ["नोट: विजुअल्स मेल पर भेजे हैं कृपया देख लें", "जिला: जयपुर ग्रामीण क्षेत्र का मामला है यह",
                      "रिपोर्टर नरेश शर्मा जयपुर से भेजी खबर"]:
        assert clean_lines(paperwork) == []


@pytest.mark.parametrize("paperwork", ["नोटः विजुअल्स व्हाट्सएप पर भेजे हैं कृपया देखें", "मोबाइल 9000007002 पर संपर्क करें आप",
                                       "मो. नं. 9000007002 संजय प्रजापत चूरू जिला"])
def test_field_labels_with_visarga_or_a_number_are_paperwork(paperwork):
    assert ss.clean_lines(paperwork) == []


def test_a_word_that_opens_a_sentence_is_kept_without_a_separator():
    assert ss.clean_lines("खबर में अरावली की नई परिभाषा पर सुनवाई टली") == ["खबर में अरावली की नई परिभाषा पर सुनवाई टली"]
    assert ss.clean_lines("खबर: अरावली की नई परिभाषा पर सुनवाई टली") == ["अरावली की नई परिभाषा पर सुनवाई टली"]


def test_a_new_word_list_is_read_without_a_restart(tmp_path, monkeypatch):
    import os
    path = tmp_path / "words.json"
    monkeypatch.setenv(ss.LEXICON_ENV, str(path))
    path.write_text(json.dumps({"words": {"CHOR": [5, 4, "CHORI"]}}), encoding="utf-8")
    assert ss.lexicon().spelling == {"CHOR": "CHORI"}
    path.write_text(json.dumps({"words": {"HADS": [5, 4, "HADSA"]}}), encoding="utf-8")
    os.utime(path, ns=(1, 10**18))  # a later modification time, as a rewrite would give
    assert ss.lexicon().spelling == {"HADS": "HADSA"}


def test_phone_numbers_go_but_dates_and_times_stay():
    lines = ss.clean_lines("आज 02-12-2026 को 10:30 - 11:00 बजे बैठक होगी, संपर्क 9000007002 या +91 90000 07002")
    assert lines and "02-12-2026" in lines[0] and "10:30 - 11:00" in lines[0]
    assert "9000007002" not in lines[0] and "07002" not in lines[0]


@pytest.mark.parametrize("line", ["10:30 बजे कलेक्ट्रेट में बैठक होगी आज सुबह", "भीषण आग। दो मकान जलकर खाक हो गए आज",
                                  "संवाददाता सम्मेलन में मंत्री ने बजट पर बात की",
                                  "दिनांक 2 दिसंबर को शहर में भीषण सड़क हादसा हुआ",
                                  "Mob lynching case in the city court today"])
def test_story_openers_that_look_like_labels_or_datelines_are_kept(line):
    """Review 3 Dec 2026: a time, a two-word headline sentence and label-like openers were dropped or cut."""
    assert ss.clean_lines(line) == [line]


@pytest.mark.parametrize("line, kept", [("ब्यावर। शहर में भैरव अष्टमी मनाई गई आज", "शहर में भैरव अष्टमी मनाई गई आज"),
                                        ("जयपुर ग्रामीण। शहर में भैरव अष्टमी मनाई गई", "शहर में भैरव अष्टमी मनाई गई")])
def test_a_dateline_goes(line, kept):
    assert ss.clean_lines(line) == [kept]


@pytest.mark.parametrize("line", ["दिनांक 02.12.2026", "दिनांक-02-12-2026 को बैठक होगी", "रिपोर्टर: संजय प्रजापत चूरू"])
def test_labelled_fields_are_paperwork(line):
    assert ss.clean_lines(line) == []


def test_english_filler_the_slug_builder_drops_is_never_picked():
    assert not {"ARE", "AT", "BY", "AN", "ON", "IS"} & set(ss.pick("we are at the court by noon on this issue").words)


# ---------------------------------------------------------------- 7 Dec: cleaning, word links, ranker, reporter habits
@pytest.mark.parametrize("line", [
    "Join the Conversation at First India Rajasthan: http://firstindianews.com/assets/images/facebook.png",
    "ftp2.animedia.in USERNAME = someone PASSWORD = something",
    "Feed in ftp Jaisalmer Folder Path Is As Below",
    "खबर के वीजुअल इसी खबर के नाम से वाट्सएप पर भेजे गए है",
    "चूरू से संजय प्रजापत",
    "जयपुर के चौमूं से खबर",
])
def test_mail_and_feed_paperwork_is_dropped(line):
    assert ss.clean_lines(line + "\nदौसा में मतदान से पहले पुलिस लाइन में तैयारी की गई") == ["दौसा में मतदान से पहले पुलिस लाइन में तैयारी की गई"]


def test_a_news_line_that_starts_with_a_place_and_se_is_kept():
    line = "जयपुर से दिल्ली जाने वाली उड़ान में तकनीकी खराबी आने से यात्री परेशान रहे"
    assert ss.clean_lines(line) == [line]


def _stories(n=7):
    # the reporter writes ACCIDENT for हादसा, and the word list has to learn that link (7 stories: not yet a "never" word)
    return [(f"सड़क पर हादसा हुआ और दो लोग घायल हुए मामला {i}", "ACCIDENT", "RAJ", "") for i in range(n)]


def _temple_stories(n=40):
    return [(f"मंदिर में चोरी की घटना सामने आई थाना{i}", "MANDIR", "RAJ", "") for i in range(n)]


def test_a_word_reporters_slug_instead_is_learned_and_written():
    lex, _ = ss.learn(_stories())
    assert lex.assoc.get("HADS", ("",))[0] == "ACCIDENT"
    assert "ACCIDENT" in ss.pick("सड़क पर हादसा हुआ और दो लोग घायल हुए", words=lex).words


def test_the_word_list_round_trips_with_links_ranker_and_reporters():
    keys = ["a@x.in"] * 8
    lex, _ = ss.learn(_stories(8), None, keys)
    lex = ss.Lexicon(lex.seen, lex.slugged, lex.spelling, lex.assoc, {"bias": 0.5, "rate": 1.0}, lex.reporters)
    back = ss.Lexicon.from_json(json.loads(json.dumps(lex.to_json(8))))
    assert back.assoc == lex.assoc and back.ranker == lex.ranker and set(back.reporters) == {"a@x.in"}


def test_the_ranker_learns_from_stories_and_picks_without_error():
    stories = _temple_stories(240)
    weights = ss.learn_ranker(stories, SKIP)
    assert set(weights) == set(ss.FEATURES) and weights["rate"] > 0  # a word reporters slug more is picked first
    lex = ss.Lexicon.from_json({"words": {}, "ranker": weights})
    assert ss.pick("मंदिर में चोरी की घटना सामने आई", skip=SKIP, words=lex).words


def test_recent_stories_can_count_for_more_than_old_ones():
    old = [("आग लगी और दुकान जल गई सब कुछ राख हुआ", "AAG", "R", "")] * 6
    recent = [("आग लगी और दुकान जल गई सब कुछ राख हुआ", "FIRE", "R", "")] * 6
    lex, _ = ss.learn(old + recent, [1] * 6 + [4] * 6)
    assert lex.assoc["AAG"][0] == "FIRE" if "AAG" in lex.assoc else lex.assoc[next(iter(lex.assoc))][0] == "FIRE"
    assert lex.seen[next(iter(lex.seen))] == 30  # 6 old + 6 recent counted 4 times


def test_reporter_key_is_the_first_known_address_in_any_case():
    lex, _ = ss.learn(_stories(10), None, [ss.habit_key("raj@mail.com")] * 10)
    assert ss.reporter_key(lex, None, "RAJ@mail.com", "other@x.in") == ss.habit_key("raj@mail.com")
    assert "@" not in ss.habit_key("raj@mail.com")
    assert ss.reporter_key(lex, "nobody@x.in") is None


def test_a_reporter_needs_enough_stories_before_their_habits_count():
    lex, _ = ss.learn(_stories(3), None, ["few@x.in"] * 3)
    assert lex.reporters == {}


def test_the_reporters_name_spelled_another_way_is_no_subject_word():
    near = ss.near_names("रोहताश सैनी जल संसाधन विभाग का घेराव", "Rohitash Saini")
    assert "ROHTASH" in near and "JAL" not in near and "GHERAV" not in near
    assert ss.near_names("बारिश से सड़कें भरीं", "Ram") == frozenset()  # a short name is matched exactly, not nearly


def test_the_line_that_says_who_sent_it_is_paperwork():
    assert ss.without_paperwork("रिपोर्टर जयपुर से\nआग लगी") == "आग लगी"


def test_a_learned_swap_to_a_reporters_name_needs_the_name_in_the_story():
    """DCP was slugged RAVIKANT only because that reporter covers the police: it is no translation."""
    from app.services import slug_subject as S
    lex = S.Lexicon(assoc={S.stem("DCP"): ("RAVIKANT", 9)}, slugged={S.stem("DCP"): 1}, seen={S.stem("DCP"): 9})
    people = S.name_words("Ravikant Sharma")
    story = "साइबर ठगी गैंग का भंडाफोड़, DCP ने जानकारी दी"
    assert "RAVIKANT" in [c.word for c in S.pick(story, words=lex).candidates]
    assert "RAVIKANT" not in [c.word for c in S.pick(story, words=lex, people=people).candidates]
    assert "RAVIKANT" in [c.word for c in S.pick(story + " रविकांत", words=lex, people=people).candidates]
