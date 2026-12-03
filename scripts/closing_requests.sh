#!/usr/bin/env bash
# =============================================================================
# 供暖调查收尾 · 前题更正 + 按题开批/结批复查 —— 可照抄的 curl API 示例 + 断言
#
# 用法：
#   1) 先拉起服务：  docker compose up --build        （或 bash scripts/run_dev.sh）
#   2) 再跑本脚本：  bash scripts/closing_requests.sh
#   也可指定地址：   API_BASE=http://192.168.1.10:8000 bash scripts/closing_requests.sh
#
# 依赖：curl、jq。完整断言版（纯标准库）见 scripts/closing_trial.py。
# 剧本（Q04 链 Q04←Q03←Q02←Q01，触发 central→meter→faulty）：
#   开批锁定 4 户：HH-002（补齐）、HH-010（前题更正退出）、
#                  HH-020（全程未动=该答未答，两项留空）、
#                  HH-021（先补齐后因前题更正退出）；
#   结批计数期望 该答未答=1 / 该答且已答=1 / 按规则不再应答=2；
#   再次结批与凭批号查询均返回同一份原报告。
# =============================================================================
set -euo pipefail

BASE="${API_BASE:-http://127.0.0.1:8000}"
JQ="$(command -v jq || true)"
if [[ -z "${JQ}" ]]; then
  echo "缺少 jq，请先安装（Debian/Ubuntu: apt install jq），或直接运行 python3 scripts/closing_trial.py" >&2
  exit 2
fi

PASS=0; FAIL=0
ok()  { echo "  ✅ $*"; PASS=$((PASS+1)); }
bad() { echo "  ❌ $*"; FAIL=$((FAIL+1)); }
assert_eq() {
  local desc="$1" actual="$2" expected="$3"
  if [[ "${actual}" == "${expected}" ]]; then ok "${desc} (= ${expected})";
  else bad "${desc}: 实际='${actual}' 期望='${expected}'"; fi
}

TMP="$(mktemp -d -t heating-closing-XXXXXX)"
trap 'rm -rf "${TMP}"' EXIT

# req <METHOD> <PATH> [JSON_BODY]  —— 打印请求/响应；HTTP 状态写入全局 CODE，响应体写入 BODY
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

echo "================ 供暖收尾 开批/结批 curl 示例，目标 ${BASE} ================"

# 0. 健康检查 + 重置
req GET /health
assert_eq "health status" "$(printf '%s' "${BODY}" | jq -r '.status')" "ok"

req POST /api/admin/reset-demo
assert_eq "reset questions" "$(printf '%s' "${BODY}" | jq -r '.questions')" "11"
assert_eq "reset answers"    "$(printf '%s' "${BODY}" | jq -r '.answers')" "53"

# 1. 第一次领 Q04，取 HH-002 凭据
req POST /api/followups/claim '{"question_id":"Q04","investigator":"王调查员"}'
C2="$(printf '%s' "${BODY}" | jq -r '.items[] | select(.household_id=="HH-002") | .credential')"
[[ "${C2}" == bf_* ]] && ok "取得 HH-002 回填凭据" || bad "HH-002 凭据提取失败"

# 2. 导入两户新的 Q04 漏答户（HH-020 不动；HH-021 先补后退）
req POST /api/admin/import/responses '{
  "households": [{"id":"HH-020","anon_label":"匿名户-020"},{"id":"HH-021","anon_label":"匿名户-021"}],
  "answers": [
    {"household_id":"HH-020","question_id":"Q01","value":"central"},
    {"household_id":"HH-020","question_id":"Q02","value":"meter"},
    {"household_id":"HH-020","question_id":"Q03","value":"faulty"},
    {"household_id":"HH-021","question_id":"Q01","value":"central"},
    {"household_id":"HH-021","question_id":"Q02","value":"meter"},
    {"household_id":"HH-021","question_id":"Q03","value":"faulty"}
  ]}'
assert_eq "新户答案插入数" "$(printf '%s' "${BODY}" | jq -r '.import.answers_inserted')" "6"

# 3. 第二次领 Q04，取 HH-021 凭据
req POST /api/followups/claim '{"question_id":"Q04","investigator":"王调查员"}'
C21="$(printf '%s' "${BODY}" | jq -r '.items[] | select(.household_id=="HH-021") | .credential')"
assert_eq "第二次领单户数" "$(printf '%s' "${BODY}" | jq -r '.item_count')" "4"
[[ "${C21}" == bf_* ]] && ok "取得 HH-021 回填凭据" || bad "HH-021 凭据提取失败"

# 4. ★ 开批：按题锁定队列 / 整条跳题路径 / 流水起点
echo ""
echo "########## 示例 A：按题开批 POST /api/closing/batches/open ##########"
req POST /api/closing/batches/open '{"question_id":"Q04","operator":"统计员-赵","note":"2026 供暖季收尾第一批"}'
BNO="$(printf '%s' "${BODY}" | jq -r '.batch.batch_no')"
START="$(printf '%s' "${BODY}" | jq -r '.batch.audit_start_seq')"
assert_eq "批号前缀" "$(printf '%s' "${BNO}" | cut -c1-3)" "CB-"
assert_eq "开批状态" "$(printf '%s' "${BODY}" | jq -r '.batch.status')" "open"
assert_eq "锁定队列户数" "$(printf '%s' "${BODY}" | jq -r '.batch.cohort_count')" "4"
assert_eq "队列户排序" "$(printf '%s' "${BODY}" | jq -r '[.lock.cohort[].household_id] | join(",")')" \
  "HH-002,HH-010,HH-020,HH-021"
assert_eq "整条路径" "$(printf '%s' "${BODY}" | jq -c '.lock.path_question_ids')" \
  '["Q04","Q03","Q02","Q01"]'
assert_eq "锁定触发边" "$(printf '%s' "${BODY}" | jq -c '[.lock.locked_edges[] | [.target_question_id,.trigger_option]]')" \
  '[["Q04","faulty"],["Q03","meter"],["Q02","central"]]'
assert_eq "流水起点=59" "${START}" "59"
echo "  批号 BNO=${BNO}  流水起点 START=${START}"

# 5. ★ 前题更正：HH-010 的 Q03 faulty -> normal（该户因此退出 Q04 应答范围）
echo ""
echo "########## 示例 B：前题更正 POST /api/qc/correct（HH-010/Q03） ##########"
req POST /api/qc/correct '{"household_id":"HH-010","question_id":"Q03","value":"normal","operator":"质检-李","reason":"收尾复核：热量表已恢复正常"}'
A10="$(printf '%s' "${BODY}" | jq -r '.audit.audit_id')"
assert_eq "Q03 版本 1->2" "$(printf '%s' "${BODY}" | jq -r '.answer.version')" "2"
assert_eq "影响分析 Q04 更正前该答" "$(printf '%s' "${BODY}" | jq -r '.affected_questions[] | select(.question_id=="Q04") | .was_due_before_correction')" "true"
assert_eq "影响分析 Q04 更正后不该答" "$(printf '%s' "${BODY}" | jq -r '.affected_questions[] | select(.question_id=="Q04") | .is_due_after_correction')" "false"

# 6. 期间回填补齐：HH-002（无关题改动不涉及；其路径未变，凭据有效）
req POST /api/backfill "$(printf '{"credential":"%s","value":"pending","investigator":"王调查员"}' "${C2}")"
A2="$(printf '%s' "${BODY}" | jq -r '.audit_id')"
assert_eq "HH-002 回填成功" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"
assert_eq "HH-002 答案来源" "$(printf '%s' "${BODY}" | jq -r '.answer.source')" "backfill"

# 7. HH-021 先补齐 Q04，再更正其前题 Q03（期末归入退出类，末笔流水为更正）
req POST /api/backfill "$(printf '{"credential":"%s","value":"reported","investigator":"王调查员"}' "${C21}")"
A21="$(printf '%s' "${BODY}" | jq -r '.audit_id')"
assert_eq "HH-021 回填成功" "$(printf '%s' "${BODY}" | jq -r '.ok')" "true"

req POST /api/qc/correct '{"household_id":"HH-021","question_id":"Q03","value":"normal","operator":"质检-李","reason":"收尾复核：表状态更正"}'
A21C="$(printf '%s' "${BODY}" | jq -r '.audit.audit_id')"
if [[ -n "${A21C}" && "${A21C}" -gt "${START}" ]]; then ok "HH-021 Q03 更正流水号 ${A21C} > 起点 ${START}"; else bad "HH-021 更正流水号异常 A21C=${A21C} START=${START}"; fi

# 8. ★ 结批：逐笔回放 + 三分类计数 + 逐户流水号/来源
echo ""
echo "########## 示例 C：结批复查 POST /api/closing/batches/{批号}/close ##########"
req POST "/api/closing/batches/${BNO}/close"
printf '%s' "${BODY}" | jq -S '.report' > "${TMP}/report1.json"
assert_eq "结批首次生成 reused=false" "$(printf '%s' "${BODY}" | jq -r '.reused')" "false"
assert_eq "合计户数"   "$(printf '%s' "${BODY}" | jq -r '.report.counts.total')" "4"
assert_eq "该答未答"   "$(printf '%s' "${BODY}" | jq -r '.report.counts.due_unanswered')" "1"
assert_eq "该答且已答" "$(printf '%s' "${BODY}" | jq -r '.report.counts.due_answered')" "1"
assert_eq "不再应答"   "$(printf '%s' "${BODY}" | jq -r '.report.counts.not_responding')" "2"
assert_eq "回放流水笔数" "$(printf '%s' "${BODY}" | jq -r '.report.audit_events_replayed')" "4"

assert_eq "HH-002 分类" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-002") | .category')" "due_answered"
assert_eq "HH-002 末笔流水号" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-002") | .last_transition_seq')" "${A2}"
assert_eq "HH-002 末笔来源" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-002") | .last_transition_source')" "backfill"

assert_eq "HH-010 分类" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-010") | .category')" "not_responding"
assert_eq "HH-010 末笔流水号" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-010") | .last_transition_seq')" "${A10}"
assert_eq "HH-010 末笔来源" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-010") | .last_transition_source')" "qc_correction"

assert_eq "HH-020 分类" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-020") | .category')" "due_unanswered"
assert_eq "HH-020 流水号留空(null)" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-020") | .last_transition_seq')" "null"
assert_eq "HH-020 来源留空(null)" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-020") | .last_transition_source')" "null"

assert_eq "HH-021 分类（已补齐但退出范围）" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-021") | .category')" "not_responding"
assert_eq "HH-021 末笔流水=最后一次更正" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-021") | .last_transition_seq')" "${A21C}"
assert_eq "HH-021 末笔来源" "$(printf '%s' "${BODY}" | jq -r '.report.households[] | select(.household_id=="HH-021") | .last_transition_source')" "qc_correction"

# 9. ★ 凭批号查询：返回原报告
echo ""
echo "########## 示例 D：凭批号复查 GET /api/closing/batches/{批号} ##########"
req GET "/api/closing/batches/${BNO}"
printf '%s' "${BODY}" | jq -S '.report' > "${TMP}/report_get.json"
assert_eq "查询状态 closed" "$(printf '%s' "${BODY}" | jq -r '.batch.status')" "closed"
if diff -q "${TMP}/report1.json" "${TMP}/report_get.json" >/dev/null; then ok "GET 报告与结批原报告一致"; else bad "GET 报告与结批报告不一致"; fi

# 10. 再次结批：幂等返回原报告
req POST "/api/closing/batches/${BNO}/close"
assert_eq "再次结批 reused=true" "$(printf '%s' "${BODY}" | jq -r '.reused')" "true"
printf '%s' "${BODY}" | jq -S '.report' > "${TMP}/report2.json"
if diff -q "${TMP}/report1.json" "${TMP}/report2.json" >/dev/null; then ok "再次结批返回同一原报告"; else bad "再次结批报告发生变化"; fi

# 11. 结批后继续更正，报告仍不变（不可变）
req POST /api/qc/correct '{"household_id":"HH-010","question_id":"Q03","value":"faulty","operator":"质检-王","reason":"结批后改回"}'
req POST "/api/closing/batches/${BNO}/close"
assert_eq "结批后再结批仍 reused=true" "$(printf '%s' "${BODY}" | jq -r '.reused')" "true"
printf '%s' "${BODY}" | jq -S '.report' > "${TMP}/report3.json"
if diff -q "${TMP}/report1.json" "${TMP}/report3.json" >/dev/null; then ok "结批后改答案，原报告不变"; else bad "结批后报告被污染"; fi

# 12. 异常批号
req GET /api/closing/batches/CB-does-not-exist
assert_eq "查询假批号 HTTP 404" "${CODE}" "404"
assert_eq "查询假批号错误码" "$(printf '%s' "${BODY}" | jq -r '.error.code')" "CLOSING_BATCH_NOT_FOUND"
req POST /api/closing/batches/CB-does-not-exist/close
assert_eq "结批假批号 HTTP 404" "${CODE}" "404"

echo ""
echo "================ 收尾 curl 示例结果：PASS=${PASS} FAIL=${FAIL} ================"
if [[ "${FAIL}" -gt 0 ]]; then
  echo "❌ 存在失败断言" >&2
  exit 1
fi
echo "✅ 前题更正、开批锁定、结批三分类复查与幂等/不可变全部符合预期"
