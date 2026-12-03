#!/usr/bin/env python3
"""供暖调查收尾 · 按题开批/结批 —— 端到端试跑脚本（仅用 Python 标准库）。

对已启动的 API 演练统计员收尾全过程（默认先重置演示库，可重复执行）：
  0. 健康检查 / 重置演示库
  1. 先领 Q04 取得种子户 HH-002 的回填凭据
  2. 经导入接口补两户路径全命中的漏答户 HH-020（全程不动）/ HH-021（先补后退）
  3. 再次领 Q04 取得 HH-021 凭据
  4. 按题开批 Q04：锁定 4 户队列、整条跳题路径、流水起点
  5. 期间业务照常：前题更正 HH-010/Q03（faulty->normal，退出范围）；
     HH-002 凭据补齐 Q04；HH-021 先补齐 Q04，再更正其前题 Q03（最终退出）
  6. 结批：逐笔回放 -> 三分类 1/1/2，逐户核对末笔流水号与来源
  7. 凭批号查询 / 再次结批 -> 同一原报告（幂等）
  8. 结批后继续更正（含把 HH-010 改回），再次结批报告不变（不可变）
  9. Q11 无条件题开批/结批（空路径边）；异常批号 404

用法：
  python3 scripts/closing_trial.py                      # 默认 http://127.0.0.1:8000，先重置
  API_BASE=http://host:8000 python3 scripts/closing_trial.py --no-reset
  python3 scripts/closing_trial.py --base http://localhost:8000
退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass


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
    print(f"\n{'=' * 80}\n{title}\n{'=' * 80}")


def show_request(method: str, path: str, body: dict | None = None) -> None:
    line = f"  → {method} {path}"
    if body is not None:
        compact = json.dumps(body, ensure_ascii=False)
        if len(compact) > 200:
            compact = compact[:197] + "..."
        line += f"  body={compact}"
    print(line)


def main() -> int:
    parser = argparse.ArgumentParser(description="供暖收尾开批/结批端到端试跑")
    parser.add_argument("--base", default=os.environ.get("API_BASE", "http://127.0.0.1:8000"))
    parser.add_argument("--no-reset", action="store_true", help="不调用 /api/admin/reset-demo")
    args = parser.parse_args()

    api = ApiClient(args.base)
    print(f"供暖调查收尾 · 开批/结批试跑，目标：{args.base}")

    # 0. 健康检查 + 重置 -------------------------------------------------------
    section("0. 健康检查 / 重置演示库")
    status, health = api.call("GET", "/health")
    check("GET /health 200 status=ok", status == 200 and health and health.get("status") == "ok",
          f"status={status}")
    if not args.no_reset:
        status, reset = api.call("POST", "/api/admin/reset-demo")
        show_request("POST", "/api/admin/reset-demo")
        check("重置为 11 题/7 规则/10 户/53 答案",
              status == 200 and reset and reset.get("questions") == 11
              and reset.get("rules") == 7 and reset.get("households") == 10
              and reset.get("answers") == 53, f"status={status} body={reset}")

    # 1. 第一次领 Q04：取 HH-002 凭据（此时名单仅种子两户） --------------------
    section("1. 领 Q04（第一次），取得种子户 HH-002 回填凭据")
    status, claim1 = api.call("POST", "/api/followups/claim",
                              {"question_id": "Q04", "investigator": "王调查员"})
    show_request("POST", "/api/followups/claim", {"question_id": "Q04", "investigator": "王调查员"})
    check("领单 200 且 2 项", status == 200 and claim1 and claim1.get("item_count") == 2,
          f"{status} {claim1}")
    cred1 = {i["household_id"]: i["credential"] for i in claim1.get("items", [])}
    c2 = cred1.get("HH-002")
    check("HH-002/HH-010 均取得 bf_ 凭据", bool(c2 and c2.startswith("bf_") and cred1.get("HH-010")),
          str(cred1))

    # 2. 导入两户路径全命中的 Q04 漏答户 --------------------------------------
    section("2. 导入收尾剧本新户 HH-020（全程不动）/ HH-021（先补齐后退出）")
    extra = {
        "households": [
            {"id": "HH-020", "anon_label": "匿名户-020"},
            {"id": "HH-021", "anon_label": "匿名户-021"},
        ],
        "answers": [
            {"household_id": hh, "question_id": q, "value": v}
            for hh in ("HH-020", "HH-021")
            for q, v in (("Q01", "central"), ("Q02", "meter"), ("Q03", "faulty"))
        ],
    }
    status, imp = api.call("POST", "/api/admin/import/responses", extra)
    show_request("POST", "/api/admin/import/responses",
                 {"households": ["HH-020", "HH-021"], "answers": "<6 条路径答案>"})
    check("导入 2 户 6 条答案全部 inserted",
          status == 200 and imp and imp.get("import", {}).get("answers_inserted") == 6,
          f"status={status} body={imp}")

    # 3. 第二次领 Q04：四户名单，取 HH-021 凭据 -------------------------------
    section("3. 再次领 Q04（此时名单 4 户），取得 HH-021 凭据")
    status, claim2 = api.call("POST", "/api/followups/claim",
                              {"question_id": "Q04", "investigator": "王调查员"})
    items2 = {i["household_id"]: i["credential"] for i in claim2.get("items", [])} if claim2 else {}
    c21 = items2.get("HH-021")
    check("第二次领单恰为 HH-002/HH-010/HH-020/HH-021",
          status == 200 and set(items2) == {"HH-002", "HH-010", "HH-020", "HH-021"},
          str(sorted(items2)))
    check("HH-021 取得凭据", bool(c21 and c21.startswith("bf_")), str(c21))

    # 4. 开批 ----------------------------------------------------------------
    section("4. 按题开批 Q04：锁定队列 / 整条跳题路径 / 流水起点")
    status, opened = api.call("POST", "/api/closing/batches/open",
                              {"question_id": "Q04", "operator": "统计员-赵",
                               "note": "2026 供暖季收尾第一批"})
    show_request("POST", "/api/closing/batches/open",
                 {"question_id": "Q04", "operator": "统计员-赵", "note": "..."})
    check("开批 200", status == 200 and opened and opened.get("ok") is True, f"{status} {opened}")
    batch = opened.get("batch", {}) if opened else {}
    lock = opened.get("lock", {}) if opened else {}
    bno = batch.get("batch_no")
    start = batch.get("audit_start_seq")
    print(f"    批号={bno}  队列={batch.get('cohort_count')} 户  流水起点={start}")
    check("批号为 CB- 前缀且状态 open", isinstance(bno, str) and bno.startswith("CB-")
          and batch.get("status") == "open", str(batch))
    check("锁定队列 4 户且按户号排序",
          [c["household_id"] for c in lock.get("cohort", [])]
          == ["HH-002", "HH-010", "HH-020", "HH-021"], str(lock.get("cohort")))
    check("锁定整条路径 [Q04,Q03,Q02,Q01] 与前题链 [Q03,Q02,Q01]",
          lock.get("path_question_ids") == ["Q04", "Q03", "Q02", "Q01"]
          and lock.get("predecessor_chain") == ["Q03", "Q02", "Q01"],
          json.dumps(lock.get("path_question_ids"), ensure_ascii=False))
    check("锁定触发边 faulty/meter/central",
          [(e["target_question_id"], e["trigger_option"]) for e in lock.get("locked_edges", [])]
          == [("Q04", "faulty"), ("Q03", "meter"), ("Q02", "central")],
          json.dumps(lock.get("locked_edges"), ensure_ascii=False))
    if not args.no_reset:
        check("流水起点=59（53 种子 + 6 新户导入流水）", start == 59, f"start={start}")

    # 5. 开批窗口内：前题更正 + 回填（报告生成期间业务不中断） ------------------
    section("5. 开批后、结批前：前题更正与漏答回填照常进行")
    status, corr10 = api.call("POST", "/api/qc/correct", {
        "household_id": "HH-010", "question_id": "Q03", "value": "normal",
        "operator": "质检-李", "reason": "收尾复核：热量表已恢复正常"})
    show_request("POST", "/api/qc/correct",
                 {"household_id": "HH-010", "question_id": "Q03", "value": "normal"})
    a10 = (corr10 or {}).get("audit", {}).get("audit_id")
    impact = {a["question_id"]: a for a in (corr10 or {}).get("affected_questions", [])}
    check("HH-010/Q03 更正成功版本 2，流水号已返回",
          status == 200 and corr10 and corr10.get("changed") is True
          and corr10["answer"]["version"] == 2 and isinstance(a10, int), str(corr10)[:300])
    check("影响分析：Q04 由该答变不该答（前题更正退出范围）",
          impact.get("Q04", {}).get("was_due_before_correction") is True
          and impact["Q04"].get("is_due_after_correction") is False,
          json.dumps(impact.get("Q04"), ensure_ascii=False))

    status, bf2 = api.call("POST", "/api/backfill",
                            {"credential": c2, "value": "pending", "investigator": "王调查员"})
    show_request("POST", "/api/backfill", {"credential": c2[:18] + "...", "value": "pending"})
    a2 = (bf2 or {}).get("audit_id")
    check("HH-002 凭据回填 Q04=pending 成功（补齐漏答）",
          status == 200 and bf2 and bf2.get("ok") is True
          and bf2.get("answer", {}).get("source") == "backfill" and isinstance(a2, int),
          f"{status} {bf2}")

    status, bf21 = api.call("POST", "/api/backfill",
                             {"credential": c21, "value": "reported", "investigator": "王调查员"})
    a21 = (bf21 or {}).get("audit_id")
    check("HH-021 先补齐 Q04=reported 成功",
          status == 200 and bf21 and bf21.get("ok") is True and isinstance(a21, int),
          f"{status} {bf21}")

    status, corr21 = api.call("POST", "/api/qc/correct", {
        "household_id": "HH-021", "question_id": "Q03", "value": "normal",
        "operator": "质检-李", "reason": "收尾复核：表状态更正"})
    a21c = (corr21 or {}).get("audit", {}).get("audit_id")
    check("HH-021/Q03 随后更正 faulty->normal（最终退出应答范围）",
          status == 200 and corr21 and corr21.get("changed") is True
          and isinstance(a21c, int), str(corr21)[:200])
    check("四笔窗口流水号均严格大于开批起点",
          all(isinstance(s, int) and s > start for s in (a10, a2, a21, a21c)),
          f"start={start} seqs=({a10},{a2},{a21},{a21c})")

    # 6. 结批 ----------------------------------------------------------------
    section(f"6. 结批 {bno}：沿锁定路径逐笔回放，输出三分类报告")
    show_request("POST", f"/api/closing/batches/{bno}/close")
    status, closed = api.call("POST", f"/api/closing/batches/{bno}/close")
    check("结批 200 且首次生成 reused=false",
          status == 200 and closed and closed.get("ok") is True and closed.get("reused") is False,
          f"status={status} body={closed}")
    rep = (closed or {}).get("report", {})
    counts = rep.get("counts", {})
    print(f"    分类计数：{json.dumps(counts, ensure_ascii=False)}")
    check("三分类户数 = 该答未答 1 / 该答且已答 1 / 不再应答 2（合计 4）",
          counts == {"total": 4, "due_unanswered": 1, "due_answered": 1, "not_responding": 2},
          json.dumps(counts, ensure_ascii=False))
    check("回放流水笔数=4，取数高水位=最后一笔流水",
          rep.get("audit_events_replayed") == 4 and rep.get("audit_high_watermark_seq") == a21c,
          f"events={rep.get('audit_events_replayed')} hw={rep.get('audit_high_watermark_seq')}")

    rows = {h["household_id"]: h for h in rep.get("households", [])}
    check("报告恰含 4 户且按户号排序", list(rows) == ["HH-002", "HH-010", "HH-020", "HH-021"],
          str(list(rows)))

    h2 = rows.get("HH-002", {})
    check("HH-002=该答且已答；末笔流水 %s/backfill" % a2,
          h2.get("category") == "due_answered" and h2.get("last_transition_seq") == a2
          and h2.get("last_transition_source") == "backfill", json.dumps(h2, ensure_ascii=False)[:300])

    h10 = rows.get("HH-010", {})
    check("HH-010=按规则不再应答；末笔流水 %s/qc_correction" % a10,
          h10.get("category") == "not_responding" and h10.get("due_at_close_replay") is False
          and h10.get("last_transition_seq") == a10
          and h10.get("last_transition_source") == "qc_correction",
          json.dumps(h10, ensure_ascii=False)[:300])

    h20 = rows.get("HH-020", {})
    check("HH-020=该答未答；状态没变过，流水号/来源留空(null)",
          h20.get("category") == "due_unanswered" and h20.get("last_transition_seq") is None
          and h20.get("last_transition_source") is None
          and h20.get("transition_trail") == [], json.dumps(h20, ensure_ascii=False)[:300])

    h21 = rows.get("HH-021", {})
    check("HH-021=按规则不再应答（虽已补齐）；末笔为最后一次 Q03 更正 %s/qc_correction" % a21c,
          h21.get("category") == "not_responding"
          and h21.get("target_answer_value") == "reported"
          and h21.get("last_transition_seq") == a21c
          and h21.get("last_transition_source") == "qc_correction"
          and [t.get("seq") for t in h21.get("transition_trail", [])] == [a21, a21c],
          json.dumps(h21, ensure_ascii=False)[:400])

    sha1 = (closed.get("batch") or {}).get("report_sha256")
    check("报告已冻结并记录 SHA256（64 位）", isinstance(sha1, str) and len(sha1) == 64, str(sha1))

    # 统计员复查表（终端打印）
    print("\n    ┌─ 结批复查表（批号 %s）" % bno)
    print("    │ 户号     分类                 末笔流水号   来源")
    for h in rep.get("households", []):
        print(f"    │ {h['household_id']:<8} {h['category_label']:<16} "
              f"{str(h['last_transition_seq']):<10} {h['last_transition_source'] or '—'}")
    print("    └" + "─" * 70)

    # 7. 凭批号查询 + 再次结批 -> 原报告 ---------------------------------------
    section("7. 凭批号查询 / 再次结批：返回同一份原报告")
    status, got = api.call("GET", f"/api/closing/batches/{bno}")
    show_request("GET", f"/api/closing/batches/{bno}")
    check("GET 批号 200 且 status=closed",
          status == 200 and got and got.get("batch", {}).get("status") == "closed", f"{status}")
    check("GET 返回的报告与结批响应完全一致", got and got.get("report") == rep, "报告不一致")
    check("GET 同时返回开批锁定物", got and got.get("lock", {}).get("question_id") == "Q04",
          "lock 缺失")

    status, again = api.call("POST", f"/api/closing/batches/{bno}/close")
    check("再次结批 200 reused=true", status == 200 and again and again.get("reused") is True,
          f"{status} {again}")
    check("再次结批报告与首次逐字段一致、SHA 不变",
          again.get("report") == rep and again.get("batch", {}).get("report_sha256") == sha1,
          "幂等报告不一致")

    # 8. 结批后继续更正 -> 报告仍不变 -----------------------------------------
    section("8. 结批后继续更正/回填（含把 HH-010 前题改回），原报告保持不变")
    api.call("POST", "/api/qc/correct",
             {"household_id": "HH-002", "question_id": "Q10", "value": "s3", "operator": "质检-王"})
    status, revert = api.call("POST", "/api/qc/correct",
                              {"household_id": "HH-010", "question_id": "Q03", "value": "faulty",
                               "operator": "质检-王", "reason": "结批后复核改回"})
    check("结批后更正仍正常受理（版本继续递增）",
          status == 200 and revert and revert.get("answer", {}).get("version") == 3, str(revert)[:200])
    status, after = api.call("POST", f"/api/closing/batches/{bno}/close")
    check("结批后再次结批仍返回冻结原报告（reused=true，内容/SHA 不变）",
          after and after.get("reused") is True and after.get("report") == rep
          and after.get("batch", {}).get("report_sha256") == sha1,
          "报告被后续变更污染")
    status, lst = api.call("GET", "/api/closing/batches?question_id=Q04")
    check("批次列表可按题过滤且包含本批、计数正确",
          status == 200 and lst and any(b["batch_no"] == bno for b in lst.get("batches", []))
          and all(b["question_id"] == "Q04" for b in lst.get("batches", [])), str(lst)[:300])

    # 9. 无条件题 Q11 + 异常批号 ----------------------------------------------
    section("9. 无条件题 Q11 开批/结批（空路径边）与异常批号")
    # 注：HH-020/HH-021 只导入了 Q01-Q03，而 Q11 无条件恒该答，故 Q11 队列含
    # 种子漏答户 HH-009 与这两户，共 3 户；本批开批后无 Q11 相关流水。
    status, op11 = api.call("POST", "/api/closing/batches/open", {"question_id": "Q11", "operator": "统计员-赵"})
    b11 = (op11 or {}).get("batch", {}).get("batch_no")
    check("Q11 开批 200，队列=HH-009/HH-020/HH-021，路径边为空",
          status == 200
          and [c["household_id"] for c in (op11 or {}).get("lock", {}).get("cohort", [])]
          == ["HH-009", "HH-020", "HH-021"]
          and (op11 or {}).get("lock", {}).get("locked_edges") == []
          and (op11 or {}).get("lock", {}).get("path_question_ids") == ["Q11"], str(op11)[:300])
    status, cl11 = api.call("POST", f"/api/closing/batches/{b11}/close")
    q11_rep = (cl11 or {}).get("report", {})
    check("Q11 结批：3 户均该答未答、两项留空",
          status == 200 and q11_rep.get("counts")
          == {"total": 3, "due_unanswered": 3, "due_answered": 0, "not_responding": 0}
          and all(h["last_transition_seq"] is None and h["last_transition_source"] is None
                  for h in q11_rep.get("households", [])),
          str(cl11)[:300])

    status, bad = api.call("GET", "/api/closing/batches/CB-does-not-exist")
    check("查询不存在批号 -> 404 CLOSING_BATCH_NOT_FOUND",
          status == 404 and bad and bad.get("error", {}).get("code") == "CLOSING_BATCH_NOT_FOUND",
          f"status={status} {bad}")
    status, badc = api.call("POST", "/api/closing/batches/CB-does-not-exist/close")
    check("结批不存在批号 -> 404 CLOSING_BATCH_NOT_FOUND",
          status == 404 and badc and badc.get("error", {}).get("code") == "CLOSING_BATCH_NOT_FOUND",
          f"status={status} {badc}")
    status, badq = api.call("POST", "/api/closing/batches/open", {"question_id": "Q99"})
    check("对不存在题目开批 -> 404 QUESTION_NOT_FOUND",
          status == 404 and badq and badq.get("error", {}).get("code") == "QUESTION_NOT_FOUND",
          f"status={status} {badq}")

    # 汇总 -------------------------------------------------------------------
    section("收尾试跑结果汇总")
    print(f"  通过断言：{PASS_COUNT}")
    print(f"  失败断言：{FAIL_COUNT}")
    if FAILURES:
        print("\n失败明细：")
        for name, detail in FAILURES:
            print(f"  - {name}\n    {detail}")
        print("\n结论：❌ 开批/结批试跑未通过")
        return 1
    print("\n结论：✅ 开批锁定、期间更正回填、逐笔回放三分类、流水号/来源、")
    print("       幂等复查与不可变报告全部符合题面要求")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
