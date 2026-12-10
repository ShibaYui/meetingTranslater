#!/bin/bash
# Summarize a saved meeting transcript with a local Ollama model (nothing leaves this machine).
#   ./summarize.sh transcripts/20261125-0100.txt
# Writes transcripts/20261125-0100-summary.md next to the transcript (an older one is kept as .md.bak).
# Extra options go to tools/summarize_local.py: --model, --num-ctx, --plan, ... (see --help).
# Settings in config.env: OLLAMA_URL, OLLAMA_MODEL (shared with run.sh), SUMMARY_MODEL, SUMMARY_NUM_CTX.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$HERE/config.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$HERE/config.env"
  set +a
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "Missing dependency: python3" >&2
  exit 1
fi
exec python3 "$HERE/tools/summarize_local.py" "$@"
