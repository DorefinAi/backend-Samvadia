#!/usr/bin/env bash
# Starts llama-server with Qwen3-14B and the current champion adapter (WSL, GPU machine).
#   ./start_llama_server.sh                       production: the champion only (adapter id 0), or the base model
#   ./start_llama_server.sh adapters/desk-vX.gguf  also loads a candidate for evaluation (id 1, or 0 with no champion)
set -euo pipefail
SERVING="${SERVING:-$HOME/vartmaan_brain/serving}"
LLAMA_BIN="${LLAMA_BIN:-$HOME/llama.cpp/build/bin/llama-server}"
MODEL="${MODEL:-$HOME/vartmaan_brain/models/Qwen3-14B-Q5_K_M.gguf}"
CHAMP="$(cat "$SERVING/champion.txt" 2>/dev/null || echo base)"
ARGS=(-m "$MODEL" -ngl 99 -c 16384 --parallel 4 --jinja --host 127.0.0.1 --port 8081)
if [[ "$CHAMP" != "base" ]]; then ARGS+=(--lora "$SERVING/adapters/$CHAMP.gguf"); fi
for extra in "$@"; do ARGS+=(--lora "$extra"); done
pkill -f "llama-server.*--port 8081" 2>/dev/null || true
sleep 2
nohup "$LLAMA_BIN" "${ARGS[@]}" > "$SERVING/llama-server.log" 2>&1 &
echo "llama-server starting (champion: $CHAMP). Log: $SERVING/llama-server.log"
for _ in $(seq 1 60); do
  if curl -sf http://127.0.0.1:8081/health >/dev/null; then echo "ready"; exit 0; fi
  sleep 2
done
echo "server did not become ready; check the log" >&2
exit 1
