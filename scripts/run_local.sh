#!/usr/bin/env bash
# 本地直接启动（不使用 Docker）。
# 若依赖装在 /workspace/.pydeps（pip --target），自动加入 PYTHONPATH。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export REVIEW_DB_PATH="${REVIEW_DB_PATH:-$ROOT/data/review.db}"
if [ -d "$ROOT/.pydeps" ]; then
  export PYTHONPATH="$ROOT/.pydeps${PYTHONPATH:+:$PYTHONPATH}"
fi
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
echo "Starting meter-review API on http://$HOST:$PORT  (db=$REVIEW_DB_PATH)"
exec python3 -m uvicorn app.main:app --host "$HOST" --port "$PORT"
