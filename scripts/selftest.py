#!/usr/bin/env python3
"""交付前自测：在临时 SQLite 上用 FastAPI TestClient 完整演练
『导入 -> 领单 -> 质检更正 -> 按新答案出名单 -> 凭据回填（三类结局）』，
并对跳题判定做单元级断言。不依赖网络与 Docker。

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
