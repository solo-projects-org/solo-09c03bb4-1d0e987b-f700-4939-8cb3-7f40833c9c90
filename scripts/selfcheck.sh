#!/usr/bin/env bash
# 一键自测：
#   1) 服务层测试（求解演绎 / 无解退回 / 保存失败退回 / 并发交错，31 项）
#      与整批核查服务层测试（引擎对拍 / 版本还原 / 持久化 / 核查遇上换报 /
#      失败保留旧记录 / 20 表 120 轮性能，566 项），无需服务器；
#   2) 若 $BASE_URL 上已有服务，则再跑 HTTP 端到端测试
#      （原有 42 项 + 整批核查 HTTP 45 项）。
# 用法：./scripts/selfcheck.sh [BASE_URL]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"

echo "==> [1/3] 判定服务层自测"
"$PY" "$ROOT/tests/service_check.py"

echo
echo "==> [2/3] 整批核查服务层自测"
"$PY" "$ROOT/tests/crosscheck_check.py"

echo
echo "==> [3/3] HTTP 端到端自测（目标 $BASE_URL）"
if curl -sS --max-time 3 "$BASE_URL/health" >/dev/null 2>&1; then
  "$PY" "$ROOT/tests/self_test.py" "$BASE_URL"
  echo
  "$PY" "$ROOT/tests/crosscheck_http.py" "$BASE_URL"
else
  echo "  未发现运行中的服务（$BASE_URL/health 不可达），跳过 HTTP 测试。"
  echo "  可先执行: docker compose up -d --build  或  ./scripts/run_local.sh"
fi
