#!/usr/bin/env bash
# =============================================================================
# 老试台复核接口 —— 可试跑的补报 / 换报 / 退回请求脚本
#
# 用法：
#   1) 先用 Docker Compose 启动：  docker compose up -d --build
#      或本地启动：                ./scripts/run_local.sh
#   2) 试跑本脚本：                ./scripts/demo.sh
#      可指定地址：                BASE_URL=http://127.0.0.1:8000 ./scripts/demo.sh
#
# 剧本（5 只表 DDB-001..005）：
#   R1 补报：接入 001/002/003，未应答 1 台
#   R2 补报：接入 001/002，     未应答 1 台        -> 推出 DDB-003 必应答
#   R2 换报：同号改为接入 001，  未应答 0 台        -> DDB-001 确认应答
#   R3 补报：接入 002，          未应答 1 台        -> DDB-002 确认未应答，
#                                                      并反推 DDB-003 应答
#   R4 退回：接入 001/002，      未应答 2 台        -> 与已生效判定矛盾，409 退回，
#                                                      已生效报告/判定原样保留
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
API="${BASE_URL%/}/api"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/meter-demo.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

hr() { printf '\n\033[1;36m========== %s ==========\033[0m\n' "$*"; }
note() { printf '\033[2m$ %s\033[0m\n' "$*"; }

# 发起 JSON 请求，输出 HTTP 状态码，响应体存到 $3
post_json() {
  local path="$1" body="$2" out="$3"
  note "POST $API$path"
  printf '%s\n' "$body" | "$PY" -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null \
    && printf '  (请求体 JSON 合法)\n'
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
hr "1. 建批（给定 5 个表号，上限 20）"
CREATE_BODY='{
  "name": "试跑示例批-补报与退回",
  "meter_ids": ["DDB-001", "DDB-002", "DDB-003", "DDB-004", "DDB-005"]
}'
post_json "/batches" "$CREATE_BODY" "$TMP_DIR/create.json"
"$PY" -m json.tool "$TMP_DIR/create.json" | sed -n '1,12p'
BATCH_ID="$("$PY" "$SCRIPT_DIR/pretty.py" get id < "$TMP_DIR/create.json")"
echo "  BATCH_ID=$BATCH_ID"

# -----------------------------------------------------------------------------
hr "2. 补报第 1 轮：接入 DDB-001/002/003，未应答 1 台"
R1_BODY='{"round_no": 1, "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"], "non_response_count": 1, "note": "首轮"}'
post_json "/batches/$BATCH_ID/rounds" "$R1_BODY" "$TMP_DIR/r1.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/r1.json"

# -----------------------------------------------------------------------------
hr "3. 补报第 2 轮：接入 DDB-001/002，未应答 1 台（可推出 DDB-003 必应答）"
R2_ADD_BODY='{"round_no": 2, "connected_meter_ids": ["DDB-001","DDB-002"], "non_response_count": 1, "note": "第二轮补报"}'
post_json "/batches/$BATCH_ID/rounds" "$R2_ADD_BODY" "$TMP_DIR/r2add.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/r2add.json"

# -----------------------------------------------------------------------------
hr "4. 换报第 2 轮（同 round_no=2 覆盖）：只接 DDB-001，未应答 0 台"
R2_REPLACE_BODY='{"round_no": 2, "connected_meter_ids": ["DDB-001"], "non_response_count": 0, "note": "第二轮换报：DDB-001 全程应答"}'
post_json "/batches/$BATCH_ID/rounds" "$R2_REPLACE_BODY" "$TMP_DIR/r2rep.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/r2rep.json"
ACTION_R2="$("$PY" "$SCRIPT_DIR/pretty.py" get action < "$TMP_DIR/r2rep.json")"
echo "  换报响应 action=$ACTION_R2（应为 replaced）"

# -----------------------------------------------------------------------------
hr "5. 补报第 3 轮：接入 DDB-002，未应答 1 台（全部可确认的表落定）"
R3_BODY='{"round_no": 3, "connected_meter_ids": ["DDB-002"], "non_response_count": 1, "note": "第三轮补报"}'
post_json "/batches/$BATCH_ID/rounds" "$R3_BODY" "$TMP_DIR/r3.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/r3.json"
GOOD_VERSION="$("$PY" "$SCRIPT_DIR/pretty.py" get judgment_version < "$TMP_DIR/r3.json")"
echo "  已生效判定版本 v$GOOD_VERSION"

# -----------------------------------------------------------------------------
hr "6. 退回演示：第 4 轮要求 DDB-001、DDB-002 都未应答，与已生效约束无解"
R4_BAD_BODY='{"round_no": 4, "connected_meter_ids": ["DDB-001","DDB-002"], "non_response_count": 2, "note": "故意矛盾的提交"}'
note "POST $API/batches/$BATCH_ID/rounds"
curl -sS -X POST "$API/batches/$BATCH_ID/rounds" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary "$R4_BAD_BODY" \
  -o "$TMP_DIR/r4bad.json" -w '  -> HTTP %{http_code}（预期 409）\n'
"$PY" -m json.tool "$TMP_DIR/r4bad.json"

BAD_CODE="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["detail"]["code"])' "$TMP_DIR/r4bad.json" 2>/dev/null || echo UNKNOWN)"
if [ "$BAD_CODE" != "NO_SOLUTION" ]; then
  echo "  [FAIL] 矛盾提交未被识别为 NO_SOLUTION（code=$BAD_CODE）" >&2
  exit 1
fi
echo "  [OK] 矛盾提交被拒绝并退回（NO_SOLUTION）"

# -----------------------------------------------------------------------------
hr "7. 核对：已生效轮次仍是 1/2/3，判定仍为 v$GOOD_VERSION"
get_json "/batches/$BATCH_ID/rounds" "$TMP_DIR/rounds.json"
"$PY" -c '
import json
rounds = json.load(open("'"$TMP_DIR"'/rounds.json", encoding="utf-8"))["rounds"]
print("  已生效轮次:", [(r["round_no"], r["connected_meter_ids"], r["non_response_count"]) for r in rounds])
assert [r["round_no"] for r in rounds] == [1, 2, 3], "退回后轮次被改动!"
print("  [OK] 被退回的第 4 轮没有写入")
'

get_json "/batches/$BATCH_ID/judgments" "$TMP_DIR/judgments.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/judgments.json"
CUR_VERSION="$("$PY" "$SCRIPT_DIR/pretty.py" get version < "$TMP_DIR/judgments.json")"
if [ "$CUR_VERSION" != "$GOOD_VERSION" ]; then
  echo "  [FAIL] 退回后判定版本变为 v$CUR_VERSION（应为 v$GOOD_VERSION）" >&2
  exit 1
fi
echo "  [OK] 查询直接取最近生效判定 v$CUR_VERSION，与退回前完全一致"

get_json "/batches/$BATCH_ID/judgment-versions" "$TMP_DIR/versions.json"
"$PY" -c '
import json
vs = json.load(open("'"$TMP_DIR"'/versions.json", encoding="utf-8"))["versions"]
print("  判定版本链:", [(v["version"], v["trigger"], v["is_current"]) for v in vs])
'

hr "试跑完成：补报 / 换报 / 无解退回均符合预期。批次 ID=$BATCH_ID"
echo "  可继续用 Swagger 文档试接口: $BASE_URL/docs"
