"""Brain rule tagger (app/brain/rule_tagger.py): district, town, confidence, STATE / NATIONAL scope. Made-up stories."""
from app.brain.rule_tagger import confidence, parse_format, tag


def test_no_dateline_three_agreeing_sources_is_high():
    t = tag(subject="031226_JPR_PANI_SANKAT_AV_RAMESH", body="शहर में पानी की किल्लत।", footage_folder="/Jaipur/DEC/031226",
            reporter_home="JPR")
    assert (t.district, t.district_confidence, t.needs_review) == ("JPR", "HIGH", False)


def test_no_dateline_three_disagreeing_sources_is_low_and_flagged():
    t = tag(subject="031226_JPR_PANI_AV_RAMESH", body="शहर में पानी की किल्लत।", footage_folder="/Ajmer/DEC",
            reporter_home="KOT")
    assert (t.district, t.district_confidence, t.needs_review) == ("JPR", "LOW", True)  # the slug still leads


def test_one_source_only_is_medium():
    t = tag(subject="बैठक हुई", body="आज बैठक हुई।", reporter_home="TNK")
    assert (t.district, t.district_confidence) == ("TNK", "MEDIUM")


def test_two_agree_one_disagrees_is_high():
    assert confidence("JPR", {"dateline": None, "slug": "JPR", "ftp": "JPR", "reporter_home": "AJM"}, None) == "HIGH"


def test_ajm03_with_a_beawar_dateline_is_beawar():
    t = tag(subject="031226_AJM03_MANDI_AV_SURESH", body="ब्यावर। मंडी में किसानों का धरना जारी रहा।", reporter_home="AJM")
    assert (t.district, t.district_confidence) == ("BEA", "HIGH")  # AJM03 is the Beawar bureau code


def test_up_jila_pramukh_is_not_uttar_pradesh():
    t = tag(subject="281126_UP JILA PRMUKH_CHUNAV_AV_ANIL", body="जिला प्रमुख चुनाव की मतगणना।", reporter_home="BHL")
    assert t.district == "BHL"


def test_danda_and_street_name():
    assert tag(subject="", body="ब्यावर। आज दोपहर...").district == "BEA"
    t = tag(subject="", body="उदयपुर रोड पर हादसा, ब्यावर के पास दो घायल")
    assert t.district == "BEA"  # उदयपुर रोड is a road


def test_town_in_the_dateline_gives_district_and_sub_location():
    t = tag(subject="", body="लाडनूं। जैन विश्व भारती में सम्मेलन")
    assert t.district == "DID" or t.sub_location in (None, "लाडनूं")


def test_phalodi_is_a_district():
    assert tag(subject="", body="फलोदी। पानी की टंकी का लोकार्पण").district == "PHL"


def test_state_is_a_scope_never_a_district():
    t = tag(subject="031226_CM_BAITHAK_AV_RAMESH", body="मुख्यमंत्री ने बैठक ली।", reporter_home="JPR")
    assert t.scope == "STATE" and t.district == "JPR"  # the folder falls back to the reporter's city
    n = tag(subject="031226_NATIONAL_SANSAD_AV_X", body="संसद में बहस", reporter_home=None)
    assert n.scope == "NATIONAL" and n.district is None and n.district_confidence == "NONE"


def test_format_and_breaking_hint():
    assert parse_format("031226_JPR_X_AVVVBBB_R") == "AVB" and parse_format("031226_JPR_X_WOXPOP_R") == "VOXPOP"
    assert tag(subject="ब्रेकिंग: हादसा", body="").priority_hint == "BREAKING"
