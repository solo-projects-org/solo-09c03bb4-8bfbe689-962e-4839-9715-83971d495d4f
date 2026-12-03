#!/usr/bin/env python3
"""交付前自测：在临时 SQLite 上用 FastAPI TestClient 完整演练
『导入 -> 领单 -> 质检更正 -> 按新答案出名单 -> 凭据回填（三类结局）』，
以及收尾『按题开批 -> 期间更正/回填 -> 逐笔回放结批三分类 -> 幂等复查 /
失败重试 / 换规则与改答案后报告不变』，并对跳题判定做单元级断言。
不依赖网络与 Docker。

运行：
    /workspace/.venv/bin/python scripts/selftest.py
    （或 python3 scripts/selftest.py，需已安装 fastapi/sqlalchemy/httpx）
退出码 0 表示全部通过。
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在导入 app.config 之前指定独立临时库，避免污染开发库
_TMP = tempfile.mkdtemp(prefix="heating-selftest-")
os.environ["HEATING_DB_PATH"] = str(Path(_TMP) / "selftest.db")
os.environ["AUTO_SEED"] = "0"
os.environ["ALLOW_RESET"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app import seed  # noqa: E402
from app.database import SessionLocal, init_db  # noqa: E402
from app.domain import is_due, predecessor_chain, rules_map  # noqa: E402
from app.main import app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def section(t: str) -> None:
    print(f"\n--- {t} ---")


def main() -> int:
    init_db()
    db = SessionLocal()
    seeded = seed.seed_from_data_dir(db)
    db.close()
    print(f"临时库：{os.environ['HEATING_DB_PATH']}")
    print(f"种子数据：{seeded['import_result']}")

    client = TestClient(app)

    # ------------------------------------------------------------------ #
    # A. 纯领域：跳题路径与该答判定
    # ------------------------------------------------------------------ #
    section("A. 跳题规则领域判定")
    db = SessionLocal()
    rules = rules_map(db)
    check("规则数=7 且每个目标唯一", len(rules) == 7, str(len(rules)))
    check("Q04 路径链 [Q03,Q02,Q01]", predecessor_chain(rules, "Q04") == ["Q03", "Q02", "Q01"])
    check("Q06 路径链 [Q05,Q01]", predecessor_chain(rules, "Q06") == ["Q05", "Q01"])
    check("Q11 无条件（空链）", predecessor_chain(rules, "Q11") == [])

    def amap(hh: str) -> dict[str, str]:
        from app.services import _answers_map

        return _answers_map(db, hh)

    check("HH-002 Q04 该答（central/meter/faulty）", is_due("Q04", amap("HH-002"), rules) is True)
    check("HH-003 Q04 该答且已答 not_reported",
          is_due("Q04", amap("HH-003"), rules) is True and amap("HH-003").get("Q04") == "not_reported")
    check("HH-004 Q04 不该答（Q03=normal 未命中 faulty）", is_due("Q04", amap("HH-004"), rules) is False)
    check("HH-005 Q03 不该答（Q02=unknown 未命中 meter）", is_due("Q03", amap("HH-005"), rules) is False)
    check("HH-007 Q06 不该答（Q05=stove 未命中 wall_hung）", is_due("Q06", amap("HH-007"), rules) is False)
    check("HH-009 Q11 无条件恒该答", is_due("Q11", amap("HH-009"), rules) is True)
    # 若 HH-010 的 Q03 被改成 normal，Q04 立即不该答
    changed = dict(amap("HH-010"))
    changed["Q03"] = "normal"
    check("模拟 QC 把 HH-010 Q03 改 normal 后 Q04 不再该答", is_due("Q04", changed, rules) is False)
    db.close()

    # ------------------------------------------------------------------ #
    # B. HTTP：导入校验类错误
    # ------------------------------------------------------------------ #
    section("B. 导入接口的规则校验")
    r = client.post("/api/admin/import/rules", json={
        "questions": [{"id": "QX", "title": "X", "options": [{"value": "a", "label": "A"}]}],
        "rules": [{"target_question_id": "QY", "predecessor_question_id": "QX", "trigger_option": "a"}],
    })
    check("规则目标题不存在 -> 422 QUESTION_NOT_FOUND",
          r.status_code == 422 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND", r.text)

    r = client.post("/api/admin/import/rules", json={
        "questions": [
            {"id": "QA", "title": "A", "order_index": 1,
             "options": [{"value": "yes", "label": "是"}]},
            {"id": "QB", "title": "B", "order_index": 2, "options": []},
        ],
        "rules": [{"target_question_id": "QB", "predecessor_question_id": "QA", "trigger_option": "no"}],
    })
    check("触发选项不在前题选项内 -> 422 TRIGGER_OPTION_INVALID",
          r.status_code == 422 and r.json()["error"]["code"] == "TRIGGER_OPTION_INVALID", r.text)

    r = client.post("/api/admin/import/rules", json={
        "questions": [
            {"id": "QA", "title": "A", "order_index": 2, "options": []},
            {"id": "QB", "title": "B", "order_index": 1, "options": []},
        ],
        "rules": [{"target_question_id": "QB", "predecessor_question_id": "QA", "trigger_option": "x"}],
    })
    check("前题不比目标题早 -> 422 RULE_ORDER_INVALID",
          r.status_code == 422 and r.json()["error"]["code"] == "RULE_ORDER_INVALID", r.text)

    r = client.post("/api/admin/import/rules", json={
        "questions": [{"id": "QA", "title": "A", "options": []}],
        "rules": [{"target_question_id": "QA", "predecessor_question_id": "QA", "trigger_option": "x"}],
    })
    check("自引用规则 -> 422 RULE_SELF_REFERENCE",
          r.status_code == 422 and r.json()["error"]["code"] == "RULE_SELF_REFERENCE", r.text)
    # 注意：上面三次失败的导入不应破坏 7 条样例规则（最后一次整体替换在校验之后）
    r = client.get("/api/skip-rules")
    check("失败导入未污染原有 7 条规则", r.json()["count"] == 7, r.text[:200])

    # ------------------------------------------------------------------ #
    # C. 领单
    # ------------------------------------------------------------------ #
    section("C. 按题领单")
    r = client.get("/api/followups/Q04/pending")
    j = r.json()
    check("Q04 pending=HH-002/HH-010",
          r.status_code == 200 and j["pending_count"] == 2
          and {p["household_id"] for p in j["pending"]} == {"HH-002", "HH-010"}, r.text)

    r = client.post("/api/followups/claim", json={"question_id": "Q04", "investigator": "自测员"})
    claim = r.json()
    check("claim Q04 200 且 2 项", r.status_code == 200 and claim["item_count"] == 2, r.text)
    cred = {it["household_id"]: it["credential"] for it in claim["items"]}
    c2, c10 = cred["HH-002"], cred["HH-010"]
    check("凭据为 bf_ 随机串", c2.startswith("bf_") and c10.startswith("bf_") and c2 != c10)

    r = client.post("/api/followups/claim", json={"question_id": "Q99"})
    check("不存在题目领单 -> 404", r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND", r.text)

    # ------------------------------------------------------------------ #
    # D. 质检更正 + 名单重算
    # ------------------------------------------------------------------ #
    section("D. 质检更正与名单重算")
    r = client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03",
        "value": "normal", "operator": "质检自测", "reason": "自测更正",
    })
    corr = r.json()
    check("HH-010 Q03 更正 200，版本=2",
          r.status_code == 200 and corr["changed"] is True and corr["answer"]["version"] == 2, r.text)
    q04_impact = [a for a in corr["affected_questions"] if a["question_id"] == "Q04"][0]
    check("影响分析：Q04 由该答变不该答",
          q04_impact["was_due_before_correction"] is True
          and q04_impact["is_due_after_correction"] is False, str(q04_impact))

    r = client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03", "value": "normal", "operator": "质检自测",
    })
    check("同值更正幂等：changed=false 且版本不增",
          r.status_code == 200 and r.json()["changed"] is False
          and r.json()["answer"]["version"] == 2, r.text)

    r = client.get("/api/followups/Q04/pending")
    check("更正后 Q04 名单仅 HH-002",
          [p["household_id"] for p in r.json()["pending"]] == ["HH-002"], r.text)

    r = client.post("/api/qc/correct", json={
        "household_id": "HH-002", "question_id": "Q10", "value": "s3",
    })
    check("路径外 Q10 更正无受影响题", r.json()["affected_questions"] == [], r.text)

    # 非法更正选项
    r = client.post("/api/qc/correct", json={
        "household_id": "HH-002", "question_id": "Q10", "value": "zzz",
    })
    check("质检更正非法选项 -> 422", r.status_code == 422 and r.json()["error"]["code"] == "OPTION_INVALID", r.text)

    # ------------------------------------------------------------------ #
    # E. 回填三结局
    # ------------------------------------------------------------------ #
    section("E. 凭据回填校验")
    r = client.post("/api/backfill", json={"credential": c10, "value": "reported"})
    check("HH-010 旧凭据 -> 409 PATH_CHANGED",
          r.status_code == 409 and r.json()["error"]["code"] == "PATH_CHANGED", r.text)
    chg = r.json()["error"]["details"]["changed_predecessors"]
    check("变更明细含 Q03 v1->v2",
          len(chg) == 1 and chg[0]["question_id"] == "Q03"
          and chg[0]["snapshot_version"] == 1 and chg[0]["current_version"] == 2, str(chg))

    r = client.post("/api/backfill", json={"credential": c2, "value": "pending"})
    check("HH-002 无关题改动后回填成功",
          r.status_code == 200 and r.json()["ok"] is True
          and r.json()["answer"]["source"] == "backfill", r.text)

    r = client.post("/api/backfill", json={"credential": c2, "value": "reported"})
    check("重复回填 -> 409 ALREADY_FILLED",
          r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_FILLED", r.text)

    r = client.post("/api/backfill", json={"credential": "bf_not_exist_0000000000000000", "value": "yes"})
    check("假凭据 -> 404 CREDENTIAL_INVALID",
          r.status_code == 404 and r.json()["error"]["code"] == "CREDENTIAL_INVALID", r.text)

    # Q08：非法值不核销，合法值成功
    r = client.post("/api/followups/claim", json={"question_id": "Q08"})
    c8 = r.json()["items"][0]["credential"]
    r = client.post("/api/backfill", json={"credential": c8, "value": "nope"})
    check("Q08 非法选项 -> 422", r.status_code == 422 and r.json()["error"]["code"] == "OPTION_INVALID", r.text)
    r = client.get(f"/api/followups/tickets/{c8}")
    check("422 后凭据仍 open", r.json()["ticket"]["status"] == "open", r.text)
    r = client.post("/api/backfill", json={"credential": c8, "value": "gt8"})
    check("Q08 合法回填成功", r.status_code == 200 and r.json()["ok"] is True, r.text)

    # 无条件题 Q11
    r = client.post("/api/followups/claim", json={"question_id": "Q11"})
    c11 = next(i["credential"] for i in r.json()["items"] if i["household_id"] == "HH-009")
    r = client.post("/api/backfill", json={"credential": c11, "value": "yes"})
    check("Q11 无条件题回填成功", r.status_code == 200 and r.json()["ok"] is True, r.text)

    # ------------------------------------------------------------------ #
    # F. 持久化 / 审计 / 统计
    # ------------------------------------------------------------------ #
    section("F. 落库与审计")
    r = client.get("/api/households/HH-002/answers")
    vals = {a["question_id"]: a for a in r.json()["answers"]}
    check("HH-002 Q04 已落库=pending/backfill",
          vals.get("Q04", {}).get("value") == "pending" and vals["Q04"]["source"] == "backfill", r.text)
    check("HH-002 Q10 已被质检更正为 s3", vals.get("Q10", {}).get("value") == "s3"
          and vals["Q10"]["source"] == "qc_correction", r.text)

    r = client.get("/api/audit?household_id=HH-010")
    sources = [(e["question_id"], e["source"], e["old_value"], e["new_value"]) for e in r.json()["audit"]]
    check("审计链包含 HH-010 Q03 导入 + 质检更正",
          ("Q03", "import", None, "faulty") in sources
          and ("Q03", "qc_correction", "faulty", "normal") in sources, str(sources))

    r = client.get("/api/stats")
    st = r.json()["stats"]
    check("统计：11 题 7 规则 10 户",
          st["questions"] == 11 and st["skip_rules"] == 7 and st["households"] == 10, str(st))
    # 初始 53 条导入答案；QC 更正 2 条（HH-010/Q03、HH-002/Q10，来源变为 qc_correction）；
    # 回填新增 3 条（HH-002/Q04、HH-008/Q08、HH-009/Q11）。
    check("答案总数 56，来源分布 import=51/qc=2/backfill=3",
          st["answers"] == 56
          and st["answer_sources"].get("import") == 51
          and st["answer_sources"].get("qc_correction") == 2
          and st["answer_sources"].get("backfill") == 3,
          str(st["answer_sources"]))
    check("凭据状态 filled=3（Q04-HH002/Q08/Q11）rejected=1（HH-010 路径变更）",
          st["tickets_by_status"].get("filled") == 3
          and st["tickets_by_status"].get("rejected") == 1, str(st["tickets_by_status"]))

    # 新会话重读同一 SQLite 文件，确认持久化
    db2 = SessionLocal()
    from app import models

    n_q04 = db2.query(models.Answer).filter_by(household_id="HH-002", question_id="Q04").one()
    check("新数据库会话可读到回填结果（SQLite 持久化）", n_q04.value == "pending")
    db2.close()

    # ------------------------------------------------------------------ #
    # G. 收尾开批 / 结批：锁定 -> 期间变更 -> 逐笔回放三分类 -> 幂等/不可变/重试
    # ------------------------------------------------------------------ #
    section("G. 收尾按题开批与结批（三分类报告）")
    r = client.post("/api/admin/reset-demo")
    check("G0 重置回标准种子库", r.status_code == 200 and r.json()["answers"] == 53, r.text)

    # 领 Q04 取得 HH-002 凭据（种子两户）
    claim = client.post("/api/followups/claim", json={"question_id": "Q04", "investigator": "自测员"})
    c2 = next(i["credential"] for i in claim.json()["items"] if i["household_id"] == "HH-002")

    # 导入一户全程无变更的路径命中漏答户 HH-020（用于『该答未答 + 两项留空』）
    r = client.post("/api/admin/import/responses", json={
        "households": [{"id": "HH-020", "anon_label": "匿名户-020"}],
        "answers": [
            {"household_id": "HH-020", "question_id": "Q01", "value": "central"},
            {"household_id": "HH-020", "question_id": "Q02", "value": "meter"},
            {"household_id": "HH-020", "question_id": "Q03", "value": "faulty"},
        ],
    })
    check("G1 导入 HH-020 路径答案 3 条", r.status_code == 200
          and r.json()["import"]["answers_inserted"] == 3, r.text)

    r = client.post("/api/closing/batches/open",
                    json={"question_id": "Q04", "operator": "统计员-赵", "note": "供暖收尾第一批"})
    check("G2 开批 200 且批号 CB- 前缀", r.status_code == 200
          and r.json()["batch"]["batch_no"].startswith("CB-"), r.text)
    open_body = r.json()
    bno = open_body["batch"]["batch_no"]
    start_seq = open_body["batch"]["audit_start_seq"]
    check("G3 锁定队列=HH-002/HH-010/HH-020（3 户）",
          [c["household_id"] for c in open_body["lock"]["cohort"]] == ["HH-002", "HH-010", "HH-020"],
          str(open_body["lock"]["cohort"]))
    check("G4 锁定整条路径与触发边 [Q04:faulty,Q03:meter,Q02:central]",
          open_body["lock"]["path_question_ids"] == ["Q04", "Q03", "Q02", "Q01"]
          and [(e["target_question_id"], e["trigger_option"]) for e in open_body["lock"]["locked_edges"]]
          == [("Q04", "faulty"), ("Q03", "meter"), ("Q02", "central")],
          str(open_body["lock"]["locked_edges"]))
    check("G5 流水起点=56（53 种子+3 新户）", start_seq == 56, f"start={start_seq}")
    check("G6 不存在题目开批 -> 404 QUESTION_NOT_FOUND",
          client.post("/api/closing/batches/open", json={"question_id": "Q99"}).status_code == 404)

    # 报告生成期间继续更正与回填
    a10 = client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03", "value": "normal",
        "operator": "质检-李", "reason": "前题更正：表已恢复"}).json()["audit"]["audit_id"]
    bf2 = client.post("/api/backfill", json={"credential": c2, "value": "pending", "investigator": "王调查员"})
    check("G7 开批后 HH-002 凭据回填成功", bf2.status_code == 200 and bf2.json()["ok"] is True, bf2.text)
    a2 = bf2.json()["audit_id"]
    check("G8 窗口流水号均大于开批起点", a10 > start_seq and a2 > start_seq, f"{a10=} {a2=} {start_seq=}")

    r = client.post(f"/api/closing/batches/{bno}/close")
    check("G9 结批 200 且首次生成 reused=false", r.status_code == 200
          and r.json()["reused"] is False, r.text)
    rep = r.json()["report"]
    check("G10 三分类户数 1/1/1（未答 HH-020 / 已答 HH-002 / 退出 HH-010）",
          rep["counts"] == {"total": 3, "due_unanswered": 1, "due_answered": 1, "not_responding": 1},
          str(rep["counts"]))
    rows = {h["household_id"]: h for h in rep["households"]}
    check("G11 HH-002 该答且已答，末笔流水=回填号/来源 backfill",
          rows["HH-002"]["category"] == "due_answered"
          and rows["HH-002"]["last_transition_seq"] == a2
          and rows["HH-002"]["last_transition_source"] == "backfill",
          str(rows["HH-002"]))
    check("G12 HH-010 按规则不再应答，末笔流水=前题更正号/来源 qc_correction",
          rows["HH-010"]["category"] == "not_responding"
          and rows["HH-010"]["last_transition_seq"] == a10
          and rows["HH-010"]["last_transition_source"] == "qc_correction",
          str(rows["HH-010"]))
    check("G13 HH-020 状态没变过：流水号与来源均为 null",
          rows["HH-020"]["category"] == "due_unanswered"
          and rows["HH-020"]["last_transition_seq"] is None
          and rows["HH-020"]["last_transition_source"] is None
          and rows["HH-020"]["transition_trail"] == [],
          str(rows["HH-020"]))
    sha1 = r.json()["batch"]["report_sha256"]
    check("G14 报告 SHA256 为 64 位", bool(sha1) and len(sha1) == 64, sha1)

    # 幂等：再次结批 / 凭批号查询返回同一原报告
    r2 = client.post(f"/api/closing/batches/{bno}/close")
    check("G15 再次结批 reused=true 且报告逐字节语义一致",
          r2.status_code == 200 and r2.json()["reused"] is True and r2.json()["report"] == rep
          and r2.json()["batch"]["report_sha256"] == sha1, r2.text)
    g = client.get(f"/api/closing/batches/{bno}")
    check("G16 凭批号查询返回原报告且状态 closed",
          g.status_code == 200 and g.json()["report"] == rep
          and g.json()["batch"]["status"] == "closed", g.text[:200])

    # 结批后改答案 + 换规则，原报告不变
    client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03", "value": "faulty", "operator": "质检-王"})
    from app.seed import build_demo_bundle

    bundle = build_demo_bundle().model_dump()
    for rule in bundle["rules"]:
        if rule["target_question_id"] == "Q04":
            rule["trigger_option"] = "normal"  # 后续换规则
    client.post("/api/admin/import/bundle", json=bundle)
    r3 = client.post(f"/api/closing/batches/{bno}/close")
    check("G17 结批后改答案并换规则，再次结批仍返回原报告",
          r3.json()["reused"] is True and r3.json()["report"] == rep
          and r3.json()["batch"]["report_sha256"] == sha1, r3.text[:200])

    # 失败可重试：注入一次 build_report 异常
    import app.closing as closing_mod

    bno2 = client.post("/api/closing/batches/open", json={"question_id": "Q11"}).json()["batch"]["batch_no"]
    real_build = closing_mod.build_report
    injected = {"n": 0}

    def _flaky(db, batch):  # noqa: ANN001
        injected["n"] += 1
        if injected["n"] == 1:
            raise RuntimeError("selftest 注入结批失败")
        return real_build(db, batch)

    closing_mod.build_report = _flaky
    rf = client.post(f"/api/closing/batches/{bno2}/close")
    gf = client.get(f"/api/closing/batches/{bno2}").json()["batch"]
    check("G18 结批异常 -> 500 CLOSE_FAILED 且批次置 failed 可重试",
          rf.status_code == 500 and rf.json()["error"]["code"] == "CLOSE_FAILED"
          and gf["status"] == "failed" and gf["close_attempts"] == 1
          and "注入结批失败" in (gf["last_error"] or ""), rf.text[:200])
    closing_mod.build_report = real_build
    rr = client.post(f"/api/closing/batches/{bno2}/close")
    gr = client.get(f"/api/closing/batches/{bno2}").json()["batch"]
    # Q11 为无条件题：HH-009（种子漏答）与本节目导入的 HH-020（只有 Q01-Q03）都在队列
    q11_rows = rr.json()["report"]["households"]
    check("G19 重试结批成功（Q11 队列 HH-009/HH-020 均该答未答 = 2 户）",
          rr.status_code == 200 and rr.json()["report"]["counts"]["due_unanswered"] == 2
          and {h["household_id"] for h in q11_rows} == {"HH-009", "HH-020"}
          and all(h["last_transition_seq"] is None for h in q11_rows)
          and gr["status"] == "closed" and gr["close_attempts"] == 2, rr.text[:300])
    check("G20 不存在批号查询/结批 -> 404 CLOSING_BATCH_NOT_FOUND",
          client.get("/api/closing/batches/CB-nope").status_code == 404
          and client.post("/api/closing/batches/CB-nope/close").status_code == 404)
    lst = client.get("/api/closing/batches").json()
    check("G21 批次列表可查且含本批", lst["count"] >= 2
          and any(b["batch_no"] == bno for b in lst["batches"]), str(lst)[:200])

    section("自测汇总")
    print(f"PASS={PASS}  FAIL={FAIL}")
    if FAIL:
        print("❌ 自测存在失败项")
        return 1
    print("✅ 全部自测通过：领单 / 更正 / 按新答案出名单 / 回填三类校验均符合题面规则")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        traceback.print_exc()
        raise SystemExit(2)
