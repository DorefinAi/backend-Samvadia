"""District suggestion signals a-c (app/services/district_suggest.py): rules only, no database."""
import pytest

from app.services import districts as district_service
from app.services.district_suggest import from_message

ACTIVE = {d.code: d for d in district_service.seed_districts()}


def suggest(body, slug=None, full_text=None):
    return from_message(body, slug, ACTIVE, full_text=full_text)


@pytest.mark.parametrize("body, code, reason", [
    ("टोंक, 7 दिसंबर। जिले में बारिश", "TNK", "dateline टोंक"),
    ("हिंडोली (बूंदी)। कस्बे में बारिश", "BUN", "dateline हिंडोली"),  # a town the gazetteer knows
    ("ब्यावर। शहर में जाम", "BEA", "dateline ब्यावर"),  # the danda is punctuation
    ("टोंक\nजिले में बारिश हुई और सड़कें भरीं", "TNK", "dateline टोंक"),  # a one-word line
])
def test_dateline(body, code, reason):
    assert suggest(body) == (code, "dateline", reason)


def test_an_unknown_town_in_the_dateline_suggests_nothing_from_the_dateline():
    assert suggest("लाखेरी। कस्बे में आज बारिश हुई") is None
    # the text may still name one district: that is the text signal, not the dateline
    assert suggest("लाखेरी। बूंदी जिले के कस्बे में बारिश") == ("BUN", "text", "named in the text: बूंदी")


def test_a_code_at_the_very_start():
    assert suggest("BUN लाखेरी में हादसा") == ("BUN", "start_code", "message starts with BUN")
    assert suggest("AJMER- दरगाह में भीड़")[0:2] == ("AJM", "start_code")
    assert suggest("Pal ji ne kaha ki sab theek hai") is None  # a short word is a code only in capitals


def test_the_slug_code():
    assert suggest("आज कुछ हुआ", "071226_AJM03_X_AV") == ("BEA", "slug", "slug code AJM03")  # bureau code
    assert suggest("आज कुछ हुआ", "071226_RAJ_X_AV")[0:2] == ("RJS", "slug")  # RAJ as the city token
    assert suggest("आज कुछ हुआ", "071226_FOO_RAJ_AV") is None  # RAJ further along is a word


def test_exactly_one_district_named_in_the_text():
    assert suggest("आज बारिश हुई\nटोंक जिले में पानी भरा, टोंक प्रशासन जुटा") == \
        ("TNK", "text", "named in the text: टोंक")
    assert suggest("आज बारिश हुई\nटोंक और बूंदी में पानी भरा") is None  # two districts: nothing
    assert suggest("आज जयपुर ग्रामीण में मेला लगा")[0] == "JRL"  # the longer name, not also Jaipur
    assert suggest("Rain lashed Tonk district today, officials said")[0] == "TNK"  # English name


def test_a_street_name_is_not_the_district():
    assert suggest("आज शाम उदयपुर रोड पर जाम लगा") is None
    assert suggest("आज शाम उदयपुर रोड पर जाम लगा, अजमेर से आए लोग फंसे")[0] == "AJM"


def test_a_scope_is_never_suggested():
    assert suggest("आज राजस्थान सरकार ने नई योजना बताई") is None
    assert suggest("STATE- मुख्यमंत्री ने कहा") is None
    assert suggest("आज कुछ हुआ", "071226_CM_X_AV") is None


def test_only_active_districts():
    active = {k: v for k, v in ACTIVE.items() if k != "TNK"}
    assert from_message("टोंक, 7 दिसंबर। जिले में बारिश", None, active) is None


def test_the_email_subject_counts_for_names_but_not_the_dateline():
    assert suggest("आज बारिश हुई और सड़कें भरीं", full_text="टोंक में बारिश\nआज बारिश हुई और सड़कें भरीं") == \
        ("TNK", "text", "named in the text: टोंक")


# --- review fixes (7 Dec 2026) -------------------------------------------------------------------------------------

@pytest.mark.parametrize("body", ["Dug up the road near the school", "Hun 5 log ghayal", "Tnk aaj barish",
                                  "RAJ kumar ne kaha"])
def test_a_start_code_is_typed_in_capitals(body):
    assert suggest(body) is None


def test_capital_start_codes():
    assert suggest("TNK आज बारिश हुई और सड़कें भरीं") == ("TNK", "start_code", "message starts with TNK")
    assert suggest("DEL संसद में आज बहस")[0] == "DEL"  # a short code that is the location's own code


def test_a_short_slug_code_counts_only_in_capitals():
    assert suggest("आज कुछ हुआ", "071226_raj_X_AV") is None  # "raj": a word
    assert suggest("आज कुछ हुआ", "071226_alw17_X_AV")[0] == "ALW"  # a code that is no word: any case


@pytest.mark.parametrize("body", [
    "आज पंचायत को आरक्षण कोटा नहीं मिला, लोग नाराज",  # कोटा = quota
    "आज दूसरी पाली में काम बंद रहा",  # पाली = shift
    "लाखेरी में हादसा, घायल को जयपुर रेफर किया",  # sent to Jaipur, not the place
    "लाखेरी में हादसा, घायल को जयपुर के अस्पताल ले जाया गया",
])
def test_text_false_positives(body):
    assert suggest(body) is None


def test_a_single_late_mention_does_not_count_but_two_do():
    filler = "आज कस्बे में बहुत कुछ हुआ और लोग इकट्ठा हुए। " * 8  # well past the first two lines
    assert suggest(f"आज सुबह हादसा हुआ\n{filler}टोंक से लोग आए") is None
    assert suggest(f"आज सुबह हादसा हुआ\n{filler}टोंक से लोग आए, टोंक प्रशासन पहुंचा")[0] == "TNK"


@pytest.mark.parametrize("body", ["Heavy rain in JAIPUR today", "heavy rain in jaipur today"])
def test_english_names_any_letter_case(body):
    assert suggest(body)[0:2] == ("JPR", "text")


def test_decomposed_nukta_matches():
    precomposed = "भीलवाड़ा"  # भीलवाड़ा with ड़ as one code point
    decomposed = "भीलवाड़ा"  # ड + nukta
    for name in (precomposed, decomposed):
        assert suggest(f"{name}। शहर में आज बारिश")[0:2] == ("BHL", "dateline")
        assert suggest(f"आज बारिश हुई और {name} जिले में पानी भरा")[0:2] == ("BHL", "text")


def test_a_street_name_in_the_dateline_is_not_the_district():
    assert suggest("उदयपुर रोड, 7 दिसंबर। जाम लगा रहा") is None


# --- second review (8 Dec 2026) ------------------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    "आज जयपुर-अजमेर हाईवे पर हादसा हुआ",  # a road between two districts
    "आज जयपुर से अजमेर तक जाम लगा रहा",  # a route
    "जयपुर-अजमेर हाईवे पर हादसा। दो घायल",  # also not a dateline
])
def test_a_route_between_two_districts_suggests_nothing(body):
    assert suggest(body) is None


@pytest.mark.parametrize("body", ["The panchayat did not get its Kota of seats", "Second PALI workers stopped work",
                                  "night pali ended late"])
def test_english_kota_and_pali_are_not_the_text_signal(body):
    assert suggest(body) is None


def test_a_slug_only_first_line_is_skipped_for_the_dateline():
    slug = "071226_XYZ_BARISH_AV_RAM"
    assert suggest(f"{slug}\nटोंक। जिले में बारिश हुई", slug) == ("TNK", "dateline", "dateline टोंक")
    assert suggest("071226_XYZ_BARISH_AV_RAM\nटोंक। जिले में बारिश हुई") == ("TNK", "dateline", "dateline टोंक")


def test_a_stringer_code_alone_on_the_first_line_in_any_letter_case():
    assert suggest("Hun5\nनहर टूटी और खेतों में पानी भरा")[0:2] == ("HMH", "start_code")
    assert (suggest("Hun 5 people came") or ("", ""))[1] != "start_code"
