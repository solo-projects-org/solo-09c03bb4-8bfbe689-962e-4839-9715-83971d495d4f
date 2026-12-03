"""按题收尾：开批锁定 / 结批逐笔回放 / 不可变三分类报告。

业务语义（供暖调查收尾统计）：
1. 开批（POST /api/closing/batches/open）对某道题从同一份已提交数据锁定：
   - 应答未答户队列（与 GET /api/followups/{qid}/pending 同一判定）；
   - 整条跳题路径（目标题自身规则边 + 全部前题链与触发选项，按开批时规则固化）；
   - 答案变更流水起点（answer_audit.id 高水位，回放只看其后的流水）；
   - 队列每户在路径各题上的基线值/版本。
2. 结批（POST .../close）以取数时已提交的审计流水为准，沿开批锁定的路径
   按流水号升序逐笔回看，把锁定户分为三类：
   - due_unanswered 该答未答：回放期末仍沿锁定路径该答且目标题无答案；
   - due_answered   该答且已答：回放期末该答且目标题已有答案（补齐）；
   - not_responding 按规则不再应答：路径前题更正等使目标题沿锁定路径不再该答
     （即使目标题留有补齐答案，也归入退出应答范围）。
   每户记录最后一次使其分类落定（转入期末状态）的流水号与来源；窗口内分类
   从未变动则这两项为 null。
3. 报告整体 JSON 落库后不可变：凭批号 GET 或再次 POST close 都返回原报告；
   之后换规则（skip_rules 整表替换）、改答案、重启进程/服务均不影响报告。
   结批过程只做读回放 + 最后一次短写，不冻结更正/回填；失败置 failed 可重试。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.domain import ApiError, predecessor_chain, question_options, rules_map
from app.schemas import ClosingOpenIn
from app.services import _pending_households

# 三分类代码与中文标签（报告/API 统一口径）
CAT_DUE_UNANSWERED = "due_unanswered"
CAT_DUE_ANSWERED = "due_answered"
CAT_NOT_RESPONDING = "not_responding"

CATEGORY_LABELS: dict[str, str] = {
    CAT_DUE_UNANSWERED: "该答未答",
    CAT_DUE_ANSWERED: "该答且已答",
    CAT_NOT_RESPONDING: "按规则不再应答",
}

# 报告中三类的固定输出顺序
CATEGORY_ORDER = [CAT_DUE_UNANSWERED, CAT_DUE_ANSWERED, CAT_NOT_RESPONDING]


# --------------------------------------------------------------------------- #
# 纯判定：沿开批时固化的路径边计算该答（不读当前规则，保证报告可复现）
# --------------------------------------------------------------------------- #
def locked_is_due(
    question_id: str,
    values: dict[str, str | None],
    edge_map: dict[str, dict[str, Any]],
    stack: frozenset[str] = frozenset(),
) -> bool:
    """用开批锁定的规则边递归判定目标题在某组答案值下是否该答。

    edge_map: {目标题id: {"predecessor_question_id": ..., "trigger_option": ...}}
    根题（不在 edge_map 中）无条件恒该答。
    """
    edge = edge_map.get(question_id)
    if edge is None:
        return True
    if question_id in stack:
        raise ValueError(f"锁定跳题路径存在环，涉及题目 {question_id}")
    pred = edge["predecessor_question_id"]
    pred_due = locked_is_due(pred, values, edge_map, stack | {question_id})
    return pred_due and values.get(pred) == edge["trigger_option"]


def classify_category(
    question_id: str,
    values: dict[str, str | None],
    edge_map: dict[str, dict[str, Any]],
) -> str:
    """按回放后的答案值给出三分类。不再该答优先归入『按规则不再应答』。"""
    due = locked_is_due(question_id, values, edge_map)
    target_value = values.get(question_id)
    answered = target_value is not None and str(target_value).strip() != ""
    if not due:
        return CAT_NOT_RESPONDING
    return CAT_DUE_ANSWERED if answered else CAT_DUE_UNANSWERED


# --------------------------------------------------------------------------- #
# 开批
# --------------------------------------------------------------------------- #
def _option_label(question: models.Question | None, value: str | None) -> str | None:
    if question is None or value is None:
        return None
    for opt in question_options(question):
        if str(opt.get("value")) == str(value):
            return opt.get("label")
    return None


def _build_path_lock(
    db: Session,
    q: models.Question,
    rules: dict[str, Any],
    pending: list[dict[str, Any]],
    start_seq: int,
    now: str,
) -> dict[str, Any]:
    """组装开批锁定物：路径边 + 队列户基线值/版本。"""
    qid = q.id
    chain = predecessor_chain(rules, qid)  # 直接前题在前、根题在末，如 [Q03, Q02, Q01]
    path_qids = [qid, *chain]

    questions = {qq.id: qq for qq in db.query(models.Question).all()}
    # 路径上每条规则边：目标题依次为本批题、直接前题、再上一级……（不含无根边的根题）
    edge_targets = [qid, *chain[:-1]]
    locked_edges: list[dict[str, Any]] = []
    edge_map: dict[str, dict[str, Any]] = {}
    for target in edge_targets:
        edge = rules.get(target)
        if edge is None:
            continue
        pred_q = questions.get(edge.predecessor)
        edge_obj = {
            "target_question_id": target,
            "predecessor_question_id": edge.predecessor,
            "trigger_option": edge.trigger_option,
            "trigger_label": _option_label(pred_q, edge.trigger_option),
            "note": edge.note,
        }
        locked_edges.append(edge_obj)
        edge_map[target] = {
            "predecessor_question_id": edge.predecessor,
            "trigger_option": edge.trigger_option,
        }

    cohort_lock: list[dict[str, Any]] = []
    for p in pending:  # _pending_households 已按户号升序
        hh_id = p["household_id"]
        baseline_values: dict[str, str | None] = {}
        baseline_versions: dict[str, int] = {}
        for pqid in path_qids:
            ans = (
                db.query(models.Answer)
                .filter(
                    models.Answer.household_id == hh_id,
                    models.Answer.question_id == pqid,
                )
                .one_or_none()
            )
            baseline_values[pqid] = ans.value if ans is not None else None
            baseline_versions[pqid] = ans.version if ans is not None else 0
        cohort_lock.append(
            {
                "household_id": hh_id,
                "anon_label": p.get("anon_label"),
                "baseline_values": baseline_values,
                "baseline_versions": baseline_versions,
            }
        )

    return {
        "lock_version": 1,
        "question_id": qid,
        "question_title": q.title,
        "predecessor_chain": chain,
        "path_question_ids": path_qids,
        "locked_edges": locked_edges,
        "edge_map": edge_map,
        "audit_start_seq": start_seq,
        "locked_at": now,
        "cohort": cohort_lock,
    }


def open_batch(db: Session, payload: ClosingOpenIn) -> dict[str, Any]:
    """按题开批：同一事务内锁定队列、路径与流水起点，落 closing_batches 行。"""
    qid = (payload.question_id or "").strip()
    q = db.get(models.Question, qid)
    if q is None:
        raise ApiError(404, "QUESTION_NOT_FOUND", f"题目 {qid} 不存在")

    rules = rules_map(db)
    try:
        predecessor_chain(rules, qid)  # 提前做环检测
    except ValueError as exc:
        raise ApiError(422, "RULE_CYCLE", f"题目 {qid} 的跳题路径存在环：{exc}") from exc

    operator = (payload.operator or "").strip() or "统计员"
    now = models.utc_now_iso()

    # 同一 Session/事务内完成队列计算与流水高水位读取，保证锁定的是同一份已提交数据。
    pending = _pending_households(db, q, rules)
    start_seq = db.query(func.coalesce(func.max(models.AnswerAudit.id), 0)).scalar() or 0

    lock = _build_path_lock(db, q, rules, pending, int(start_seq), now)

    batch_no = f"CB-{uuid.uuid4().hex[:12]}"
    batch = models.ClosingBatch(
        batch_no=batch_no,
        question_id=qid,
        question_title=q.title,
        operator=operator,
        note=(payload.note or None),
        opened_at=now,
        status="open",
        cohort_count=len(lock["cohort"]),
        audit_start_seq=int(start_seq),
        lock_json=json.dumps(lock, ensure_ascii=False),
    )
    db.add(batch)
    db.commit()
    db.refresh(batch)

    return {
        "ok": True,
        "message": "开批完成：已锁定应答未答户、整条跳题路径与答案变更流水起点",
        "batch": batch_dict(batch),
        "lock": _public_lock(lock),
        "next": f"统计期间可继续 POST /api/qc/correct 与 /api/backfill；收尾时 POST /api/closing/batches/{batch_no}/close",
    }


def _public_lock(lock: dict[str, Any]) -> dict[str, Any]:
    """对外展示的锁定物（edge_map 为回放内部结构，也一并给出便于复查）。"""
    return lock


# --------------------------------------------------------------------------- #
# 结批：逐笔回放 + 报告生成
# --------------------------------------------------------------------------- #
def build_report(db: Session, batch: models.ClosingBatch) -> dict[str, Any]:
    """读取锁定物与取数时已提交流水，回放生成报告（纯读 + 纯计算，不写库）。"""
    try:
        lock = json.loads(batch.lock_json or "{}")
    except json.JSONDecodeError as exc:
        raise ApiError(
            500, "LOCK_CORRUPT", f"批号 {batch.batch_no} 的开批锁定数据损坏，无法结批：{exc}"
        ) from exc

    qid = lock["question_id"]
    edge_map: dict[str, dict[str, Any]] = lock.get("edge_map") or {
        e["target_question_id"]: {
            "predecessor_question_id": e["predecessor_question_id"],
            "trigger_option": e["trigger_option"],
        }
        for e in lock.get("locked_edges", [])
    }
    start_seq = int(lock.get("audit_start_seq", batch.audit_start_seq or 0))
    cohort: list[dict[str, Any]] = lock.get("cohort", [])
    cohort_ids = [c["household_id"] for c in cohort]
    path_qids = list(lock.get("path_question_ids") or [qid])

    # 取数时点的流水高水位（仅用于报告标注；回放以锁定起点 + 路径/队列过滤为准）。
    high_water = db.query(func.coalesce(func.max(models.AnswerAudit.id), 0)).scalar() or 0

    events_by_hh: dict[str, list[models.AnswerAudit]] = {hh: [] for hh in cohort_ids}
    replayed_total = 0
    if cohort_ids:
        rows = (
            db.query(models.AnswerAudit)
            .filter(models.AnswerAudit.id > start_seq)
            .filter(models.AnswerAudit.household_id.in_(cohort_ids))
            .filter(models.AnswerAudit.question_id.in_(path_qids))
            .order_by(models.AnswerAudit.id.asc())
            .all()
        )
        for ev in rows:
            events_by_hh.setdefault(ev.household_id, []).append(ev)
            replayed_total += 1

    household_rows: list[dict[str, Any]] = []
    counts = {cat: 0 for cat in CATEGORY_ORDER}

    for c in cohort:
        hh_id = c["household_id"]
        values: dict[str, str | None] = {k: v for k, v in (c.get("baseline_values") or {}).items()}
        for pqid in path_qids:
            values.setdefault(pqid, None)

        current_cat = classify_category(qid, values, edge_map)
        trail: list[dict[str, Any]] = []
        last_transition: models.AnswerAudit | None = None

        for ev in events_by_hh.get(hh_id, []):
            before_cat = current_cat
            values[ev.question_id] = ev.new_value
            after_cat = classify_category(qid, values, edge_map)
            changed_cat = after_cat != before_cat
            trail.append(
                {
                    "seq": ev.id,
                    "household_id": ev.household_id,
                    "question_id": ev.question_id,
                    "source": ev.source,
                    "operator": ev.operator,
                    "old_value": ev.old_value,
                    "new_value": ev.new_value,
                    "version": ev.version,
                    "changed_at": ev.changed_at,
                    "category_before": before_cat,
                    "category_after": after_cat,
                    "category_changed": changed_cat,
                }
            )
            if changed_cat:
                # 逐笔推进：最后一次使分类变化的流水即『转入期末状态』的流水。
                current_cat = after_cat
                last_transition = ev

        final_cat = current_cat
        counts[final_cat] += 1
        due_final = locked_is_due(qid, values, edge_map)
        household_rows.append(
            {
                "household_id": hh_id,
                "anon_label": c.get("anon_label"),
                "category": final_cat,
                "category_label": CATEGORY_LABELS[final_cat],
                "due_at_close_replay": due_final,
                "target_question_id": qid,
                "target_answer_value": values.get(qid),
                "baseline_target_answer": (c.get("baseline_values") or {}).get(qid),
                # 题面要求的两项：状态（分类）从未变动时留空（None -> JSON null）
                "last_transition_seq": last_transition.id if last_transition is not None else None,
                "last_transition_source": last_transition.source if last_transition is not None else None,
                "last_transition_at": last_transition.changed_at if last_transition is not None else None,
                "last_transition_operator": last_transition.operator if last_transition is not None else None,
                "last_transition_question_id": (
                    last_transition.question_id if last_transition is not None else None
                ),
                "replayed_event_count": len(trail),
                "transition_trail": trail,
            }
        )

    report = {
        "report_version": 1,
        "batch_no": batch.batch_no,
        "question_id": qid,
        "question_title": lock.get("question_title") or batch.question_title,
        "operator": batch.operator,
        "opened_at": batch.opened_at,
        "closed_at": models.utc_now_iso(),
        "audit_start_seq": start_seq,
        "audit_high_watermark_seq": int(high_water),
        "audit_events_replayed": replayed_total,
        "locked_path": {
            "predecessor_chain": lock.get("predecessor_chain", []),
            "path_question_ids": path_qids,
            "locked_edges": lock.get("locked_edges", []),
        },
        "counts": {
            "total": len(cohort),
            CAT_DUE_UNANSWERED: counts[CAT_DUE_UNANSWERED],
            CAT_DUE_ANSWERED: counts[CAT_DUE_ANSWERED],
            CAT_NOT_RESPONDING: counts[CAT_NOT_RESPONDING],
        },
        "categories": [
            {"code": cat, "label": CATEGORY_LABELS[cat], "count": counts[cat]}
            for cat in CATEGORY_ORDER
        ],
        "households": household_rows,
        "method": (
            "以结批取数时已提交的 answer_audit 流水为准，按流水号升序沿开批锁定路径逐笔回放；"
            "分类口径：不再该答优先归『按规则不再应答』，否则目标题有答案归『该答且已答』，"
            "余下为『该答未答』；last_transition_* 为最后一次使分类落定的流水号与来源，"
            "分类全程未变动时为 null。"
        ),
        "immutable_note": (
            "本报告是结批取数时点的不可变快照；凭批号查询或再次结批均返回本报告，"
            "此后更正/回填、更换跳题规则或重启服务均不改变本报告。"
        ),
    }
    return report


def close_batch(db: Session, batch_no: str) -> dict[str, Any]:
    """结批：已成功 -> 原样返回 stored report（幂等）；open/failed -> 生成并落库。"""
    batch = db.get(models.ClosingBatch, batch_no)
    if batch is None:
        raise ApiError(
            404,
            "CLOSING_BATCH_NOT_FOUND",
            f"收尾批次 {batch_no} 不存在，请先 POST /api/closing/batches/open 开批",
        )

    if batch.status == "closed" and batch.report_json:
        report = json.loads(batch.report_json)
        return {
            "ok": True,
            "reused": True,
            "message": "该批已结批，返回首次结批生成的原报告（幂等，未重新计算）",
            "batch": batch_dict(batch),
            "report": report,
        }

    try:
        report = build_report(db, batch)
    except ApiError as exc:
        _mark_failed(db, batch, exc)
        raise
    except Exception as exc:  # 任何意外都落 failed，允许重试
        _mark_failed(db, batch, exc)
        raise ApiError(
            500,
            "CLOSE_FAILED",
            f"批号 {batch_no} 结批生成报告失败，可稍后重试：{type(exc).__name__}: {exc}",
            details={"batch_no": batch_no, "error_type": type(exc).__name__},
        ) from exc

    report_json = json.dumps(report, ensure_ascii=False)
    batch.report_json = report_json
    batch.report_sha256 = hashlib.sha256(report_json.encode("utf-8")).hexdigest()
    batch.status = "closed"
    batch.closed_at = report["closed_at"]
    batch.last_error = None
    batch.last_failed_at = None
    batch.close_attempts += 1
    db.commit()
    db.refresh(batch)

    return {
        "ok": True,
        "reused": False,
        "message": "结批完成：三分类报告已生成并冻结；重复结批或凭批号查询均返回本报告",
        "batch": batch_dict(batch),
        "report": report,
    }


def _mark_failed(db: Session, batch: models.ClosingBatch, exc: Exception) -> None:
    """把本次失败持久化为 failed（含错误摘要与尝试次数），供重试与复查。"""
    try:
        db.rollback()
    except Exception:
        pass
    b = db.get(models.ClosingBatch, batch.batch_no)
    if b is None:
        return
    b.status = "failed"
    b.last_error = f"{type(exc).__name__}: {exc}"[:1000]
    b.last_failed_at = models.utc_now_iso()
    b.close_attempts += 1
    try:
        db.commit()
    except Exception:
        db.rollback()


# --------------------------------------------------------------------------- #
# 查询 / 列表 / 序列化
# --------------------------------------------------------------------------- #
def batch_dict(b: models.ClosingBatch) -> dict[str, Any]:
    counts = None
    if b.report_json:
        try:
            counts = json.loads(b.report_json).get("counts")
        except json.JSONDecodeError:
            counts = None
    return {
        "batch_no": b.batch_no,
        "question_id": b.question_id,
        "question_title": b.question_title,
        "operator": b.operator,
        "note": b.note,
        "opened_at": b.opened_at,
        "status": b.status,
        "cohort_count": b.cohort_count,
        "audit_start_seq": b.audit_start_seq,
        "close_attempts": b.close_attempts,
        "closed_at": b.closed_at,
        "last_error": b.last_error,
        "last_failed_at": b.last_failed_at,
        "report_sha256": b.report_sha256,
        "has_report": b.report_json is not None,
        "counts": counts,
    }


def get_batch(db: Session, batch_no: str) -> dict[str, Any]:
    batch = db.get(models.ClosingBatch, batch_no)
    if batch is None:
        raise ApiError(404, "CLOSING_BATCH_NOT_FOUND", f"收尾批次 {batch_no} 不存在")
    out: dict[str, Any] = {"ok": True, "batch": batch_dict(batch)}
    try:
        out["lock"] = json.loads(batch.lock_json or "{}")
    except json.JSONDecodeError:
        out["lock"] = None
    if batch.status == "closed" and batch.report_json:
        out["report"] = json.loads(batch.report_json)
        out["report_source"] = "stored"
    elif batch.status == "failed":
        out["hint"] = "上次结批失败，可重新 POST .../close 重试"
    return out


def list_batches(
    db: Session,
    question_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    q = db.query(models.ClosingBatch)
    if question_id:
        q = q.filter(models.ClosingBatch.question_id == question_id)
    if status:
        q = q.filter(models.ClosingBatch.status == status)
    rows = (
        q.order_by(models.ClosingBatch.opened_at.desc(), models.ClosingBatch.batch_no.desc())
        .limit(max(1, min(limit, 500)))
        .all()
    )
    return {"ok": True, "count": len(rows), "batches": [batch_dict(b) for b in rows]}
