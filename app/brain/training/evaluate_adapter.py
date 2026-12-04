"""Training leg, step 3: score a model on the held-out week, and decide promotion.

It talks to the llama-server the desk uses (base GGUF + adapter), so the score is the serving setup's.

  python -m app.brain.training.evaluate_adapter run  --val data/V/val.jsonl --lora-id -1 --label base --out m/base.json
  python -m app.brain.training.evaluate_adapter run  --val data/V/val.jsonl --lora-id 1 --label desk-vX --out m/X.json
  python -m app.brain.training.evaluate_adapter gate --candidate m/X.json --champion m/base.json   (0 promote, 1 keep)
  python -m app.brain.training.evaluate_adapter tags --tagset tagset.jsonl --lora-id -1 --label base --out m/tags.json

Ported from vartmaan_brain_v2/training/evaluate_adapter.py, with these fixes:
- Events: a candidate id is right only when it is the desk's id; a new name is right only when the desk also made a
  new event for this story and grouped it there (meta.gold_event.is_new). "new vs existing" is reported on its own.
- Slug (exact) and headline (character overlap) are in the report, not in the gate yet.
- Tags (beat, event, sensitivity, urgency, entities) are scored on the separate tag test set (`tags`), never on the
  approve / reject data, and the tag test set is never trained on.

Metric glossary: accuracy = share of stories where the field equals the desk's value (beat_acc 0.91 = right beat on 91
of 100); entities F1 = balance of naming the right people and not adding wrong ones; json_valid = share of answers that
parsed and passed every check.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path

import httpx

from app.brain.prompt import parse_output

GATE_FIELDS = ("action", "beat", "urgency", "sensitivity", "event")
GATE_MIN_JSON_VALID = 0.99
GATE_MIN_GAIN = 0.01  # the candidate's macro accuracy must beat the champion's by at least 1 point
GATE_MAX_DROP = 0.02  # and no single field may drop by more than 2 points


def select_adapter(server: str, lora_id: int) -> None:
    """Every loaded adapter at scale 0 except the one under test (-1 = base model)."""
    adapters = httpx.get(f"{server}/lora-adapters", timeout=30).json()
    httpx.post(f"{server}/lora-adapters", json=[{"id": a["id"], "scale": 1.0 if a["id"] == lora_id else 0.0}
                                                for a in adapters], timeout=30).raise_for_status()


def ask(server: str, messages: list[dict]) -> str:
    r = httpx.post(f"{server}/v1/chat/completions", timeout=180, json={
        "messages": messages, "temperature": 0.0, "max_tokens": 500,
        "chat_template_kwargs": {"enable_thinking": False}, "response_format": {"type": "json_object"}})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def event_right(pred_ev: dict | None, gold: dict) -> bool:
    """gold: {"id": the desk's event id, "is_new": the desk made a new event for this story}."""
    pred_ev = pred_ev or {}
    if pred_ev.get("id"):
        return not gold.get("is_new") and pred_ev["id"] == gold.get("id")
    if (pred_ev.get("new_name") or "").strip():
        return bool(gold.get("is_new"))
    return False


def _gold_event(row: dict, gold: dict) -> dict:
    meta = (row.get("meta") or {}).get("gold_event")
    if meta is not None:
        return meta
    ev = gold.get("event") or {}
    return {"id": ev.get("id"), "is_new": not ev.get("id") and bool(ev.get("new_name"))}


def score(rows: list[dict], preds: list[dict | None]) -> dict:
    n = len(rows)
    hits = dict.fromkeys(GATE_FIELDS, 0)
    valid = slug_exact = new_vs_existing = 0
    headline_overlap = 0.0
    ent_tp = ent_fp = ent_fn = 0
    reject_total = reject_hit = 0
    for row, pred in zip(rows, preds):
        gold = json.loads(row["messages"][-1]["content"])
        gold_ev = _gold_event(row, gold)
        reject_total += gold["action"] == "REJECT"
        if pred is None:
            continue
        valid += 1
        for f in GATE_FIELDS:
            hits[f] += event_right(pred.get("event"), gold_ev) if f == "event" else pred.get(f) == gold.get(f)
        pred_new = not (pred.get("event") or {}).get("id")
        new_vs_existing += pred_new == bool(gold_ev.get("is_new"))
        reject_hit += gold["action"] == "REJECT" and pred.get("action") == "REJECT"
        slug_exact += _norm(pred.get("slug")) == _norm(gold.get("slug"))
        headline_overlap += SequenceMatcher(None, _norm(pred.get("headline")), _norm(gold.get("headline"))).ratio()
        p = {_norm(x) for x in pred.get("entities") or []}
        g = {_norm(x) for x in gold.get("entities") or []}
        ent_tp, ent_fp, ent_fn = ent_tp + len(p & g), ent_fp + len(p - g), ent_fn + len(g - p)
    prec = ent_tp / (ent_tp + ent_fp) if ent_tp + ent_fp else 0.0
    rec = ent_tp / (ent_tp + ent_fn) if ent_tp + ent_fn else 0.0
    m = {f"{f}_acc": round(hits[f] / n, 4) if n else 0.0 for f in GATE_FIELDS}
    m.update({
        "n": n, "json_valid": round(valid / n, 4) if n else 0.0,
        "macro_acc": round(sum(hits.values()) / (n * len(GATE_FIELDS)), 4) if n else 0.0,
        "reject_recall": round(reject_hit / reject_total, 4) if reject_total else None,
        "event_new_vs_existing_acc": round(new_vs_existing / n, 4) if n else 0.0,
        "entities_f1": round(2 * prec * rec / (prec + rec), 4) if prec + rec else 0.0,
        # report only, not in the gate (yet)
        "slug_exact": round(slug_exact / n, 4) if n else 0.0,
        "headline_overlap": round(headline_overlap / n, 4) if n else 0.0,
    })
    return m


def _predict(server: str, rows: list[dict], workers: int) -> list[dict | None]:
    def one(row):
        try:
            return parse_output(ask(server, row["messages"][:-1]))
        except Exception as e:  # any failure counts as invalid
            print("error:", e, file=sys.stderr)
            return None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, rows))


def _read(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def cmd_run(a) -> int:
    rows = _read(a.val)[: a.limit or None]
    select_adapter(a.server, a.lora_id)
    metrics = {"label": a.label, "lora_id": a.lora_id, **score(rows, _predict(a.server, rows, a.workers))}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics, indent=2))
    return 0


def score_tags(rows: list[dict], preds: list[dict | None]) -> dict:
    """The tag test set: each row {"messages": [system, user], "gold": {beat, event, sensitivity, urgency, entities}}."""
    fields = ("beat", "sensitivity", "urgency")
    n = len(rows)
    hits = dict.fromkeys(fields, 0)
    ev_hits = 0
    tp = fp = fn = 0
    for row, pred in zip(rows, preds):
        if pred is None:
            continue
        gold = row["gold"]
        for f in fields:
            hits[f] += pred.get(f) == gold.get(f)
        ev_hits += event_right(pred.get("event"), gold.get("event") or {})
        p = {_norm(x) for x in pred.get("entities") or []}
        g = {_norm(x) for x in gold.get("entities") or []}
        tp, fp, fn = tp + len(p & g), fp + len(p - g), fn + len(g - p)
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    out = {f"{f}_acc": round(hits[f] / n, 4) if n else 0.0 for f in fields}
    out.update(n=n, event_acc=round(ev_hits / n, 4) if n else 0.0,
               entities_f1=round(2 * prec * rec / (prec + rec), 4) if prec + rec else 0.0)
    return out


def cmd_tags(a) -> int:
    rows = _read(a.tagset)
    select_adapter(a.server, a.lora_id)
    preds = _predict(a.server, [{"messages": r["messages"] + [{}]} for r in rows], a.workers)
    metrics = {"label": a.label, "lora_id": a.lora_id, "tagset": a.tagset, **score_tags(rows, preds)}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics, indent=2))
    return 0


def gate(cand: dict, champ: dict) -> dict:
    reasons = []
    if cand["json_valid"] < GATE_MIN_JSON_VALID:
        reasons.append(f"json_valid {cand['json_valid']} < {GATE_MIN_JSON_VALID}")
    gain = cand["macro_acc"] - champ["macro_acc"]
    if gain < GATE_MIN_GAIN:
        reasons.append(f"macro gain {gain:+.3f} < {GATE_MIN_GAIN}")
    for f in GATE_FIELDS:
        drop = champ[f"{f}_acc"] - cand[f"{f}_acc"]
        if drop > GATE_MAX_DROP:
            reasons.append(f"{f}_acc dropped {drop:.3f}")
    if champ.get("reject_recall") is not None and cand.get("reject_recall") is not None \
            and champ["reject_recall"] - cand["reject_recall"] > GATE_MAX_DROP:
        reasons.append("reject_recall dropped")
    return {"promote": not reasons, "candidate": cand["label"], "champion": champ["label"],
            "macro_gain": round(gain, 4), "reasons": reasons}


def cmd_gate(a) -> int:
    decision = gate(json.loads(Path(a.candidate).read_text()), json.loads(Path(a.champion).read_text()))
    print(json.dumps(decision, indent=2))
    return 0 if decision["promote"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "tags"):
        r = sub.add_parser(name)
        r.add_argument("--server", default="http://127.0.0.1:8081")
        r.add_argument("--lora-id", type=int, required=True, help="-1 = base model without adapter")
        r.add_argument("--label", required=True)
        r.add_argument("--out", required=True)
        r.add_argument("--workers", type=int, default=4)
        if name == "run":
            r.add_argument("--val", required=True)
            r.add_argument("--limit", type=int, default=0)
        else:
            r.add_argument("--tagset", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--candidate", required=True)
    g.add_argument("--champion", required=True)
    a = ap.parse_args(argv)
    return {"run": cmd_run, "tags": cmd_tags, "gate": cmd_gate}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
