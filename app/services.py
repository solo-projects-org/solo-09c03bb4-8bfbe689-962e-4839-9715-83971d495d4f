"""业务服务层：导入、按题领单、质检更正、凭据回填与状态查询。

关键规则落点：
1. 名单只含『该答（沿跳题路径判定）且当前无答案』的户；领单即生成凭据与路径快照。
2. 质检更正更新原答并递增版本、留审计；名单始终按最新答案实时计算。
3. 回填三重校验：凭据存在 → 目标题未填 → 路径前题快照与当前版本一致；
   路径外无关题改动不在比对范围内，不影响回填。
"""
from __future__ import annotations

import json
import secrets
import uuid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.domain import (
    ApiError,
    diff_path_snapshot,
    is_due,
    path_snapshot,
    predecessor_chain,
    question_options,
    rules_map,
    validate_answer_value,
)
from app.schemas import BackfillIn, CorrectIn, ImportBundleIn, ImportResponsesIn, ImportRulesIn


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def question_dict(
    q: models.Question,
    rule: models.SkipRule | None = None,
    questions: dict[str, models.Question] | None = None,
) -> dict[str, Any]:
    data = {
        "id": q.id,
        "title": q.title,
        "order_index": q.order_index,
        "qtype": q.qtype,
        "options": question_options(q),
        "active": q.active,
        "conditional": rule is not None,
    }
    if rule is not None:
        pred_q = questions.get(rule.predecessor_question_id) if questions else None
        data["rule"] = {
            "target_question_id": rule.target_question_id,
            "predecessor_question_id": rule.predecessor_question_id,
            "trigger_option": rule.trigger_option,
            "trigger_label": _option_label(
                question_options(pred_q) if pred_q is not None else None,
                rule.trigger_option,
            ),
            "note": rule.note,
        }
    return data


def _option_label(options: list[dict[str, str]] | None, value: str | None) -> str | None:
    if not options or value is None:
        return None
    for o in options:
        if str(o.get("value")) == str(value):
            return o.get("label")
    return None


def rule_dict(r: models.SkipRule, questions: dict[str, models.Question] | None = None) -> dict[str, Any]:
    pred = questions.get(r.predecessor_question_id) if questions else None
    return {
        "id": r.id,
        "target_question_id": r.target_question_id,
        "predecessor_question_id": r.predecessor_question_id,
        "trigger_option": r.trigger_option,
        "trigger_label": _option_label(question_options(pred) if pred else None, r.trigger_option),
        "note": r.note,
    }


def answer_dict(a: models.Answer) -> dict[str, Any]:
    return {
        "household_id": a.household_id,
        "question_id": a.question_id,
        "value": a.value,
        "source": a.source,
        "version": a.version,
        "created_at": a.created_at,
        "updated_at": a.updated_at,
        "updated_by": a.updated_by,
    }


def ticket_dict(t: models.FollowupTicket) -> dict[str, Any]:
    try:
        snapshot = json.loads(t.path_snapshot_json or "[]")
    except json.JSONDecodeError:
        snapshot = []
    return {
        "credential": t.credential,
        "ticket_id": t.id,
        "batch_id": t.batch_id,
        "question_id": t.question_id,
        "household_id": t.household_id,
        "investigator": t.investigator,
        "issued_at": t.issued_at,
        "status": t.status,
        "path_fingerprint": t.path_fingerprint,
        "path_snapshot": snapshot,
        "filled_at": t.filled_at,
        "backfill_value": t.backfill_value,
        "reject_code": t.reject_code,
        "reject_reason": t.reject_reason,
    }


# --------------------------------------------------------------------------- #
# 导入
# --------------------------------------------------------------------------- #
def import_rules(db: Session, payload: ImportRulesIn) -> dict[str, int]:
    """导入题目与一套跳题规则。

    规则集合以本次导入为准：先 upsert 题目，再整体替换 skip_rules；
    并校验规则引用的题目与触发选项真实存在。
    """
    q_count = _upsert_questions(db, payload.questions)

    incoming_targets = [r.target_question_id for r in payload.rules]
    if len(set(incoming_targets)) != len(incoming_targets):
        raise ApiError(422, "DUPLICATE_RULE_TARGET", "同一目标题只能配置一条跳题规则")

    questions = {q.id: q for q in db.query(models.Question).all()}
    for r in payload.rules:
        if r.target_question_id == r.predecessor_question_id:
            raise ApiError(422, "RULE_SELF_REFERENCE", f"规则 {r.target_question_id} 不能以自身为前题")
        if r.target_question_id not in questions:
            raise ApiError(
                422, "QUESTION_NOT_FOUND",
                f"规则目标题 {r.target_question_id} 不存在，请先导入题目",
            )
        if r.predecessor_question_id not in questions:
            raise ApiError(
                422, "QUESTION_NOT_FOUND",
                f"规则前题 {r.predecessor_question_id} 不存在，请先导入题目",
            )
        pred_q = questions[r.predecessor_question_id]
        target_q = questions[r.target_question_id]
        if pred_q.order_index >= target_q.order_index:
            raise ApiError(
                422,
                "RULE_ORDER_INVALID",
                f"规则要求前题更早：{r.predecessor_question_id}(order={pred_q.order_index}) "
                f"必须早于目标题 {r.target_question_id}(order={target_q.order_index})",
            )
        opts = question_options(pred_q)
        if opts and r.trigger_option not in {str(o["value"]) for o in opts}:
            raise ApiError(
                422, "TRIGGER_OPTION_INVALID",
                f"规则 {r.target_question_id} 的触发选项 '{r.trigger_option}' "
                f"不是前题 {r.predecessor_question_id} 的合法选项",
                details={"predecessor_options": [o["value"] for o in opts]},
            )

    # 环检测（在完整规则集上）
    edge_map = {
        r.target_question_id: type("E", (), {"predecessor": r.predecessor_question_id})()
        for r in payload.rules
    }
    for t in incoming_targets:
        seen: set[str] = set()
        cur = t
        while cur in edge_map:
            if cur in seen:
                raise ApiError(422, "RULE_CYCLE", f"跳题规则存在环，起点 {t}")
            seen.add(cur)
            cur = edge_map[cur].predecessor

    db.query(models.SkipRule).delete()
    for r in payload.rules:
        db.add(
            models.SkipRule(
                target_question_id=r.target_question_id,
                predecessor_question_id=r.predecessor_question_id,
                trigger_option=r.trigger_option,
                note=r.note,
            )
        )
    db.commit()
    return {"questions_upserted": q_count, "rules_replaced": len(payload.rules)}


def _upsert_questions(db: Session, questions_in: list[Any]) -> int:
    count = 0
    for qin in questions_in:
        options_json = json.dumps(
            [o.model_dump() if hasattr(o, "model_dump") else dict(o) for o in qin.options],
            ensure_ascii=False,
        )
        q = db.get(models.Question, qin.id)
        if q is None:
            q = models.Question(
                id=qin.id,
                title=qin.title,
                order_index=qin.order_index,
                qtype=qin.qtype,
                options_json=options_json,
            )
            db.add(q)
        else:
            q.title = qin.title
            q.order_index = qin.order_index
            q.qtype = qin.qtype
            q.options_json = options_json
        count += 1
    db.flush()
    return count


def import_responses(db: Session, payload: ImportResponsesIn) -> dict[str, int]:
    """导入匿名户与答卷；同户同题已存在且值不同则按导入更正并留审计。"""
    h_count = 0
    for hin in payload.households:
        h = db.get(models.Household, hin.id)
        if h is None:
            db.add(models.Household(id=hin.id, anon_label=hin.anon_label))
        elif hin.anon_label is not None:
            h.anon_label = hin.anon_label
        h_count += 1
    db.flush()

    questions = {q.id: q for q in db.query(models.Question).all()}
    households = {h.id for h in db.query(models.Household).all()}
    inserted = updated = unchanged = 0
    now = models.utc_now_iso()

    for ain in payload.answers:
        if ain.household_id not in households:
            raise ApiError(
                422, "HOUSEHOLD_NOT_FOUND",
                f"答卷引用了未导入的匿名户 {ain.household_id}",
            )
        if ain.question_id not in questions:
            raise ApiError(
                422, "QUESTION_NOT_FOUND",
                f"答卷引用了未导入的题目 {ain.question_id}",
            )
        validate_answer_value(questions[ain.question_id], ain.value)

        existing = (
            db.query(models.Answer)
            .filter(
                models.Answer.household_id == ain.household_id,
                models.Answer.question_id == ain.question_id,
            )
            .one_or_none()
        )
        if existing is None:
            ans = models.Answer(
                household_id=ain.household_id,
                question_id=ain.question_id,
                value=ain.value,
                source="import",
                version=1,
                created_at=now,
                updated_at=now,
                updated_by="import",
            )
            db.add(ans)
            db.flush()
            db.add(
                models.AnswerAudit(
                    household_id=ain.household_id,
                    question_id=ain.question_id,
                    old_value=None,
                    new_value=ain.value,
                    source="import",
                    operator="import",
                    reason="初始导入",
                    version=1,
                    changed_at=now,
                )
            )
            inserted += 1
        elif existing.value == ain.value:
            unchanged += 1
        else:
            old_value = existing.value
            existing.value = ain.value
            existing.version += 1
            existing.updated_at = now
            existing.updated_by = "import"
            existing.source = "import"
            db.add(
                models.AnswerAudit(
                    household_id=ain.household_id,
                    question_id=ain.question_id,
                    old_value=old_value,
                    new_value=ain.value,
                    source="import",
                    operator="import",
                    reason="重复导入且答案不同",
                    version=existing.version,
                    changed_at=now,
                )
            )
            updated += 1
    db.commit()
    return {
        "households_upserted": h_count,
        "answers_inserted": inserted,
        "answers_updated": updated,
        "answers_unchanged": unchanged,
    }


def import_bundle(db: Session, payload: ImportBundleIn) -> dict[str, Any]:
    rules_result = import_rules(
        db, ImportRulesIn(questions=payload.questions, rules=payload.rules)
    )
    responses_result = import_responses(
        db, ImportResponsesIn(households=payload.households, answers=payload.answers)
    )
    return {"rules_import": rules_result, "responses_import": responses_result}


# --------------------------------------------------------------------------- #
# 名单（实时计算 / 领单发凭据）
# --------------------------------------------------------------------------- #
def _pending_households(db: Session, q: models.Question, rules: dict[str, Any]) -> list[dict[str, Any]]:
    """计算某题当前『该答却未答』的户（按户号排序，结果稳定）。"""
    result: list[dict[str, Any]] = []
    households = db.query(models.Household).order_by(models.Household.id.asc()).all()
    for hh in households:
        answers = _answers_map(db, hh.id)
        if not is_due(q.id, answers, rules):
            continue
        current = answers.get(q.id)
        if current is None:
            result.append(
                {
                    "household_id": hh.id,
                    "anon_label": hh.anon_label,
                    "current_answer": None,
                    "due": True,
                }
            )
    return result


def _answers_map(db: Session, household_id: str) -> dict[str, str]:
    rows = db.query(models.Answer).filter(models.Answer.household_id == household_id).all()
    return {r.question_id: r.value for r in rows if r.value}


def pending_list(db: Session, question_id: str) -> dict[str, Any]:
    q = db.get(models.Question, question_id)
    if q is None:
        raise ApiError(404, "QUESTION_NOT_FOUND", f"题目 {question_id} 不存在")
    rules = rules_map(db)
    pending = _pending_households(db, q, rules)
    chain = predecessor_chain(rules, q.id) if q.id in rules else []
    return {
        "question": question_dict(q, db.query(models.SkipRule).filter_by(target_question_id=q.id).one_or_none()),
        "skip_path": chain,
        "pending_count": len(pending),
        "pending": pending,
        "note": "实时按最新答案计算；不含凭据，领单请调用 POST /api/followups/claim",
    }


def claim_list(db: Session, question_id: str, investigator: str | None) -> dict[str, Any]:
    q = db.get(models.Question, question_id)
    if q is None:
        raise ApiError(404, "QUESTION_NOT_FOUND", f"题目 {question_id} 不存在")
    inv = (investigator or "").strip() or "未署名调查员"
    rules = rules_map(db)
    pending = _pending_households(db, q, rules)

    issued_at = models.utc_now_iso()
    batch = models.ListBatch(
        id=f"B-{uuid.uuid4().hex[:12]}",
        question_id=q.id,
        investigator=inv,
        issued_at=issued_at,
        item_count=len(pending),
    )
    db.add(batch)
    # 先落批次行，保证凭据外键 batch_id 立即可见（同事务内）。
    db.flush()

    items: list[dict[str, Any]] = []
    for p in pending:
        hh_id = p["household_id"]
        snapshot, fingerprint = path_snapshot(db, hh_id, q.id, rules)
        ticket = models.FollowupTicket(
            id=f"T-{uuid.uuid4().hex[:16]}",
            credential="bf_" + secrets.token_urlsafe(24),
            batch_id=batch.id,
            question_id=q.id,
            household_id=hh_id,
            investigator=inv,
            issued_at=issued_at,
            status="open",
            path_snapshot_json=json.dumps(snapshot, ensure_ascii=False),
            path_fingerprint=fingerprint,
        )
        db.add(ticket)
        db.flush()
        items.append(
            {
                "household_id": hh_id,
                "anon_label": p["anon_label"],
                "question_id": q.id,
                "credential": ticket.credential,
                "ticket_id": ticket.id,
                "issued_at": issued_at,
                "path_snapshot": snapshot,
                "path_fingerprint": fingerprint,
                "backfill_endpoint": "POST /api/backfill",
            }
        )
    db.commit()
    db.refresh(batch)
    return {
        "batch_id": batch.id,
        "question_id": q.id,
        "question_title": q.title,
        "investigator": inv,
        "issued_at": issued_at,
        "item_count": len(items),
        "items": items,
        "hint": "每枚 credential 仅对应一户一题；回填时须原样回传 credential 与补答值。",
    }


def get_ticket(db: Session, credential: str) -> dict[str, Any]:
    t = db.query(models.FollowupTicket).filter_by(credential=credential).one_or_none()
    if t is None:
        raise ApiError(404, "CREDENTIAL_INVALID", "回填凭据不存在或已被清理")
    q = db.get(models.Question, t.question_id)
    hh = db.get(models.Household, t.household_id)
    view = ticket_dict(t)
    view["question_title"] = q.title if q else None
    view["household_label"] = hh.anon_label if hh else None
    return view


# --------------------------------------------------------------------------- #
# 质检更正
# --------------------------------------------------------------------------- #
def correct_answer(db: Session, payload: CorrectIn) -> dict[str, Any]:
    q = db.get(models.Question, payload.question_id)
    if q is None:
        raise ApiError(404, "QUESTION_NOT_FOUND", f"题目 {payload.question_id} 不存在")
    hh = db.get(models.Household, payload.household_id)
    if hh is None:
        raise ApiError(404, "HOUSEHOLD_NOT_FOUND", f"匿名户 {payload.household_id} 不存在")
    validate_answer_value(q, payload.value)
    operator = (payload.operator or "质检员").strip() or "质检员"
    now = models.utc_now_iso()

    ans = (
        db.query(models.Answer)
        .filter(
            models.Answer.household_id == payload.household_id,
            models.Answer.question_id == payload.question_id,
        )
        .one_or_none()
    )

    changed = True
    old_value: str | None = None
    audit_row: models.AnswerAudit | None = None
    if ans is None:
        ans = models.Answer(
            household_id=payload.household_id,
            question_id=payload.question_id,
            value=payload.value,
            source="qc_correction",
            version=1,
            created_at=now,
            updated_at=now,
            updated_by=operator,
        )
        db.add(ans)
        db.flush()
        new_version = 1
    else:
        old_value = ans.value
        if ans.value == payload.value:
            changed = False
            new_version = ans.version
        else:
            ans.value = payload.value
            ans.version += 1
            ans.updated_at = now
            ans.updated_by = operator
            ans.source = "qc_correction"
            new_version = ans.version

    if changed:
        audit_row = models.AnswerAudit(
            household_id=payload.household_id,
            question_id=payload.question_id,
            old_value=old_value,
            new_value=payload.value,
            source="qc_correction",
            operator=operator,
            reason=payload.reason,
            version=new_version,
            changed_at=now,
        )
        db.add(audit_row)
    db.commit()
    db.refresh(ans)

    affected = _impact_on_due(db, payload.household_id, payload.question_id, old_value, payload.value)
    return {
        "changed": changed,
        "answer": answer_dict(ans),
        "audit": {
            "audit_id": audit_row.id if audit_row is not None else None,
            "old_value": old_value,
            "new_value": payload.value,
            "version": new_version,
            "operator": operator,
            "reason": payload.reason,
            "changed_at": now if changed else ans.updated_at,
        },
        "affected_questions": affected,
        "message": "更正已生效，补访名单按最新答案实时重算" if changed else "新值与原值相同，未产生变更",
    }


def _impact_on_due(
    db: Session,
    household_id: str,
    changed_qid: str,
    old_value: str | None,
    new_value: str,
) -> list[dict[str, Any]]:
    """找出跳题路径经过被更正题的所有条件题，比较更正前后该户是否该答。"""
    rules = rules_map(db)
    dependents: set[str] = set()
    for target in rules:
        try:
            chain = predecessor_chain(rules, target)
        except ValueError:
            continue
        if changed_qid in chain:
            dependents.add(target)

    answers_after = _answers_map(db, household_id)
    answers_before = dict(answers_after)
    if old_value is None:
        answers_before.pop(changed_qid, None)
    else:
        answers_before[changed_qid] = old_value
    # 更正后映射以库里为准（即 new_value）
    answers_after[changed_qid] = new_value

    out: list[dict[str, Any]] = []
    for qid in sorted(dependents):
        was = is_due(qid, answers_before, rules)
        now_due = is_due(qid, answers_after, rules)
        answered = qid in answers_after
        out.append(
            {
                "question_id": qid,
                "was_due_before_correction": was,
                "is_due_after_correction": now_due,
                "question_already_answered": answered,
                "pending_after": now_due and not answered,
            }
        )
    return out


# --------------------------------------------------------------------------- #
# 凭据回填
# --------------------------------------------------------------------------- #
def backfill(db: Session, payload: BackfillIn) -> dict[str, Any]:
    credential = payload.credential.strip()
    ticket = db.query(models.FollowupTicket).filter_by(credential=credential).one_or_none()
    if ticket is None:
        raise ApiError(404, "CREDENTIAL_INVALID", "回填凭据无效：未找到对应领单记录")

    q = db.get(models.Question, ticket.question_id)
    if q is None:
        raise ApiError(500, "QUESTION_MISSING", "凭据关联的题目已不存在")
    hh_id = ticket.household_id
    value = payload.value.strip()

    # 1) 答案合法性（在任何状态改写前校验）
    validate_answer_value(q, value)

    # 2) 目标题是否已填（含本凭据已成功回填、被其他凭据/质检补上）
    existing = (
        db.query(models.Answer)
        .filter(
            models.Answer.household_id == hh_id,
            models.Answer.question_id == q.id,
        )
        .one_or_none()
    )
    if existing is not None or ticket.status == "filled":
        if ticket.status != "filled":
            ticket.status = "rejected"
            ticket.reject_code = "ALREADY_FILLED"
            ticket.reject_reason = (
                f"题目 {q.id}（{q.title}）对户 {hh_id} 已有答案，"
                "按『该题已填即退回补答』规则拒绝本次回填"
            )
            db.commit()
        raise ApiError(
            409,
            "ALREADY_FILLED",
            f"户 {hh_id} 的题目 {q.id} 已填写，退回补答：请勿重复回填",
            details={
                "household_id": hh_id,
                "question_id": q.id,
                "current_value": existing.value if existing else ticket.backfill_value,
                "credential_status": ticket.status,
            },
        )

    # 3) 跳题路径前题自领单后是否被改过（只比对路径上的前题；无关题不动）
    try:
        snapshot = json.loads(ticket.path_snapshot_json or "[]")
    except json.JSONDecodeError:
        snapshot = []
    changed_predecessors = diff_path_snapshot(db, hh_id, snapshot)
    if changed_predecessors:
        ticket.status = "rejected"
        ticket.reject_code = "PATH_CHANGED"
        names = ", ".join(c["question_id"] for c in changed_predecessors)
        ticket.reject_reason = (
            f"领单（{ticket.issued_at}）后，跳题路径前题 {names} 发生更正/变更，"
            "原凭据已失效，请按最新答案重新领单后再回填"
        )
        db.commit()
        raise ApiError(
            409,
            "PATH_CHANGED",
            "跳题路径上的前题在领单后被改过，凭据失效，退回补答",
            details={
                "credential": ticket.credential,
                "issued_at": ticket.issued_at,
                "changed_predecessors": changed_predecessors,
                "note": "仅同户路径外无关题（如 Q10 人数）改动不会触发本拒绝",
            },
        )

    # 4) 校验通过：写入回填答案并核销凭据
    now = models.utc_now_iso()
    operator = (payload.investigator or ticket.investigator or "调查员").strip()
    ans = models.Answer(
        household_id=hh_id,
        question_id=q.id,
        value=value,
        source="backfill",
        version=1,
        created_at=now,
        updated_at=now,
        updated_by=operator,
    )
    db.add(ans)
    db.flush()
    audit_row = models.AnswerAudit(
        household_id=hh_id,
        question_id=q.id,
        old_value=None,
        new_value=value,
        source="backfill",
        operator=operator,
        reason=f"凭据 {ticket.credential[:12]}… 补访回填",
        version=1,
        changed_at=now,
    )
    db.add(audit_row)
    ticket.status = "filled"
    ticket.filled_at = now
    ticket.backfill_value = value
    ticket.reject_code = None
    ticket.reject_reason = None
    db.commit()
    db.refresh(ans)
    db.refresh(ticket)

    return {
        "ok": True,
        "message": "回填成功，该户本题补访完成",
        "audit_id": audit_row.id,
        "answer": answer_dict(ans),
        "ticket": ticket_dict(ticket),
        "path_verified": snapshot,
    }


# --------------------------------------------------------------------------- #
# 查询 / 审计 / 统计
# --------------------------------------------------------------------------- #
def household_answers(db: Session, household_id: str) -> dict[str, Any]:
    hh = db.get(models.Household, household_id)
    if hh is None:
        raise ApiError(404, "HOUSEHOLD_NOT_FOUND", f"匿名户 {household_id} 不存在")
    rows = (
        db.query(models.Answer)
        .filter(models.Answer.household_id == household_id)
        .order_by(models.Answer.question_id.asc())
        .all()
    )
    return {
        "household_id": hh.id,
        "anon_label": hh.anon_label,
        "answers": [answer_dict(a) for a in rows],
    }


def audit_list(
    db: Session, household_id: str | None, question_id: str | None, limit: int = 200
) -> dict[str, Any]:
    q = db.query(models.AnswerAudit)
    if household_id:
        q = q.filter(models.AnswerAudit.household_id == household_id)
    if question_id:
        q = q.filter(models.AnswerAudit.question_id == question_id)
    rows = q.order_by(models.AnswerAudit.changed_at.desc(), models.AnswerAudit.id.desc()).limit(limit).all()
    return {
        "count": len(rows),
        "audit": [
            {
                "id": a.id,
                "household_id": a.household_id,
                "question_id": a.question_id,
                "old_value": a.old_value,
                "new_value": a.new_value,
                "source": a.source,
                "operator": a.operator,
                "reason": a.reason,
                "version": a.version,
                "changed_at": a.changed_at,
            }
            for a in rows
        ],
    }


def stats(db: Session) -> dict[str, Any]:
    def count(model: type[Any]) -> int:
        return db.query(func.count(model.id)).scalar() or 0

    ticket_status = dict(
        db.query(models.FollowupTicket.status, func.count(models.FollowupTicket.id))
        .group_by(models.FollowupTicket.status)
        .all()
    )
    answer_sources = dict(
        db.query(models.Answer.source, func.count(models.Answer.id))
        .group_by(models.Answer.source)
        .all()
    )
    closing_total = db.query(func.count(models.ClosingBatch.batch_no)).scalar() or 0
    closing_closed = (
        db.query(func.count(models.ClosingBatch.batch_no))
        .filter(models.ClosingBatch.status == "closed")
        .scalar()
        or 0
    )
    return {
        "questions": count(models.Question),
        "skip_rules": count(models.SkipRule),
        "households": count(models.Household),
        "answers": count(models.Answer),
        "answer_sources": answer_sources,
        "list_batches": count(models.ListBatch),
        "tickets_total": count(models.FollowupTicket),
        "tickets_by_status": ticket_status,
        "audit_events": count(models.AnswerAudit),
        "closing_batches": closing_total,
        "closing_reports": closing_closed,
    }
