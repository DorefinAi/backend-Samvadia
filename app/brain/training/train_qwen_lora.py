"""Training leg, step 2: QLoRA fine-tune of Qwen3-14B on desk decisions (Unsloth), in WSL on the GPU machine.

Ported from vartmaan_brain_v2/training/train_qwen_lora.py: unchanged method, but the GPU libraries are imported inside
main() so the backend can import and check this file without them, PROMPT_VERSION comes from app.brain.prompt, and
train_meta.json records it (app/brain/serving.py uses an adapter only for the prompt version it was trained on).
Never run in tests or on the desk machine.

One desk-level LoRA adapter ("house brain"): the channel's triage, tagging, slug and headline habits. QLoRA = the base
model loaded in 4-bit and frozen, only small adapter matrices trained (~130 MB). Loss on the JSON answer only.

  python -m app.brain.training.train_qwen_lora --train data/V/train.jsonl --val data/V/val.jsonl --out adapters/V
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import time
from pathlib import Path

from app.brain.prompt import PROMPT_VERSION

INSTRUCTION_PART = "<|im_start|>user\n"
# Qwen3 non-thinking turns render an empty think block before the answer.
# Grading starts after it, so the model is trained on the JSON only.
RESPONSE_PART = "<|im_start|>assistant\n<think>\n\n</think>\n\n"


def check_template(tokenizer, sample_messages: list[dict]) -> str:
    """Training text and live inference prompt must line up exactly."""
    train_text = tokenizer.apply_chat_template(sample_messages, tokenize=False)
    infer_text = tokenizer.apply_chat_template(sample_messages[:-1], tokenize=False,
                                               add_generation_prompt=True, enable_thinking=False)
    if RESPONSE_PART in train_text and infer_text.endswith(RESPONSE_PART):
        return RESPONSE_PART
    # Fallback for template versions that render the think block differently.
    fallback = "<|im_start|>assistant\n"
    print("WARNING: empty-think marker not found; grading from the assistant tag instead.\n"
          f"--- inference prompt tail ---\n{infer_text[-200:]!r}\n"
          f"--- training text tail ---\n{train_text[-300:]!r}")
    if fallback not in train_text:
        sys.exit("chat template produced no assistant marker - stop and inspect the tokenizer")
    return fallback


def main() -> None:
    # Unsloth must be imported before transformers / trl so its patches apply
    from unsloth import FastLanguageModel
    from unsloth.chat_templates import train_on_responses_only
    from datasets import load_dataset
    from trl import SFTConfig, SFTTrainer

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--train", required=True)
    ap.add_argument("--val", required=True)
    ap.add_argument("--out", required=True, help="adapter output folder, e.g. adapters/desk-v001")
    ap.add_argument("--base", default="unsloth/Qwen3-14B-unsloth-bnb-4bit")
    ap.add_argument("--max-seq", type=int, default=3072)
    ap.add_argument("--epochs", type=float, default=1.0)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--alpha", type=int, default=16)
    ap.add_argument("--batch", type=int, default=1)
    ap.add_argument("--grad-accum", type=int, default=16)
    ap.add_argument("--max-val", type=int, default=300, help="val rows used for eval loss during training")
    ap.add_argument("--seed", type=int, default=3407)
    a = ap.parse_args()
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        # never train into a folder that holds an adapter already: it may be the champion the desk is served from
        sys.exit(f"{out} exists and is not empty; pick a new version folder (review 20)")

    t0 = time.time()
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=a.base, max_seq_length=a.max_seq, load_in_4bit=True, dtype=None)
    model = FastLanguageModel.get_peft_model(
        model, r=a.rank, lora_alpha=a.alpha, lora_dropout=0, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        use_gradient_checkpointing="unsloth", random_state=a.seed)

    ds = load_dataset("json", data_files={"train": a.train, "val": a.val})
    response_part = check_template(tokenizer, ds["train"][0]["messages"])

    def render(batch):
        return {"text": [tokenizer.apply_chat_template(m, tokenize=False) for m in batch["messages"]]}

    ds = ds.map(render, batched=True, remove_columns=[c for c in ds["train"].column_names if c != "messages"])

    def fits(ex):
        return len(tokenizer(ex["text"], add_special_tokens=False)["input_ids"]) <= a.max_seq

    before = {k: len(v) for k, v in ds.items()}
    ds = ds.filter(fits)
    dropped = {k: before[k] - len(ds[k]) for k in ds}
    print(f"dropped as too long: {dropped}")
    val = ds["val"].select(range(min(a.max_val, len(ds["val"]))))

    cfg = dict(
        dataset_text_field="text", max_seq_length=a.max_seq,
        per_device_train_batch_size=a.batch, gradient_accumulation_steps=a.grad_accum,
        per_device_eval_batch_size=1, num_train_epochs=a.epochs, learning_rate=a.lr,
        warmup_ratio=0.03, lr_scheduler_type="cosine", optim="adamw_8bit", weight_decay=0.01,
        logging_steps=10, eval_strategy="steps", eval_steps=100, save_strategy="no",
        seed=a.seed, output_dir=str(Path(a.out) / "_trainer"), report_to="none",
    )
    # TRL renamed some arguments across versions; pass only what this version accepts.
    accepted = set(inspect.signature(SFTConfig.__init__).parameters)
    if "eval_strategy" not in accepted and "evaluation_strategy" in accepted:
        cfg["evaluation_strategy"] = cfg.pop("eval_strategy")
    if "max_seq_length" not in accepted and "max_length" in accepted:
        cfg["max_length"] = cfg.pop("max_seq_length")
    args = SFTConfig(**{k: v for k, v in cfg.items() if k in accepted})

    tk = {"processing_class": tokenizer} if "processing_class" in inspect.signature(SFTTrainer.__init__).parameters \
        else {"tokenizer": tokenizer}
    trainer = SFTTrainer(model=model, train_dataset=ds["train"], eval_dataset=val, args=args, **tk)
    trainer = train_on_responses_only(trainer, instruction_part=INSTRUCTION_PART, response_part=response_part)

    result = trainer.train()
    ev = trainer.evaluate()

    out = Path(a.out)
    model.save_pretrained(str(out))      # LoRA adapter only (~100-150 MB), not the full model
    tokenizer.save_pretrained(str(out))
    meta = {
        "adapter": out.name, "base": a.base, "prompt_version": PROMPT_VERSION,
        "train_rows": len(ds["train"]), "val_rows_used": len(val), "dropped_too_long": dropped,
        "hyperparams": {k: getattr(a, k) for k in ("max_seq", "epochs", "lr", "rank", "alpha", "batch", "grad_accum")},
        "train_loss": result.training_loss, "eval_loss": ev.get("eval_loss"),
        "minutes": round((time.time() - t0) / 60, 1), "response_marker": response_part,
    }
    (out / "train_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta, indent=2))


if __name__ == "__main__":
    main()
