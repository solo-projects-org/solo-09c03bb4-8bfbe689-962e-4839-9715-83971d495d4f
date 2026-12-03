#!/usr/bin/env python3
"""供暖调查跳题补访 —— 端到端试跑脚本（仅用 Python 标准库）。

对已启动的 API 依次执行：
  0. 健康检查 / 演示库重置 / 通过 HTTP 导入规则与匿名答卷
  1. 按 Q04（链式条件题 Q04←Q03←Q02←Q01）领单，核对名单与凭据快照
  2. 实时名单核对 Q06 / Q08 / Q11（含无条件题）
  3. 质检更正 HH-010 的路径前题 Q03：名单按新答案收缩
  4. 用 HH-010 旧凭据回填 -> 期望 409 PATH_CHANGED（路径前题领单后改过）
  5. 质检更正 HH-002 的路径外无关题 Q10 -> 旧凭据回填成功（无关题改动不拦截）
  6. 同一凭据重复回填 -> 期望 409 ALREADY_FILLED
  7. 重新领 Q04 -> 0 户；Q06/Q08/Q11 领单回填；非法选项 422
  8. 无效凭据 404；审计留痕与统计核对

用法：
  python3 scripts/trial.py                      # 默认 http://127.0.0.1:8000，先重置
  API_BASE=http://host:8000 python3 scripts/trial.py --no-reset
  python3 scripts/trial.py --base http://localhost:8000
退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "app" / "data"

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass


# --------------------------------------------------------------------------- #
# 极简 HTTP 客户端
# --------------------------------------------------------------------------- #
class ApiClient:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload
        except URLError as exc:
            raise SystemExit(
                f"\n[连接失败] 无法访问 {url}：{exc.reason}\n"
                "请先启动 API，例如：\n"
                "  docker compose up --build\n"
                "  或：bash scripts/run_dev.sh"
            )


# --------------------------------------------------------------------------- #
# 断言计数
# --------------------------------------------------------------------------- #
PASS_COUNT = 0
FAIL_COUNT = 0
FAILURES: list[tuple[str, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT, FAIL_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"    ✅ {name}")
    else:
        FAIL_COUNT += 1
        FAILURES.append((name, detail))
        print(f"    ❌ {name}  {detail}")


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def show_request(method: str, path: str, body: dict | None = None) -> None:
    line = f"  → {method} {path}"
    if body is not None:
        compact = json.dumps(body, ensure_ascii=False)
        if len(compact) > 220:
            compact = compact[:217] + "..."
        line += f"  body={compact}"
    print(line)


def load_demo_bundle() -> dict:
    questions = json.loads((DATA_DIR / "questions.json").read_text(encoding="utf-8"))
    rules = json.loads((DATA_DIR / "skip_rules.json").read_text(encoding="utf-8"))
    responses = json.loads((DATA_DIR / "responses.json").read_text(encoding="utf-8"))
    answers = [
        a
        for a in responses["answers"]
        if isinstance(a, dict) and {"household_id", "question_id", "value"} <= set(a)
    ]
    return {
        "questions": questions,
        "rules": rules,
        "households": responses["households"],
        "answers": answers,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="供暖补访 API 端到端试跑")
    parser.add_argument("--base", default=__import__("os").environ.get("API_BASE", "http://127.0.0.1:8000"))
    parser.add_argument("--no-reset", action="store_true", help="不调用 /api/admin/reset-demo")
    parser.add_argument("--skip-import", action="store_true", help="跳过 HTTP 导入 bundle 步骤")
    args = parser.parse_args()

    api = ApiClient(args.base)
    print(f"供暖调查跳题补访 · 试跑目标：{args.base}")

    # 0. 健康检查 -------------------------------------------------------------
    section("0. 健康检查")
    status, health = api.call("GET", "/health")
    show_request("GET", "/health")
    print(f"    ← HTTP {status}  status={health.get('status') if health else None}")
    check("GET /health 返回 200 且 status=ok", status == 200 and health and health.get("status") == "ok")

    # 重置演示库（保证脚本可重复执行）
    if not args.no_reset:
        section("1. 重置演示数据库（可选的试跑便利接口）")
        status, reset = api.call("POST", "/api/admin/reset-demo")
        show_request("POST", "/api/admin/reset-demo")
        print(f"    ← HTTP {status}  {json.dumps(reset, ensure_ascii=False)[:300]}")
        check("重置接口返回 200 且装入 11 题 / 7 规则 / 10 户 / 53 答案",
              status == 200 and reset and reset.get("questions") == 11
              and reset.get("rules") == 7 and reset.get("households") == 10
              and reset.get("answers") == 53,
              detail=f"status={status}, body={reset}")

    # 通过 FastAPI 导入一套规则 + 匿名答卷 -----------------------------------
    if not args.skip_import:
        section("2. 通过 POST /api/admin/import/bundle 导入跳题规则与匿名答卷")
        bundle = load_demo_bundle()
        status, imp = api.call("POST", "/api/admin/import/bundle", bundle)
        show_request("POST", "/api/admin/import/bundle",
                      {"questions": f"<{len(bundle['questions'])} 题>",
                       "rules": f"<{len(bundle['rules'])} 条>",
                       "households": f"<{len(bundle['households'])} 户>",
                       "answers": f"<{len(bundle['answers'])} 条>"})
        print(f"    ← HTTP {status}  {json.dumps(imp, ensure_ascii=False)[:400]}")
        check("导入 bundle 返回 200", status == 200 and imp and imp.get("ok") is True,
              detail=f"status={status} body={imp}")
        if imp:
            ri = imp.get("import", {}).get("rules_import", {})
            si = imp.get("import", {}).get("responses_import", {})
            check("规则整体替换为 7 条", ri.get("rules_replaced") == 7, detail=str(ri))
            check("答卷导入计数正常（插入+更新+不变=53）",
                  (si.get("answers_inserted", 0) + si.get("answers_updated", 0)
                   + si.get("answers_unchanged", 0)) == 53, detail=str(si))

    # 元数据核对 -------------------------------------------------------------
    section("3. 元数据：题目与跳题规则")
    status, qresp = api.call("GET", "/api/questions")
    show_request("GET", "/api/questions")
    qs = qresp.get("questions", []) if qresp else []
    check("题目总数 11", status == 200 and len(qs) == 11, detail=f"got {len(qs)}")
    qmap = {q["id"]: q for q in qs}
    check("Q04 是条件题且路径规则为 Q03==faulty",
          qmap.get("Q04", {}).get("conditional") is True
          and qmap["Q04"]["rule"]["predecessor_question_id"] == "Q03"
          and qmap["Q04"]["rule"]["trigger_option"] == "faulty",
          detail=json.dumps(qmap.get("Q04"), ensure_ascii=False))
    check("Q10 是无条件题（路径外无关题候选）", qmap.get("Q10", {}).get("conditional") is False)

    status, rresp = api.call("GET", "/api/skip-rules")
    show_request("GET", "/api/skip-rules")
    rules = rresp.get("rules", []) if rresp else []
    check("跳题规则 7 条，且每题最多一条", len(rules) == 7
          and len({r["target_question_id"] for r in rules}) == 7, detail=f"got {len(rules)}")

    # 4. Q04 实时名单 + 领单 --------------------------------------------------
    section("4. 按题领单：Q04（路径 Q04←Q03←Q02←Q01，触发链 central→meter→faulty）")
    status, pend = api.call("GET", "/api/followups/Q04/pending")
    show_request("GET", "/api/followups/Q04/pending")
    pids = [p["household_id"] for p in pend.get("pending", [])] if pend else []
    print(f"    ← HTTP {status}  pending_count={pend.get('pending_count')} 户={pids}")
    check("更正前 Q04 该答未答户恰为 HH-002、HH-010",
          status == 200 and pend.get("pending_count") == 2 and set(pids) == {"HH-002", "HH-010"},
          detail=str(pend))
    check("名单附带跳题路径 [Q03, Q02, Q01]", pend and pend.get("skip_path") == ["Q03", "Q02", "Q01"],
          detail=str(pend and pend.get("skip_path")))

    status, claim = api.call("POST", "/api/followups/claim",
                             {"question_id": "Q04", "investigator": "王调查员"})
    show_request("POST", "/api/followups/claim", {"question_id": "Q04", "investigator": "王调查员"})
    print(f"    ← HTTP {status}  batch={claim.get('batch_id')}  count={claim.get('item_count')}")
    check("领单成功，批次含 2 个补访项", status == 200 and claim and claim.get("item_count") == 2,
          detail=f"status={status} body={claim}")
    items = {it["household_id"]: it for it in claim.get("items", [])} if claim else {}
    check("两户都拿到 bf_ 开头的回填凭据",
          set(items) == {"HH-002", "HH-010"}
          and all(it["credential"].startswith("bf_") and len(it["credential"]) > 20 for it in items.values()),
          detail=json.dumps({k: v.get("credential") for k, v in items.items()}, ensure_ascii=False))
    c2 = items.get("HH-002", {}).get("credential")
    c10 = items.get("HH-010", {}).get("credential")
    snap10 = items.get("HH-010", {}).get("path_snapshot", [])
    check("凭据快照记录路径三前题且版本均为 1",
          [s["question_id"] for s in snap10] == ["Q03", "Q02", "Q01"]
          and all(s["version"] == 1 for s in snap10), detail=json.dumps(snap10, ensure_ascii=False))

    # 5. 其它题名单 -----------------------------------------------------------
    section("5. 其它题目名单核对（Q06 燃气链 / Q08 电采暖链 / Q11 无条件题）")
    for qid, expect_hh in [("Q06", "HH-006"), ("Q08", "HH-008"), ("Q11", "HH-009")]:
        status, p = api.call("GET", f"/api/followups/{qid}/pending")
        show_request("GET", f"/api/followups/{qid}/pending")
        hhs = [x["household_id"] for x in p.get("pending", [])] if p else []
        print(f"    ← {qid} pending={hhs}")
        check(f"{qid} 名单仅 {expect_hh}", status == 200 and hhs == [expect_hh], detail=str(hhs))
    # 反例：Q02 对 HH-001 不缺、Q03 对 HH-004 不该答
    status, p2 = api.call("GET", "/api/followups/Q02/pending")
    check("Q02（集中供暖计费）无漏答户", p2 and p2.get("pending_count") == 0, detail=str(p2 and p2.get("pending")))

    # 6. 质检更正 HH-010 的路径前题 Q03 --------------------------------------
    section("6. 质检更正：HH-010 的 Q03 由 faulty 改为 normal（领单后改过路径前题）")
    status, corr = api.call("POST", "/api/qc/correct", {
        "household_id": "HH-010", "question_id": "Q03",
        "value": "normal", "operator": "质检-李", "reason": "电话复核：热量表已恢复正常",
    })
    show_request("POST", "/api/qc/correct",
                  {"household_id": "HH-010", "question_id": "Q03", "value": "normal",
                   "operator": "质检-李", "reason": "电话复核：热量表已恢复正常"})
    print(f"    ← HTTP {status}  changed={corr.get('changed') if corr else None}  "
          f"version={corr.get('answer', {}).get('version') if corr else None}")
    check("更正成功且版本号 1→2",
          status == 200 and corr and corr.get("changed") is True
          and corr.get("answer", {}).get("version") == 2
          and corr.get("answer", {}).get("source") == "qc_correction",
          detail=f"status={status} body={corr}")
    aff = {a["question_id"]: a for a in corr.get("affected_questions", [])} if corr else {}
    check("影响分析指出 Q04 更正前该答、更正后不再该答",
          aff.get("Q04", {}).get("was_due_before_correction") is True
          and aff.get("Q04", {}).get("is_due_after_correction") is False
          and aff["Q04"].get("pending_after") is False,
          detail=json.dumps(aff, ensure_ascii=False))

    status, pend = api.call("GET", "/api/followups/Q04/pending")
    pids = [p["household_id"] for p in pend.get("pending", [])] if pend else []
    show_request("GET", "/api/followups/Q04/pending")
    print(f"    ← 更正后 Q04 pending={pids}（按新答案出名单）")
    check("更正后 Q04 名单只剩 HH-002（HH-010 已退出）",
          pend and pend.get("pending_count") == 1 and pids == ["HH-002"], detail=str(pids))

    # 7. HH-010 旧凭据回填 -> PATH_CHANGED ------------------------------------
    section("7. 用 HH-010 领单时的旧凭据回填 Q04 —— 期望被退回 PATH_CHANGED")
    status, bf = api.call("POST", "/api/backfill",
                          {"credential": c10, "value": "reported", "investigator": "王调查员"})
    show_request("POST", "/api/backfill", {"credential": c10[:18] + "...", "value": "reported"})
    print(f"    ← HTTP {status}  error={bf.get('error', {}).get('code') if bf else None}")
    print(f"       message={bf.get('error', {}).get('message') if bf else bf}")
    check("返回 409 且错误码 PATH_CHANGED",
          status == 409 and bf and bf.get("error", {}).get("code") == "PATH_CHANGED",
          detail=f"status={status} body={bf}")
    changed = (bf or {}).get("error", {}).get("details", {}).get("changed_predecessors", [])
    check("退回明细定位到被改的前题 Q03（版本 1→2）",
          len(changed) == 1 and changed[0]["question_id"] == "Q03"
          and changed[0]["snapshot_version"] == 1 and changed[0]["current_version"] == 2
          and changed[0]["snapshot_value"] == "faulty" and changed[0]["current_value"] == "normal",
          detail=json.dumps(changed, ensure_ascii=False))
    # 确认 HH-010 的 Q04 仍为空（被退回，未写入）
    status, hh = api.call("GET", "/api/households/HH-010/answers")
    q04 = [a for a in hh.get("answers", []) if a["question_id"] == "Q04"]
    check("被退回后 HH-010 的 Q04 仍无答案", q04 == [], detail=str(q04))

    # 8. HH-002 改无关题 Q10 后回填成功 ---------------------------------------
    section("8. 质检更正 HH-002 的路径外无关题 Q10（人数 s2→s3），凭据仍应可用")
    status, corr = api.call("POST", "/api/qc/correct", {
        "household_id": "HH-002", "question_id": "Q10",
        "value": "s3", "operator": "质检-李", "reason": "户籍复核",
    })
    show_request("POST", "/api/qc/correct", {"household_id": "HH-002", "question_id": "Q10", "value": "s3"})
    check("Q10 更正成功", status == 200 and corr and corr.get("changed") is True, detail=str(corr))
    check("Q10 不在任何跳题路径上，影响分析为空", corr and corr.get("affected_questions") == [],
          detail=str(corr and corr.get("affected_questions")))

    section("9. HH-002 用原凭据回填 Q04=pending —— 期望成功（无关题改动不拦截）")
    status, bf = api.call("POST", "/api/backfill",
                          {"credential": c2, "value": "pending", "investigator": "王调查员"})
    show_request("POST", "/api/backfill", {"credential": c2[:18] + "...", "value": "pending"})
    print(f"    ← HTTP {status}  ok={bf.get('ok') if bf else None}  "
          f"answer={bf.get('answer', {}).get('value') if bf else None}")
    check("回填返回 200 ok=true", status == 200 and bf and bf.get("ok") is True, detail=f"status={status} body={bf}")
    check("写入答案为 Q04=pending，来源 backfill，版本 1",
          bf and bf.get("answer", {}).get("question_id") == "Q04"
          and bf["answer"].get("value") == "pending"
          and bf["answer"].get("source") == "backfill", detail=str(bf and bf.get("answer")))
    check("凭据状态核销为 filled", bf and bf.get("ticket", {}).get("status") == "filled",
          detail=str(bf and bf.get("ticket")))

    # 10. 重复回填 -> ALREADY_FILLED ------------------------------------------
    section("10. 同一凭据再次回填 Q04=reported —— 期望 409 ALREADY_FILLED")
    status, bf2 = api.call("POST", "/api/backfill",
                           {"credential": c2, "value": "reported"})
    show_request("POST", "/api/backfill", {"credential": c2[:18] + "...", "value": "reported"})
    print(f"    ← HTTP {status}  error={bf2.get('error', {}).get('code') if bf2 else None}")
    check("重复回填被拒：409 ALREADY_FILLED",
          status == 409 and bf2 and bf2.get("error", {}).get("code") == "ALREADY_FILLED",
          detail=f"status={status} body={bf2}")
    status, tk = api.call("GET", f"/api/followups/tickets/{c2}")
    check("成功凭据仍保持 filled 状态（重复尝试不覆盖核销结果）",
          status == 200 and tk.get("ticket", {}).get("status") == "filled", detail=str(tk))

    # 11. 重新领 Q04：0 户 ---------------------------------------------------
    section("11. 更正+回填后重新领 Q04 名单 —— 期望 0 户")
    status, claim2 = api.call("POST", "/api/followups/claim",
                              {"question_id": "Q04", "investigator": "王调查员"})
    show_request("POST", "/api/followups/claim", {"question_id": "Q04"})
    check("Q04 新名单 item_count=0", status == 200 and claim2 and claim2.get("item_count") == 0,
          detail=str(claim2))

    # 12. Q06 / Q08 / Q11 全流程 ---------------------------------------------
    section("12. 其余待补题：领单 →（Q08 先验非法选项 422）→ 合法回填")
    status, c6 = api.call("POST", "/api/followups/claim", {"question_id": "Q06", "investigator": "赵调查员"})
    c6_cred = next((i["credential"] for i in c6.get("items", []) if i["household_id"] == "HH-006"), None)
    check("Q06 领到 HH-006 凭据", status == 200 and c6_cred, detail=str(c6))
    status, bf6 = api.call("POST", "/api/backfill", {"credential": c6_cred, "value": "done"})
    check("Q06 回填 done 成功", status == 200 and bf6 and bf6.get("ok") is True, detail=f"{status} {bf6}")

    status, c8 = api.call("POST", "/api/followups/claim", {"question_id": "Q08", "investigator": "赵调查员"})
    c8_cred = next((i["credential"] for i in c8.get("items", []) if i["household_id"] == "HH-008"), None)
    check("Q08 领到 HH-008 凭据", bool(c8_cred), detail=str(c8))
    status, bad = api.call("POST", "/api/backfill", {"credential": c8_cred, "value": "not_an_option"})
    show_request("POST", "/api/backfill", {"credential": "<Q08>", "value": "not_an_option"})
    check("非法选项被拒：422 OPTION_INVALID 且凭据仍 open",
          status == 422 and bad and bad.get("error", {}).get("code") == "OPTION_INVALID",
          detail=f"status={status} body={bad}")
    status, tk8 = api.call("GET", f"/api/followups/tickets/{c8_cred}")
    check("422 未核销凭据，状态仍为 open", tk8.get("ticket", {}).get("status") == "open", detail=str(tk8))
    status, bf8 = api.call("POST", "/api/backfill", {"credential": c8_cred, "value": "gt8"})
    check("Q08 改用合法选项 gt8 回填成功", status == 200 and bf8 and bf8.get("ok") is True,
          detail=f"{status} {bf8}")

    status, c11 = api.call("POST", "/api/followups/claim", {"question_id": "Q11", "investigator": "钱调查员"})
    c11_cred = next((i["credential"] for i in c11.get("items", []) if i["household_id"] == "HH-009"), None)
    snap11 = next((i.get("path_snapshot") for i in c11.get("items", []) if i["household_id"] == "HH-009"), None)
    check("Q11（无条件题）凭据快照路径为空", c11_cred and snap11 == [], detail=str(snap11))
    status, bf11 = api.call("POST", "/api/backfill", {"credential": c11_cred, "value": "yes"})
    check("Q11 回填 yes 成功（无路径前题也可回填）", status == 200 and bf11 and bf11.get("ok") is True,
          detail=f"{status} {bf11}")

    # 13. 无效凭据 + 审计 + 统计 ----------------------------------------------
    section("13. 异常凭据、审计留痕与最终统计")
    status, badcred = api.call("POST", "/api/backfill",
                               {"credential": "bf_does_not_exist_xxxxxxxxxxxxxxxx", "value": "yes"})
    check("不存在的凭据返回 404 CREDENTIAL_INVALID",
          status == 404 and badcred.get("error", {}).get("code") == "CREDENTIAL_INVALID",
          detail=f"{status} {badcred}")

    status, aud = api.call("GET", "/api/audit?household_id=HH-010&question_id=Q03")
    events = aud.get("audit", []) if aud else []
    check("审计含 HH-010/Q03 的 qc_correction 事件（faulty→normal）",
          any(e["source"] == "qc_correction" and e["old_value"] == "faulty"
              and e["new_value"] == "normal" and e["operator"] == "质检-李" for e in events),
          detail=json.dumps(events, ensure_ascii=False)[:500])
    status, aud2 = api.call("GET", "/api/audit?household_id=HH-002&question_id=Q04")
    check("审计含 HH-002/Q04 的 backfill 事件（pending）",
          any(e["source"] == "backfill" and e["new_value"] == "pending" for e in aud2.get("audit", [])),
          detail=str(aud2)[:300])

    status, stats = api.call("GET", "/api/stats")
    s = stats.get("stats", {}) if stats else {}
    print(f"    最终统计：{json.dumps(s, ensure_ascii=False)}")
    tbs = s.get("tickets_by_status", {})
    check("凭据状态：filled=4（Q04-HH002/Q06/Q08/Q11），rejected=1（HH-010 路径变更）",
          tbs.get("filled") == 4 and tbs.get("rejected") == 1, detail=str(tbs))
    check("答案来源含 import/qc_correction/backfill 三类",
          {"import", "qc_correction", "backfill"} <= set(s.get("answer_sources", {})),
          detail=str(s.get("answer_sources")))

    # 汇总 -------------------------------------------------------------------
    section("试跑结果汇总")
    print(f"  通过断言：{PASS_COUNT}")
    print(f"  失败断言：{FAIL_COUNT}")
    if FAILURES:
        print("\n失败明细：")
        for name, detail in FAILURES:
            print(f"  - {name}\n    {detail}")
        print("\n结论：❌ 试跑未通过")
        return 1
    print("\n结论：✅ 领单、质检更正、按新答案出名单、三类回填校验全部符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
