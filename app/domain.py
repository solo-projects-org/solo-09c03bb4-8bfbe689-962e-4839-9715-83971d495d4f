"""跳题规则的纯领域逻辑：路径链、该答判定、凭据路径指纹。

规则语义（题目约束）：
- 每道条件题只看一道更早的题（SkipRule 中 target -> predecessor 唯一）。
- 目标题『该答』当且仅当：其直接前题本身沿路径也该答，
  并且前题当前答案恰好命中规则指定选项 trigger_option。
- 无条件题（没有以它为 target 的规则）恒为该答。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app import models


class ApiError(Exception):
    """带 HTTP 状态码与业务错误码的异常，由 main 统一转成 JSON。"""

    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class RuleEdge:
    target: str
    predecessor: str
    trigger_option: str
    note: str | None = None


def rules_map(db: Session) -> dict[str, RuleEdge]:
    """返回 {目标题id: 规则边}；每个条件目标只有一条规则。"""
    rows = db.query(models.SkipRule).all()
    mapping: dict[str, RuleEdge] = {}
    for r in rows:
        mapping[r.target_question_id] = RuleEdge(
            target=r.target_question_id,
            predecessor=r.predecessor_question_id,
            trigger_option=r.trigger_option,
            note=r.note,
        )
    return mapping


def predecessor_chain(rules: dict[str, RuleEdge], question_id: str) -> list[str]:
    """从目标题出发沿规则向上，返回前题 id 列表（直接前题在前，根题在末）。

    例如 Q04 -> [Q03, Q02, Q01]。检测环并抛出 ValueError。
    """
    chain: list[str] = []
    current = question_id
    visited: set[str] = {question_id}
    while current in rules:
        pred = rules[current].predecessor
        if pred in visited:
            raise ValueError(f"跳题规则存在环：{pred} 已在路径 {chain + [current]} 中")
        chain.append(pred)
        visited.add(pred)
        current = pred
    return chain


def household_answers(db: Session, household_id: str) -> dict[str, str]:
    """取某户当前全部答案 {question_id: value}（空值不计）。"""
    rows = (
        db.query(models.Answer)
        .filter(models.Answer.household_id == household_id)
        .all()
    )
    return {r.question_id: r.value for r in rows if r.value is not None and r.value != ""}


def is_due(
    question_id: str,
    answers: dict[str, str],
    rules: dict[str, RuleEdge],
    _stack: frozenset[str] = frozenset(),
) -> bool:
    """递归判定一道题对某户是否『该答』。"""
    edge = rules.get(question_id)
    if edge is None:
        return True  # 无条件题：始终该答
    if question_id in _stack:
        raise ValueError(f"跳题规则存在环，涉及题目 {question_id}")
    pred_due = is_due(edge.predecessor, answers, rules, _stack | {question_id})
    if not pred_due:
        return False
    return answers.get(edge.predecessor) == edge.trigger_option


def due_explanation(
    question_id: str, answers: dict[str, str], rules: dict[str, RuleEdge]
) -> dict[str, Any]:
    """生成人类可读的判定路径，用于名单/凭据展示。"""
    chain = predecessor_chain(rules, question_id)
    steps: list[dict[str, Any]] = []
    ok = True
    # 每条规则的 target 依次为：本题、直接前题、再上一级……直到根题。
    targets_in_order = [question_id] + chain[:-1]
    for t in targets_in_order:
        edge = rules.get(t)
        if edge is None:
            steps.append(
                {
                    "question_id": t,
                    "is_conditional": False,
                    "due": True,
                    "reason": "无条件题，恒为该答",
                }
            )
            continue
        actual = answers.get(edge.predecessor)
        hit = actual == edge.trigger_option
        pred_due = is_due(edge.predecessor, answers, rules)
        step_ok = pred_due and hit
        ok = ok and step_ok
        steps.append(
            {
                "target_question_id": t,
                "predecessor_question_id": edge.predecessor,
                "trigger_option": edge.trigger_option,
                "predecessor_answer": actual,
                "predecessor_due": pred_due,
                "option_hit": hit,
                "due_for_target": step_ok,
            }
        )
    return {"due": ok, "path": chain, "steps": steps}


def question_options(question: models.Question) -> list[dict[str, str]]:
    try:
        opts = json.loads(question.options_json or "[]")
    except json.JSONDecodeError:
        return []
    return opts


def validate_answer_value(question: models.Question, value: str) -> None:
    """单选/多选类题目校验答案必须是题目定义的选项值。"""
    if value is None or str(value).strip() == "":
        raise ApiError(422, "ANSWER_EMPTY", "回填答案不能为空")
    opts = question_options(question)
    if opts:
        valid = {str(o.get("value")) for o in opts}
        if str(value) not in valid:
            raise ApiError(
                422,
                "OPTION_INVALID",
                f"题目 {question.id} 的答案 '{value}' 不在允许选项中：{sorted(valid)}",
                details={"question_id": question.id, "allowed_values": sorted(valid)},
            )


def path_snapshot(
    db: Session, household_id: str, question_id: str, rules: dict[str, RuleEdge]
) -> tuple[list[dict[str, Any]], str]:
    """领单时对跳题路径上的全部前题拍快照，并计算指纹。

    快照逐项记录当前答案值、版本号与更新时间；指纹覆盖 qid|value|version。
    """
    chain = predecessor_chain(rules, question_id)
    snapshot: list[dict[str, Any]] = []
    for pid in chain:
        ans = (
            db.query(models.Answer)
            .filter(
                models.Answer.household_id == household_id,
                models.Answer.question_id == pid,
            )
            .one_or_none()
        )
        snapshot.append(
            {
                "question_id": pid,
                "value": ans.value if ans else None,
                "version": ans.version if ans else 0,
                "updated_at": ans.updated_at if ans else None,
            }
        )
    fingerprint = fingerprint_snapshot(snapshot)
    return snapshot, fingerprint


def fingerprint_snapshot(snapshot: list[dict[str, Any]]) -> str:
    payload = ";".join(
        f"{item['question_id']}={item.get('value')}@v{item.get('version', 0)}"
        for item in snapshot
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def diff_path_snapshot(
    db: Session,
    household_id: str,
    stored: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """比对领单快照与当前路径状态，返回所有在领单后被改过的前题。"""
    changed: list[dict[str, Any]] = []
    for item in stored:
        pid = item["question_id"]
        ans = (
            db.query(models.Answer)
            .filter(
                models.Answer.household_id == household_id,
                models.Answer.question_id == pid,
            )
            .one_or_none()
        )
        current_version = ans.version if ans else 0
        current_value = ans.value if ans else None
        current_updated = ans.updated_at if ans else None
        if (
            current_version != item.get("version", 0)
            or current_value != item.get("value")
        ):
            changed.append(
                {
                    "question_id": pid,
                    "snapshot_value": item.get("value"),
                    "snapshot_version": item.get("version", 0),
                    "snapshot_updated_at": item.get("updated_at"),
                    "current_value": current_value,
                    "current_version": current_version,
                    "current_updated_at": current_updated,
                }
            )
    return changed
