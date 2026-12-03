#!/usr/bin/env bash
# 本地直接运行 API（不走 Docker）。首次需：python3 -m pip install -r requirements.txt
# 若用仓库自带 uv 环境：uv venv .venv && uv pip install -r requirements.txt
set -euo pipefail
cd "$(dirname "$0")/.."

export HEATING_DB_PATH="${HEATING_DB_PATH:-$PWD/data/heating.db}"
export AUTO_SEED="${AUTO_SEED:-1}"
export ALLOW_RESET="${ALLOW_RESET:-1}"
export HEATING_DATA_DIR="${HEATING_DATA_DIR:-$PWD/app/data}"

mkdir -p "$(dirname "${HEATING_DB_PATH}")"

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"

if [[ -x ".venv/bin/python" ]]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi

echo "启动供暖补访 API：http://${HOST}:${PORT} （文档 /docs，试跑 python3 scripts/trial.py）"
exec "${PY}" -m uvicorn app.main:app --host "${HOST}" --port "${PORT}" "${@}"
