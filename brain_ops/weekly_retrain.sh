#!/usr/bin/env bash
# Weekly training leg (brain phase 1). Runs in WSL on the GPU machine, started by Windows Task Scheduler
# (register_weekly_task.ps1 -> wsl.exe -d <distro> -- bash -lc "<this script>"), never by WSL cron.
#
#   dataset -> (free the GPU) train -> convert to GGUF -> serve champion + candidate -> evaluate both -> promote or keep
#
# Safety: one lock (BRAIN_LOCK) shared with the nightly job, so the two never run at once; a trap restarts llama-server
# with the champion on ANY exit (success, failure, not-enough-data, Ctrl-C), so the desk never stays without a model.
# build_dataset exit codes: 0 built, 3 not enough data (logged, clean exit 0), anything else = error -> ALERT_CMD.
#
# Every external command can be overridden (tests run this against a mock llama-server with stub commands):
#   PY, BACKEND (repo folder, on PYTHONPATH), SERVING (champion.txt, adapters/), START_SERVER, TRAIN_CMD, CONVERT_CMD,
#   DATABASE_URL (required), ALERT_CMD (gets the message as $1), LLAMA_URL
set -uo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
BACKEND="${BACKEND:-$(cd "$ROOT/.." && pwd)}"
SERVING="${SERVING:-$HOME/vartmaan_brain/serving}"
PY="${PY:-$HOME/vartmaan_brain/.venv-train/bin/python}"
START_SERVER="${START_SERVER:-$ROOT/start_llama_server.sh}"
TRAIN_CMD="${TRAIN_CMD:-$PY -m app.brain.training.train_qwen_lora}"
CONVERT_CMD="${CONVERT_CMD:-$PY $HOME/llama.cpp/convert_lora_to_gguf.py --base $HOME/vartmaan_brain/models/Qwen3-14B-config --outtype f16}"
ALERT_CMD="${ALERT_CMD:-}"
LLAMA_URL="${LLAMA_URL:-http://127.0.0.1:8081}"
BRAIN_LOCK="${BRAIN_LOCK:-/tmp/vartmaan-brain.lock}"
export PYTHONPATH="$BACKEND${PYTHONPATH:+:$PYTHONPATH}"
: "${DATABASE_URL:?set DATABASE_URL (e.g. in ~/.vartmaan_env)}"
export DATABASE_URL  # build_dataset --db reads it from the environment, never the command line

VER="desk-v$(date +%Y%m%d-%H%M)"  # with the time: a second run the same day gets its own folder
WORK="${WORK:-$HOME/vartmaan_brain}"
LOG="$WORK/logs/$VER.log"
mkdir -p "$WORK/logs" "$WORK/data" "$WORK/metrics" "$SERVING/adapters"
exec > >(tee -a "$LOG") 2>&1

alert() {
  echo "ALERT: $1"
  if [[ -n "$ALERT_CMD" ]]; then $ALERT_CMD "$1" || true; fi
}

# One run at a time, weekly or nightly
exec 9>"$BRAIN_LOCK"
if ! flock -n 9; then
  echo "another brain job holds $BRAIN_LOCK; not starting"
  exit 0
fi

restart_server() {
  local code=$?
  echo "== restarting llama-server with the champion ($(cat "$SERVING/champion.txt" 2>/dev/null || echo base)), exit $code"
  "$START_SERVER" || alert "llama-server did not come back after $VER (exit $code)"
  exit $code
}
trap restart_server EXIT

CHAMP="$(cat "$SERVING/champion.txt" 2>/dev/null || echo base)"
echo "== $VER | champion: $CHAMP | $(date)"

# 1. dataset
$PY -m app.brain.training.build_dataset --db --out "$WORK/data/$VER"
code=$?
if [[ $code -eq 3 ]]; then
  echo "not enough data this week; champion unchanged"
  exit 0
elif [[ $code -ne 0 ]]; then
  alert "build_dataset failed with exit $code ($VER)"
  exit 1
fi

# 2. free the GPU (the trap brings the server back whatever happens next)
pkill -f "llama-server.*--port 8081" || true
sleep 5

# 3. train, 4. convert to GGUF
if ! $TRAIN_CMD --train "$WORK/data/$VER/train.jsonl" --val "$WORK/data/$VER/val.jsonl" --out "$SERVING/adapters/$VER"; then
  alert "training failed ($VER)"; exit 1
fi
if ! $CONVERT_CMD --outfile "$SERVING/adapters/$VER.gguf" "$SERVING/adapters/$VER"; then
  alert "adapter conversion failed ($VER)"; exit 1
fi

# 5. serve champion (id 0, or base) + candidate (id 1 if there is a champion, else 0)
if ! "$START_SERVER" "$SERVING/adapters/$VER.gguf"; then alert "llama-server did not start for evaluation"; exit 1; fi
if [[ "$CHAMP" == "base" ]]; then CHAMP_ID=-1; CAND_ID=0; else CHAMP_ID=0; CAND_ID=1; fi

# 6. score both on the same held-out week
EV="$PY -m app.brain.training.evaluate_adapter"
$EV run --server "$LLAMA_URL" --val "$WORK/data/$VER/val.jsonl" --lora-id $CHAMP_ID --label "$CHAMP" --out "$WORK/metrics/$VER.champion.json" \
  && $EV run --server "$LLAMA_URL" --val "$WORK/data/$VER/val.jsonl" --lora-id $CAND_ID --label "$VER" --out "$WORK/metrics/$VER.candidate.json" \
  || { alert "evaluation failed ($VER)"; exit 1; }

# 7. promote or keep
if $EV gate --candidate "$WORK/metrics/$VER.candidate.json" --champion "$WORK/metrics/$VER.champion.json"; then
  echo "$CHAMP" > "$SERVING/previous_champion.txt"
  echo "$VER" > "$SERVING/champion.txt"
  echo "PROMOTED $VER"
else
  echo "KEPT $CHAMP"
fi
echo "== done $(date)"
exit 0
