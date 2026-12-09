"""The trained slug model's wiring (app/services/slug_model.py): same prompt as training, the mix, safe failure."""
import importlib.util
from pathlib import Path

import httpx
import pytest

from app.services import slug_model as M
from app.services import slug_subject as S

TRAINING_PROMPT = Path(__file__).resolve().parents[2] / "samvadia-model" / "training" / "prompt.py"


def _training_prompt():
    spec = importlib.util.spec_from_file_location("training_prompt", TRAINING_PROMPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(not TRAINING_PROMPT.exists(), reason="training folder not present")
def test_prompt_is_identical_to_the_one_trained_on():
    T = _training_prompt()
    assert T.PROMPT_VERSION == M.PROMPT_VERSION and T.SYSTEM == M.SYSTEM
    kw = dict(reporter="ARIF", city="jhalawar", opening=["क" * 500, "ख" * 500, "ग"], candidates=[("YUVAK", True), ("HAIVE", False)],
              rule_pick=["HAIVE", "YUVAK"], usual=["A_B", "C"], similar=["X_Y"])
    assert T.user_text(**kw) == M.user_text(**kw)
    assert T.subject_text(["pradhan", "x", "x", "y", "z"]) == M.subject_text(["pradhan", "x", "x", "y", "z"])
    for raw in ("GAS_TRASDI", "<think>\n\n</think>\nSubject: gas trasdi\nmore", '"abc_def"', ""):
        assert "_".join(M.clean_answer(raw)) == T.clean_answer(raw)


def test_mix_is_top_candidate_then_model_words():
    assert M.mix(["YUVAK", "HAIVE"], ["JAN", "BACHAI", "X"]) == ["YUVAK", "JAN", "BACHAI"]
    assert M.mix(["BETHAK"], ["BAITHAK", "SABHA"]) == ["BETHAK", "SABHA"]          # same word, another spelling, once
    assert M.mix(["JAIPUR", "GAS"], ["JAIPUR", "TRASDI"], skip=frozenset({"JAIPUR"})) == ["TRASDI"]   # a district is never used
    assert M.mix([], ["A", "B", "C", "D"]) == ["A", "B", "C"]
    assert len("_".join(M.mix(["A" * 20], ["B" * 20]))) <= 30


def _rules(sentences=("पहला वाक्य यहां है",), cands=("GAS", "TRASDI")):
    cs = [S.Candidate(w, w, 1.0, 0, True) for w in cands]
    return S.SubjectPick(list(cands), cs, list(sentences))


def test_pick_sends_the_trained_prompt_and_mixes():
    seen = {}

    def call(messages):
        seen["m"] = messages
        return "JAN_BACHAI"
    words = M.pick(_rules(), reporter="Arif", city="jhl", reporter_key=None, db_usual=["OLD_ONE"], call=call)
    assert words == ["GAS", "JAN", "BACHAI"]
    user = seen["m"][1]["content"]
    assert seen["m"][0]["content"] == M.SYSTEM
    assert "REPORTER: ARIF" in user and "CANDIDATES: GAS*, TRASDI*" in user and "REPORTER_USUAL: OLD_ONE" in user


def test_pick_never_raises_and_returns_nothing_on_failure():
    def down(_):
        raise httpx.ConnectError("ollama is down")

    def slow(_):
        raise httpx.ReadTimeout("slow")

    def junk(_):
        return "  \n"
    for call in (down, slow, junk):
        assert M.pick(_rules(), reporter="A", city="x", reporter_key=None, call=call) == []
    assert M.pick(S.SubjectPick([], [], []), reporter="A", city="x", reporter_key=None, call=lambda _: "GAS") == []


def test_context_similar_and_usual_use_only_what_was_built():
    stories = [(["सोदाला गुर्जर थड़ी अतिक्रमण मामला कार्रवाई"], ["ATIKRAMAN", "THADI"], "k1")] * 3 + \
              [(["बजरी अवैध खनन डंपर जब्त कार्रवाई"], ["KHANAN"], "k2")] * 3
    stories += [([f"फ़ालतू{n}एक फ़ालतू{n}दो फ़ालतू{n}तीन फ़ालतू{n}चार"], [f"F{n}"], "k3") for n in range(300)]  # so idf is realistic
    ctx, lists = M.build_context(stories)
    ctx2 = M.Context.from_json(ctx.to_json(lists))                      # survives the file round trip
    assert ctx2.usual_for("k1") == ["ATIKRAMAN_THADI"] and ctx2.usual_for("nobody") == []
    st = M.stems_of(["सोदाला गुर्जर थड़ी अतिक्रमण मामला कार्रवाई"])
    assert ctx2.similar(st)[:1] == ["ATIKRAMAN_THADI"]
    assert ctx2.similar(M.stems_of(["बिल्कुल अलग विषय पर कुछ शब्द"])) == []


def test_a_corrupt_context_file_does_not_stop_the_model_and_is_read_once(tmp_path, monkeypatch, caplog):
    from app.config import get_settings

    bad = tmp_path / "context.json"
    bad.write_text('{"version": 1, "usual": {}, "subjects": ["A"], "vocab": ["x"], "stems": [[5]]', encoding="utf-8")  # truncated
    monkeypatch.setattr(get_settings(), "slug_model_context_file", str(bad))
    monkeypatch.setattr(M, "_context", None)
    seen = []
    words = M.model_words(_rules(), reporter="A", city="x", reporter_key="k", call=lambda m: seen.append(m) or "JAN_BACHAI")
    assert words == ["JAN", "BACHAI"] and seen                               # the model was still asked, without the context
    assert "REPORTER_USUAL: -" in seen[0][1]["content"] and "SIMILAR_PAST: -" in seen[0][1]["content"]
    caplog.clear()
    M.model_words(_rules(), reporter="A", city="x", reporter_key="k", call=lambda m: "JAN")
    assert not [r for r in caplog.records if "cannot be read" in r.getMessage()]  # not read (or logged) again until it changes


def test_a_context_with_a_bad_index_does_not_raise(tmp_path, monkeypatch):
    import json

    from app.config import get_settings

    f = tmp_path / "context.json"
    f.write_text(json.dumps({"version": 1, "usual": {}, "subjects": ["A"], "vocab": ["x"], "stems": [[5]]}), encoding="utf-8")
    monkeypatch.setattr(get_settings(), "slug_model_context_file", str(f))
    monkeypatch.setattr(M, "_context", None)
    assert M.model_words(_rules(), reporter="A", city="x", reporter_key="k", call=lambda m: "JAN") in (["JAN"], [])
