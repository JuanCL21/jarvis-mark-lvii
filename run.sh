#!/usr/bin/env bash
# JARVIS Mark-LVII launcher for Linux (Debian 13 Trixie — Desktop & Headless)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export PATH="$HOME/.local/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
  echo "[JARVIS] Error: 'uv' no esta instalado. Instalalo con:" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi

DATA_ROOT="${JARVIS_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/jarvis}"
LOG_DIR="$DATA_ROOT/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/jarvis.log"

NEED_SYNC=0
if [ ! -x ".venv/bin/python" ]; then
  echo "[JARVIS] Creando entorno virtual Python 3.11 con uv..."
  uv venv --python 3.11 .venv
  NEED_SYNC=1
fi

for arg in "$@"; do
  if [ "$arg" = "--sync" ]; then
    NEED_SYNC=1
  fi
done

if [ "$NEED_SYNC" -eq 1 ]; then
  echo "[JARVIS] Instalando dependencias desde requirements.txt..."
  uv pip install --python .venv/bin/python -r requirements.txt
fi

FORWARD_ARGS=()
for arg in "$@"; do
  if [ "$arg" != "--sync" ]; then
    FORWARD_ARGS+=("$arg")
  fi
done

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Iniciando JARVIS (${FORWARD_ARGS[*]:-desktop})..." >> "$LOG_FILE"
exec .venv/bin/python main.py "${FORWARD_ARGS[@]}" 2>&1 | tee -a "$LOG_FILE"
