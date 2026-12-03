"""从 app/data 下的 JSON 文件装载样例题目/规则/答卷（与导入接口走同一服务层）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app import config, models, services
from app.database import drop_all, init_db
from app.schemas import AnswerIn, HouseholdIn, ImportBundleIn, QuestionIn, RuleIn


def load_json(filename: str, data_dir: Path | None = None) -> Any:
    path = (data_dir or config.DATA_DIR) / filename
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _clean_answers(raw: list[dict[str, Any]]) -> list[AnswerIn]:
    """过滤 JSON 中的 _comment 等注解行，只保留完整答卷记录。"""
    out: list[AnswerIn] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        if not all(k in row for k in ("household_id", "question_id", "value")):
            continue
        out.append(
            AnswerIn(
                household_id=str(row["household_id"]),
                question_id=str(row["question_id"]),
                value=str(row["value"]),
            )
        )
    return out


def build_demo_bundle(data_dir: Path | None = None) -> ImportBundleIn:
    questions_raw = load_json("questions.json", data_dir)
    rules_raw = load_json("skip_rules.json", data_dir)
    responses_raw = load_json("responses.json", data_dir)

    questions = [QuestionIn.model_validate(q) for q in questions_raw]
    rules = [RuleIn.model_validate(r) for r in rules_raw]
    households = [HouseholdIn.model_validate(h) for h in responses_raw.get("households", [])]
    answers = _clean_answers(responses_raw.get("answers", []))
    return ImportBundleIn(questions=questions, rules=rules, households=households, answers=answers)


def seed_from_data_dir(db: Session, data_dir: Path | None = None) -> dict[str, Any]:
    bundle = build_demo_bundle(data_dir)
    result = services.import_bundle(db, bundle)
    return {"bundle": bundle.model_dump(), "import_result": result}


def is_empty(db: Session) -> bool:
    return db.query(models.Question).count() == 0


def reset_demo_database(data_dir: Path | None = None) -> dict[str, Any]:
    """删表重建并装入样例数据；供 /api/admin/reset-demo 与自测重复执行。"""
    drop_all()
    init_db()
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        seeded = seed_from_data_dir(db, data_dir)
    finally:
        db.close()
    return {
        "reset": True,
        "questions": len(seeded["bundle"]["questions"]),
        "rules": len(seeded["bundle"]["rules"]),
        "households": len(seeded["bundle"]["households"]),
        "answers": len(seeded["bundle"]["answers"]),
        "import_result": seeded["import_result"],
    }
