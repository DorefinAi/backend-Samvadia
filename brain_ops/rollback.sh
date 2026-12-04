#!/usr/bin/env bash
# One-step rollback to the previous champion adapter (or the base model), about 30 s.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
SERVING="${SERVING:-$HOME/vartmaan_brain/serving}"
PREV="$(cat "$SERVING/previous_champion.txt" 2>/dev/null || echo base)"
echo "$PREV" > "$SERVING/champion.txt"
"$ROOT/start_llama_server.sh"
echo "rolled back to $PREV"
