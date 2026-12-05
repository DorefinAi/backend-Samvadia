"""Brain training leg against made-up decisions and a mock llama-server: dataset rules (complete labels only, no blind
stories, current prompt only, time split, exit codes), evaluation (the event-scoring fix, slug / headline in the report
only, the tag test set), the gate, and the weekly script with stub commands."""
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.brain import config
from app.brain.prompt import PROMPT_VERSION, STORY_END, STORY_START
from app.brain.training import build_dataset as bd
from app.brain.training import evaluate_adapter as ev
from tests.brain_mock_llama import MockLlama

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
STORY = "जयपुर में नगर निगम ने अतिक्रमण हटाया। महापौर सौम्या गुर्जर मौके पर रहीं।"
REJECTS = {"duplicate", "not_newsworthy", "other"}


def row(i, days_ago, **over):
    r = {"decision_id": f"d{i}", "decided_at": (NOW - timedelta(days=days_ago)).isoformat(), "action": "approve",
         "reject_reason": None, "tags_shown": True, "tags_complete": True, "prompt_version": PROMPT_VERSION,
         "prompt_messages": [{"role": "system", "content": "s"},
                             {"role": "user", "content": f"x\n{STORY_START}\nSUBJECT: s\n{STORY}\n{STORY_END}"}],
         "final_tags": {"beat": "Civic", "event": {"id": None, "name": "Encroachment drive", "is_new": True},
                        "entities": ["सौम्या गुर्जर"], "urgency": "TODAY", "sensitivity": "NORMAL"},
         "slug_final": "031226_JPR_ATIKRAMAN_AV_RAMESH", "headline_final": "जयपुर में अतिक्रमण हटाया",
         "parsed_output": None}
    r.update(over)
    return r


def build(rows, tmp_path, **kw):
    return bd.build(rows, out=tmp_path / "data", beats=config.load().beats, reject_codes=REJECTS,
                    **{"min_train": 3, **kw})


def test_only_complete_shown_current_labels_with_a_time_split(tmp_path):
    rows = [row(i, 20 - i) for i in range(10)]  # 20..11 days ago: train
    rows += [row(100 + i, i) for i in range(3)]  # last week: validation
    rows += [row(200, 15, tags_shown=False),  # blind story: AI tags were not on screen
             row(201, 15, tags_complete=False),
             row(202, 15, prompt_version="desk-p0-old"),
             row(203, 15, action="reopen"),
             row(204, 15, final_tags={**row(0, 0)["final_tags"], "entities": ["मुख्यमंत्री"]})]  # not in the story
    code, stats = build(rows, tmp_path)
    assert code == bd.EXIT_BUILT
    assert stats["usable"] == 13 and stats["train_unique"] == 10 and stats["val"] == 3
    train = [json.loads(l) for l in (tmp_path / "data" / "train.jsonl").read_text(encoding="utf-8").splitlines()]
    assert json.loads(train[0]["messages"][-1]["content"])["event"] == {"id": None, "new_name": "Encroachment drive"}
    assert all(json.loads(l)["meta"]["decided_at"] >= stats["val_from"]
               for l in (tmp_path / "data" / "val.jsonl").read_text(encoding="utf-8").splitlines())


def test_overrides_count_twice(tmp_path):
    rows = [row(i, 20 - i, parsed_output={"beat": "Crime"}) for i in range(3)] + [row(9, 0)]
    code, stats = build(rows, tmp_path)
    assert code == 0 and stats["train_weighted"] == 6 and stats["overrides_in_train"] == 3


def test_exit_codes(tmp_path):
    assert build([row(1, 20)], tmp_path)[0] == bd.EXIT_NOT_ENOUGH
    assert build([], tmp_path)[0] == bd.EXIT_NOT_ENOUGH
    assert bd.main(["--jsonl", str(tmp_path / "missing.jsonl"), "--out", str(tmp_path / "o")]) == bd.EXIT_ERROR
    path = tmp_path / "d.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [row(1, 20)]), encoding="utf-8")
    assert bd.main(["--jsonl", str(path), "--out", str(tmp_path / "o"), "--reject-codes", "other"]) == bd.EXIT_NOT_ENOUGH


def test_the_database_url_never_goes_on_the_command_line(tmp_path, monkeypatch):
    """Review 19: --db reads DATABASE_URL from the environment (the process list shows command lines)."""
    with pytest.raises(SystemExit):
        bd.main(["--database-url", "postgresql://u:secret@h/db", "--out", str(tmp_path / "o")])
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert bd.main(["--db", "--out", str(tmp_path / "o")]) == bd.EXIT_ERROR


def test_an_entity_from_the_reporter_line_is_not_story_text(tmp_path):
    """Review R7: the reporter's name and typed slug sit inside the fence (prompt v2) but are not the story."""
    msgs = [{"role": "system", "content": "s"},
            {"role": "user", "content": f"x\n{STORY_START}\nREPORTER: रमेश शर्मा\nSLUG_TYPED_BY_REPORTER: JPR_FIRE\n"
                                        f"SUBJECT: s\n{STORY}\n{STORY_END}"}]
    text = bd.story_text_of(msgs)
    assert "रमेश" not in text and "JPR_FIRE" not in text and STORY in text
    rows = [row(i, 20 - i, prompt_messages=msgs) for i in range(3)]
    rows.append(row(9, 20, prompt_messages=msgs,
                    final_tags={**row(0, 0)["final_tags"], "entities": ["रमेश शर्मा"]}))
    assert build(rows, tmp_path)[1]["skipped"] == 1


def test_examples_sort_by_time_not_text(tmp_path):
    """Review 19: the same moment written with different offsets sorts by time."""
    early = row(1, 0, decided_at="2026-12-20T10:00:00+05:30")  # 04:30 UTC
    late = row(2, 0, decided_at="2026-12-20T05:00:00+00:00")
    _, stats = build([row(i, 20 - i) for i in range(3, 6)] + [late, early], tmp_path, val_days=0)
    assert stats["val"] == 1  # only the latest (05:00 UTC) is in the last 0 days


@pytest.mark.parametrize("pred, gold, right", [
    ({"id": "e1", "new_name": None}, {"id": "e1", "is_new": False}, True),
    ({"id": "e2", "new_name": None}, {"id": "e1", "is_new": False}, False),
    ({"id": None, "new_name": "Anything"}, {"id": "e9", "is_new": True}, True),  # the desk also made a new event
    ({"id": None, "new_name": "Anything"}, {"id": "e1", "is_new": False}, False),  # the old scorer called this right
    ({"id": "e9", "new_name": None}, {"id": "e9", "is_new": True}, False),
])
def test_event_scoring(pred, gold, right):
    assert ev.event_right(pred, gold) is right


def _val_rows():
    rows = []
    for i, (gold_new, gold_id) in enumerate([(True, "eN"), (False, "e1")]):
        ans = {"action": "APPROVE", "reject_reason": None, "beat": "Civic",
               "event": {"id": None, "new_name": "X"} if gold_new else {"id": gold_id, "new_name": None},
               "entities": ["A"], "urgency": "TODAY", "sensitivity": "NORMAL", "slug": "S", "headline": "जयपुर में बैठक"}
        rows.append({"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": f"story {i}"},
                                  {"role": "assistant", "content": json.dumps(ans, ensure_ascii=False)}],
                     "meta": {"gold_event": {"id": gold_id, "is_new": gold_new}}})
    return rows


def test_run_against_the_mock_server_and_gate(tmp_path):
    def answer(messages):  # always proposes a new event; right headline words, wrong slug
        return {"action": "APPROVE", "reject_reason": None, "beat": "Civic", "event": {"id": None, "new_name": "Y"},
                "entities": ["A"], "urgency": "TODAY", "sensitivity": "NORMAL", "slug": "OTHER",
                "headline": "जयपुर में बैठक हुई"}
    val = tmp_path / "val.jsonl"
    val.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in _val_rows()), encoding="utf-8")
    with MockLlama(answer) as server:
        assert ev.main(["run", "--server", server.url, "--val", str(val), "--lora-id", "1", "--label", "cand",
                        "--out", str(tmp_path / "cand.json"), "--workers", "1"]) == 0
        assert server.lora_posts == [[{"id": 0, "scale": 0.0}, {"id": 1, "scale": 1.0}]]
        assert server.requests[0]["chat_template_kwargs"] == {"enable_thinking": False}
    m = json.loads((tmp_path / "cand.json").read_text())
    assert m["json_valid"] == 1.0 and m["event_acc"] == 0.5 and m["event_new_vs_existing_acc"] == 0.5
    assert m["slug_exact"] == 0.0 and 0.5 < m["headline_overlap"] < 1.0  # report only
    champ = {**m, "label": "base", "macro_acc": m["macro_acc"] - 0.05}
    assert ev.gate(m, champ)["promote"] is True
    assert ev.gate({**m, "json_valid": 0.9}, champ)["promote"] is False
    assert ev.gate(m, {**champ, "beat_acc": m["beat_acc"] + 0.1})["promote"] is False  # one field dropped too far


def test_tag_test_set_is_scored_on_its_own(tmp_path):
    tagset = tmp_path / "tags.jsonl"
    rows = [{"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
             "gold": {"beat": "Civic", "event": {"id": "e1", "is_new": False}, "sensitivity": "VERIFY",
                      "urgency": "TODAY", "entities": ["A", "B"]}}]
    tagset.write_text(json.dumps(rows[0]), encoding="utf-8")
    with MockLlama(lambda m: {"beat": "Civic", "event": {"id": "e1", "new_name": None}, "sensitivity": "NORMAL",
                              "urgency": "TODAY", "entities": ["A"]}) as server:
        assert ev.main(["tags", "--server", server.url, "--tagset", str(tagset), "--lora-id", "-1", "--label", "base",
                        "--out", str(tmp_path / "t.json"), "--workers", "1"]) == 0
    t = json.loads((tmp_path / "t.json").read_text())
    assert (t["beat_acc"], t["sensitivity_acc"], t["event_acc"]) == (1.0, 0.0, 1.0) and 0 < t["entities_f1"] < 1


# --- the weekly script, with stub commands (bash from Git for Windows here; WSL bash on the GPU machine) -----------

GIT_BASH = shutil.which("bash.exe", path=r"C:\Program Files\Git\bin") or shutil.which("bash")
SCRIPT = Path(__file__).resolve().parents[1] / "brain_ops" / "weekly_retrain.sh"


def _stub(path: Path, body: str):
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)


@pytest.fixture
def weekly(tmp_path):
    if not GIT_BASH or "System32" in GIT_BASH:
        pytest.skip("no Git Bash to run the script")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "calls.log"
    _stub(bin_ / "flock", f'[ -f "{tmp_path.as_posix()}/locked" ] && exit 1; exit 0')
    _stub(bin_ / "py", f'''echo "py $*" >> "{log.as_posix()}"
case "$*" in
  *build_dataset*) exit "${{BUILD_EXIT:-0}}" ;;
  *"evaluate_adapter run"*) out="${{@: -1}}"; echo '{{}}' > "$out"; exit 0 ;;
  *"evaluate_adapter gate"*) exit "${{GATE_EXIT:-0}}" ;;
esac''')
    _stub(bin_ / "start", f'echo "start $*" >> "{log.as_posix()}"')
    _stub(bin_ / "train", f'echo "train $*" >> "{log.as_posix()}"; exit "${{TRAIN_EXIT:-0}}"')
    _stub(bin_ / "convert", f'echo "convert" >> "{log.as_posix()}"')
    _stub(bin_ / "alert", f'echo "alert $1" >> "{log.as_posix()}"')
    serving = tmp_path / "serving"
    serving.mkdir()
    (serving / "champion.txt").write_text("base\n")

    def run(**env):
        e = {**os.environ, "PATH": f"{bin_.as_posix()}:/usr/bin:/bin", "HOME": tmp_path.as_posix(),
             "DATABASE_URL": "postgresql://stub", "PY": f"{bin_.as_posix()}/py", "SERVING": serving.as_posix(),
             "START_SERVER": f"{bin_.as_posix()}/start", "TRAIN_CMD": f"{bin_.as_posix()}/train",
             "CONVERT_CMD": f"{bin_.as_posix()}/convert", "ALERT_CMD": f"{bin_.as_posix()}/alert",
             "BRAIN_LOCK": f"{tmp_path.as_posix()}/brain.lock", "WORK": f"{tmp_path.as_posix()}/work", **env}
        r = subprocess.run([GIT_BASH, SCRIPT.as_posix()], env=e, capture_output=True, text=True, timeout=120)
        calls = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return r.returncode, calls, (serving / "champion.txt").read_text().strip()
    run.tmp = tmp_path
    return run


def test_not_enough_data_exits_cleanly_and_restarts_the_server(weekly):
    code, calls, champ = weekly(BUILD_EXIT="3")
    assert code == 0 and champ == "base" and calls[-1] == "start " and not any(c.startswith("alert") for c in calls)


def test_a_dataset_error_alerts_and_still_restarts(weekly):
    code, calls, _ = weekly(BUILD_EXIT="1")
    assert code == 1 and any(c.startswith("alert build_dataset failed") for c in calls) and calls[-1] == "start "


def test_a_training_failure_alerts_and_restarts(weekly):
    code, calls, champ = weekly(TRAIN_EXIT="2")
    assert code == 1 and champ == "base" and any("alert training failed" in c for c in calls) and calls[-1] == "start "


def test_a_better_candidate_is_promoted(weekly):
    code, calls, champ = weekly(GATE_EXIT="0")
    assert code == 0 and champ.startswith("desk-v") and calls[-1] == "start "
    assert any(c.startswith("convert") for c in calls) and sum(c.startswith("start") for c in calls) == 2


def test_a_worse_candidate_keeps_the_champion(weekly):
    code, _, champ = weekly(GATE_EXIT="1")
    assert code == 0 and champ == "base"


def test_the_lock_stops_a_second_run(weekly):
    (weekly.tmp / "locked").write_text("")
    code, calls, _ = weekly()
    assert code == 0 and calls == []  # nothing ran, not even a server restart
