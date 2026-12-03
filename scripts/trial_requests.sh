#!/usr/bin/env bash
# =============================================================================
# 供暖调查跳题补访 —— 试跑请求（curl 版）
#
# 用法：
#   1) 先拉起服务：  docker compose up --build        （或 bash scripts/run_dev.sh）
#   2) 再跑本脚本：  bash scripts/trial_requests.sh
#   也可指定地址：   API_BASE=http://192.168.1.10:8000 bash scripts/trial_requests.sh
#
# 依赖：curl、jq（脚本用 jq 从响应中取凭据；断言失败会以非零码退出）。
# 说明：本脚本是“可照抄的请求清单 + 关键断言”；完整断言版见 scripts/trial.py。
# =============================================================================
set -euo pipefail

BASE="${API_BASE:-http://127.0.0.1:8000}"
JQ="$(command -v jq || true)"
if [[ -z "${JQ}" ]]; then
  echo "缺少 jq，请先安装（Debian/Ubuntu: apt install jq），或直接运行 python3 scripts/trial.py" >&2
  exit 2
fi

PASS=0; FAIL=0
ok()   { echo "  ✅ $*"; PASS=$((PASS+1)); }
bad()  { echo "  ❌ $*"; FAIL=$((FAIL+1)); }
# assert_eq <描述> <实际> <期望>
assert_eq() {
  local desc="$1" actual="$2" expected="$3"
  if [[ "${actual}" == "${expected}" ]]; then ok "${desc} (= ${expected})";
  else bad "${desc}: 实际='${actual}' 期望='${expected}'"; fi
}

# req <METHOD> <PATH> [JSON_BODY]  —— 输出响应体，HTTP 状态写入全局 CODE
req() {
  local method="$1" path="$2" body="${3:-}"
  echo ""
  echo "→ ${method} ${path}"
  if [[ -n "${body}" ]]; then
    echo "  body: ${body}"
    RESP="$(curl -sS -w $'\n%{http_code}' -X "${method}" "${BASE}${path}" \
      -H 'Content-Type: application/json' -d "${body}")"
  else
    RESP="$(curl -sS -w $'\n%{http_code}' -X "${method}" "${BASE}${path}")"
  fi
  CODE="$(printf '%s' "${RESP}" | tail -n1)"
  BODY="$(printf '%s' "${RESP}" | sed '$d')"
  echo "← HTTP ${CODE}"
  printf '%s\n' "${BODY}" | "${JQ}" -C '.' 2>/dev/null || printf '%s\n' "${BODY}"
}

echo "================ 供暖调查跳题补访 curl 试跑，目标 ${BASE} ================"

# 0. 健康检查
req GET /health
assert_eq "health status" "$(printf '%s' "${BODY}" | jq -r '.status')" "ok"

# 1. 重置演示库（重复试跑；生产环境可关闭 ALLOW_RESET）
req POST /api/admin/reset-demo
assert_eq "reset questions" "$(printf '%s' "${BODY}" | jq -r '.questions')" "11"
assert_eq "reset rules"     "$(printf '%s' "${BODY}" | jq -r '.rules')" "7"

# 2. 查看跳题规则
req GET /api/skip-rules
assert_eq "规则条数" "$(printf '%s' "${BODY}" | jq '.rules | length')" "7"

# 3. Q04 实时名单（更正前应为 HH-002、HH-010）
req GET /api/followups/Q04/pending
PENDING_IDS="$(printf '%s' "${BODY}" | jq -r '.pending[].household_id' | sort | tr '\n' ' ')"
assert_eq "Q04 待补户" "${PENDING_IDS}" "HH-002 HH-010 "
assert_eq "Q04 路径" "$(printf '%s' "${BODY}" | jq -c '.skip_path')" '["Q03","Q02","Q01"]'

# 4. 王调查员按 Q04 领单，取出两户凭据
req POST /api/followups/claim '{"question_id":"Q04","investigator":"王调查员"}'
C2="$(printf '%s' "${BODY}" | jq -r '.items[] | select(.household_id=="HH-002") | .credential')"
C10="$(printf '%s' "${BODY}" | jq -r '.items[] | select(.household_id=="HH-010") | .credential')"
[[ "${C2}" == bf_* && "${C10}" == bf_* ]] && ok "两户均取得 bf_ 凭据" || bad "凭据提取失败 C2=${C2} C10=${C10}"
echo "  凭据 HH-002: ${C2:0:22}...  HH-010: ${C10:0:22}..."

# 5. 质检更正 HH-010 的路径前题 Q03：faulty -> normal
req POST /api/qc/correct '{"household_id":"HH-010","question_id":"Q03","value":"normal","operator":"质检-李","reason":"复核：表已恢复"}'
assert_eq "Q03 版本递增" "$(printf '%s' "${BODY}" | jq -r '.answer.version')" "2"
assert_eq "影响分析 Q04 更正后不再该答" \
  "$(printf '%s' "${BODY}" | jq -r '.affected_questions[] | select(.question_id=="Q04") | .is_due_after_correction')" "false"

# 6. 按新答案重算 Q04 名单：只剩 HH-002
req GET /api/followups/Q04/pending
PENDING_IDS="$(printf '%s' "${BODY}" | jq -r '.pending[].household_id' | tr '\n' ' ')"
assert_eq "更正后 Q04 名单" "${PENDING_IDS}" "HH-002 "

# 7. HH-010 旧凭据回填 -> 期望 409 PATH_CHANGED
req POST /api/backfill "{\"credential\":\"${C10}\",\"value\":\"reported\"}"
assert_eq "路径变更拒绝码" "$(printf '%s' "${BODY}" | jq -r '.error.code')" "PATH_CHANGED"
assert_eq "定位被改前题" "$(printf '%s' "${BODY}" | jq -r '.error.details.changed_predecessors[0].question_id')" "Q03"

# 8. 更正 HH-002 的路径外无关题 Q10（人数），不影响其 Q04 凭据
req POST /api/qc/correct '{"household_id":"HH-002","question_id":"Q10","value":"s3","operator":"质检-李"}'
assert_eq "Q10 无受影响条件题" "$(printf '%s' "${BODY}" | jq -r '.affected_questions | length')" "0"

# 9. HH-002 原凭据回填 Q04=pending -> 成功
req POST /api/backfill "{\"credential\":\"${C2}\",\"value\":\"pending\",\"investigator\":\"王调查员\"}"
assert_eq "无关题改动后回填" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"
assert_eq "回填答案" "$(printf '%s' "${BODY}" | jq -r '.answer.value')" "pending"
assert_eq "凭据核销" "$(printf '%s' "${BODY}" | jq -r '.ticket.status')" "filled"

# 10. 同一凭据重复回填 -> 409 ALREADY_FILLED
req POST /api/backfill "{\"credential\":\"${C2}\",\"value\":\"reported\"}"
assert_eq "重复回填拒绝码" "$(printf '%s' "${BODY}" | jq -r '.error.code')" "ALREADY_FILLED"

# 11. Q06 领单并回填（燃气链）
req POST /api/followups/claim '{"question_id":"Q06","investigator":"赵调查员"}'
C6="$(printf '%s' "${BODY}" | jq -r '.items[0].credential')"
req POST /api/backfill "{\"credential\":\"${C6}\",\"value\":\"done\"}"
assert_eq "Q06 回填" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"

# 12. Q08 非法选项 422，再合法回填
req POST /api/followups/claim '{"question_id":"Q08","investigator":"赵调查员"}'
C8="$(printf '%s' "${BODY}" | jq -r '.items[0].credential')"
req POST /api/backfill "{\"credential\":\"${C8}\",\"value\":\"bad_value\"}"
assert_eq "非法选项拒绝码" "$(printf '%s' "${BODY}" | jq -r '.error.code')" "OPTION_INVALID"
req POST /api/backfill "{\"credential\":\"${C8}\",\"value\":\"gt8\"}"
assert_eq "Q08 合法回填" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"

# 13. Q11 无条件题领单回填
req POST /api/followups/claim '{"question_id":"Q11","investigator":"钱调查员"}'
C11="$(printf '%s' "${BODY}" | jq -r '.items[0].credential')"
req POST /api/backfill "{\"credential\":\"${C11}\",\"value\":\"yes\"}"
assert_eq "Q11 回填" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"

# 14. 无效凭据
req POST /api/backfill '{"credential":"bf_not_a_real_credential_000000","value":"yes"}'
assert_eq "无效凭据拒绝码" "$(printf '%s' "${BODY}" | jq -r '.error.code')" "CREDENTIAL_INVALID"

# 15. 统计
req GET /api/stats
echo ""
echo "================ 断言结果：PASS=${PASS} FAIL=${FAIL} ================"
if [[ "${FAIL}" -ne 0 ]]; then
  echo "❌ curl 试跑存在失败断言，请查看上方输出" >&2
  exit 1
fi
echo "✅ curl 试跑全部通过"
