#!/usr/bin/env bash
# =============================================================================
# 老试台复核接口 —— 整批互证核查（cross-check）可试跑剧本
#
# 用法：
#   1) 先用 Docker Compose 启动：  docker compose up -d --build
#      或本地启动：                ./scripts/run_local.sh
#   2) 试跑本脚本：                ./scripts/crosscheck_demo.sh
#      可指定地址：                BASE_URL=http://127.0.0.1:8000 ./scripts/crosscheck_demo.sh
#
# 三个必试场景：
#   A. 互证：5 表剧本（R1/R2补报/R2换报/R3）后对现行 v5 发起整批核查，
#      逐轮列出“排除本轮后其余轮允许的本轮未应答数取值”：
#        R1 取值 [1,2]（原报 1）-> 需查底单
#        R2 取值 [0]  （原报 0）-> 互证通过（R1+R3 独立推出 R2 的 0）
#        R3 取值 [0,1]（原报 1）-> 需查底单
#   B. 历史回查：指定 version=3 核查旧版（还原 R2 补报时载荷），
#      再按版号 GET 回查；对从未核查的现行版 GET /current 得到 404 明示。
#   C. 核查遇上换报：调用 scripts/crosscheck_concurrent_demo.py 做真实
#      HTTP 并发（20 表 20 轮），验证核查按开始版冻结保存、换报照常生效、
#      旧版可回查、新版未核查被明示。
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
API="${BASE_URL%/}/api"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/meter-cross-demo.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

hr() { printf '\n\033[1;36m========== %s ==========\033[0m\n' "$*"; }
note() { printf '\033[2m$ %s\033[0m\n' "$*"; }

post_json() {
  local path="$1" body="$2" out="$3"
  note "POST $API$path"
  curl -sS -X POST "$API$path" \
    -H 'Content-Type: application/json; charset=utf-8' \
    --data-binary "$body" \
    -o "$out" -w '  -> HTTP %{http_code}\n'
}

get_json() {
  local path="$1" out="$2"
  note "GET $API$path"
  curl -sS -X GET "$API$path" -o "$out" -w '  -> HTTP %{http_code}\n'
}

# -----------------------------------------------------------------------------
hr "0. 健康检查：$BASE_URL"
curl -sS "$BASE_URL/health" | "$PY" -m json.tool

# -----------------------------------------------------------------------------
hr "A1. 建批（5 个表号）并复现补报/换报剧本，使现行判定为 v5"
CREATE_BODY='{
  "name": "整批核查示例批",
  "meter_ids": ["DDB-001", "DDB-002", "DDB-003", "DDB-004", "DDB-005"]
}'
post_json "/batches" "$CREATE_BODY" "$TMP_DIR/create.json"
BATCH_ID="$("$PY" "$SCRIPT_DIR/pretty.py" get id < "$TMP_DIR/create.json")"
echo "  BATCH_ID=$BATCH_ID"

post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 1, "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"], "non_response_count": 1}' \
  "$TMP_DIR/r1.json" >/dev/null
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 2, "connected_meter_ids": ["DDB-001","DDB-002"], "non_response_count": 1}' \
  "$TMP_DIR/r2add.json" >/dev/null
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 2, "connected_meter_ids": ["DDB-001"], "non_response_count": 0, "note": "第二轮换报"}' \
  "$TMP_DIR/r2rep.json" >/dev/null
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 3, "connected_meter_ids": ["DDB-002"], "non_response_count": 1}' \
  "$TMP_DIR/r3.json" >/dev/null
echo "  四轮提交完成（R2 经历补报->换报），现行判定版 v5"

# -----------------------------------------------------------------------------
hr "A2. 发起整批核查（省略 version -> 取核查开始时生效版 v5，按 v5 还原报告）"
note "POST $API/batches/$BATCH_ID/cross-checks"
curl -sS -X POST "$API/batches/$BATCH_ID/cross-checks" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -o "$TMP_DIR/cc-v5.json" -w '  -> HTTP %{http_code}\n'
"$PY" "$SCRIPT_DIR/pretty.py" cross "$TMP_DIR/cc-v5.json"

"$PY" - "$TMP_DIR/cc-v5.json" <<'PYASSERT'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["based_version"] == 5, doc["based_version"]
assert doc["version_source"] == "current_at_check_start"
assert doc["reconstruction_matches_snapshot"] is True
rm = {r["round_no"]: r for r in doc["rounds"]}
assert rm[1]["possible_non_response_counts"] == [1, 2], rm[1]
assert rm[1]["status"] == "needs_base_sheet"
assert rm[2]["possible_non_response_counts"] == [0], rm[2]
assert rm[2]["status"] == "mutual_verified"
assert rm[3]["possible_non_response_counts"] == [0, 1], rm[3]
assert rm[3]["status"] == "needs_base_sheet"
assert doc["passed_round_numbers"] == [2]
assert doc["needs_base_sheet_round_numbers"] == [1, 3]
print("  [OK] 互证断言全部通过：仅 R2 互证通过，R1/R3 需查底单")
PYASSERT

# -----------------------------------------------------------------------------
hr "A3. 查现行版核查结果（GET /cross-checks/current）"
get_json "/batches/$BATCH_ID/cross-checks/current" "$TMP_DIR/current.json"
CUR_CC="$("$PY" "$SCRIPT_DIR/pretty.py" get check_id < "$TMP_DIR/current.json")"
echo "  现行 v5 核查记录 check_id=$CUR_CC"

# -----------------------------------------------------------------------------
hr "B1. 历史回查：指定判定版 v3 发起核查（按 v3 还原：R2 还是补报载荷）"
post_json "/batches/$BATCH_ID/cross-checks" \
  '{"version": 3}' "$TMP_DIR/cc-v3.json"
"$PY" "$SCRIPT_DIR/pretty.py" cross "$TMP_DIR/cc-v3.json"

"$PY" - "$TMP_DIR/cc-v3.json" <<'PYASSERT'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["based_version"] == 3 and doc["version_source"] == "requested"
rm = {r["round_no"]: r for r in doc["rounds"]}
assert [r["round_no"] for r in doc["rounds"]] == [1, 2]
assert rm[2]["connected_meter_ids"] == ["DDB-001", "DDB-002"]  # 换报前的补报载荷
assert rm[2]["possible_non_response_counts"] == [0, 1]
print("  [OK] 历史 v3 还原与取值断言通过（R2 为补报时 [001,002] 计数1）")
PYASSERT

hr "B2. 旧版按号回查：GET /cross-checks/versions/3"
get_json "/batches/$BATCH_ID/cross-checks/versions/3" "$TMP_DIR/v3-get.json"
V3_ID_NEW="$("$PY" "$SCRIPT_DIR/pretty.py" get check_id < "$TMP_DIR/cc-v3.json")"
V3_ID_GET="$("$PY" "$SCRIPT_DIR/pretty.py" get check_id < "$TMP_DIR/v3-get.json")"
if [ "$V3_ID_NEW" != "$V3_ID_GET" ]; then
  echo "  [FAIL] 按版号回查的 check_id 与刚保存的不一致" >&2; exit 1
fi
echo "  [OK] GET versions/3 回查到同一份整份结果 ($V3_ID_GET)"

hr "B3. 记录列表：GET /cross-checks（可看每个版是否已核查）"
get_json "/batches/$BATCH_ID/cross-checks" "$TMP_DIR/list.json"
"$PY" -c '
import json
lst = json.load(open("'"$TMP_DIR"'/list.json", encoding="utf-8"))
print("  当前生效版 v%s；核查记录（倒序）:" % lst["current_version"])
for r in lst["records"]:
    print("   - check=%s based=v%s current=%s 轮=%s 互证=%s 需查=%s %s" % (
        r["check_id"], r["based_version"], r["based_version_is_current"],
        r["round_count"], r["mutual_verified_count"], r["needs_base_sheet_count"],
        r["created_at"]))
assert [r["based_version"] for r in lst["records"]] == [3, 5]
print("  [OK] 列表含 v3/v5 两份按版号整份保存的核查记录")
'

hr "B4. 现行版尚未核查时的明示：新建批（v1 未核查）后 GET /current"
post_json "/batches" '{"name":"未核查明示批","meter_ids":["A","B"]}' "$TMP_DIR/fresh.json" >/dev/null
FRESH_BID="$("$PY" "$SCRIPT_DIR/pretty.py" get id < "$TMP_DIR/fresh.json")"
note "GET $API/batches/$FRESH_BID/cross-checks/current"
set +e
curl -sS -X GET "$API/batches/$FRESH_BID/cross-checks/current" \
  -o "$TMP_DIR/unchecked.json" -w '  -> HTTP %{http_code}（预期 404）\n'
set -e
"$PY" -m json.tool "$TMP_DIR/unchecked.json"
"$PY" - "$TMP_DIR/unchecked.json" <<'PYASSERT'
import json, sys
body = json.load(open(sys.argv[1], encoding="utf-8"))
detail = body["detail"]
assert detail["code"] == "CROSS_CHECK_NOT_FOUND"
assert detail["version"] == 1 and detail["current_version"] == 1
assert "尚未做整批互证核查" in detail["message"]
print("  [OK] 现行版未核查时返回 404 CROSS_CHECK_NOT_FOUND 并明示如何发起")
PYASSERT

# -----------------------------------------------------------------------------
hr "C. 核查遇上换报：真实 HTTP 并发（20 表 20 轮，核查计算窗口内换 R1）"
"$PY" "$SCRIPT_DIR/crosscheck_concurrent_demo.py" "$BASE_URL"

# -----------------------------------------------------------------------------
hr "全部场景试跑完成"
echo "  互证批次 BATCH_ID=$BATCH_ID（v5 核查 $CUR_CC；v3 核查 $V3_ID_GET）"
echo "  Swagger 文档: $BASE_URL/docs （标签 cross-checks）"
