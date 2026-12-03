"""ORM 模型：题目、跳题规则、匿名户、答卷（当前值）、更正审计、领单批次、回填凭据、收尾结批。"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utc_now_iso() -> str:
    """统一的 UTC ISO-8601 时间戳（带微秒，便于比较先后）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Question(Base):
    __tablename__ = "questions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(500))
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    qtype: Mapped[str] = mapped_column(String(32), default="single_choice")
    # 选项 JSON：[{"value": "central", "label": "集中供暖"}]
    options_json: Mapped[str] = mapped_column(Text, default="[]")
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    rule: Mapped["SkipRule | None"] = relationship(
        back_populates="target_question", uselist=False,
        foreign_keys="SkipRule.target_question_id",
    )


class SkipRule(Base):
    """跳题规则：target 这道条件题只看 predecessor 这一道更早的题；
    仅当前题按路径该答且答案 == trigger_option 时，target 才轮到作答。"""

    __tablename__ = "skip_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_question_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("questions.id"), unique=True, index=True
    )
    predecessor_question_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("questions.id"), index=True
    )
    trigger_option: Mapped[str] = mapped_column(String(128))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    target_question: Mapped[Question] = relationship(
        back_populates="rule", foreign_keys=[target_question_id]
    )


class Household(Base):
    """匿名答卷户：只有匿名编号，不存姓名/联系方式。"""

    __tablename__ = "households"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    anon_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)


class Answer(Base):
    """每户每题的当前答案（一户一题唯一）。

    version 每次真实变更 +1；updated_at 同步刷新，是凭据失效判定的依据之一。
    """

    __tablename__ = "answers"
    __table_args__ = (
        UniqueConstraint("household_id", "question_id", name="uq_answer_household_question"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("households.id"), index=True
    )
    question_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("questions.id"), index=True
    )
    value: Mapped[str] = mapped_column(Text)
    # import=导入的原始答卷；qc_correction=质检更正；backfill=调查员凭据回填
    source: Mapped[str] = mapped_column(String(32), default="import")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)
    updated_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AnswerAudit(Base):
    """答案变更审计：导入更新、质检更正、回填都留痕。"""

    __tablename__ = "answer_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(String(64), index=True)
    question_id: Mapped[str] = mapped_column(String(32), index=True)
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32))
    operator: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer)
    changed_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)


class ListBatch(Base):
    """一次按题领单产生的批次。"""

    __tablename__ = "list_batches"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    question_id: Mapped[str] = mapped_column(String(32), index=True)
    investigator: Mapped[str] = mapped_column(String(128), default="未署名调查员")
    issued_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)
    item_count: Mapped[int] = mapped_column(Integer, default=0)


class FollowupTicket(Base):
    """补访凭据：领单时为『该答未答』的每户每题生成一枚，随名单下发。

    path_snapshot_json 记录领单瞬间跳题路径上全部前题的 (值, 版本, 更新时间)
    与指纹；回填时逐项比对，任一前题版本/内容变化即判定凭据失效。
    """

    __tablename__ = "followup_tickets"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    credential: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    batch_id: Mapped[str] = mapped_column(String(40), ForeignKey("list_batches.id"), index=True)
    question_id: Mapped[str] = mapped_column(String(32), index=True)
    household_id: Mapped[str] = mapped_column(String(64), index=True)
    investigator: Mapped[str] = mapped_column(String(128))
    issued_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)
    # open / filled / rejected
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    path_snapshot_json: Mapped[str] = mapped_column(Text, default="[]")
    path_fingerprint: Mapped[str] = mapped_column(String(128), default="")
    filled_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    backfill_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    reject_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class ClosingBatch(Base):
    """按题收尾批次（开批锁定 -> 结批生成不可变三分类报告）。

    开批时把『该答未答户』队列、整条跳题路径（含触发选项）与答案变更流水
    起点（answer_audit 最大 id）写入 lock_json；结批时只回放流水起点之后、
    队列户在锁定路径上的审计，生成三分类报告并整体写入 report_json。
    报告一旦落库即为不可变快照：凭批号查询或再次结批都返回同一份，
    之后换规则、改答案、重启服务均不改变。结批失败置 status=failed 并记录
    last_error，允许重试；成功后 status=closed，不再重算。
    """

    __tablename__ = "closing_batches"

    batch_no: Mapped[str] = mapped_column(String(40), primary_key=True)  # CB-<hex12>
    question_id: Mapped[str] = mapped_column(String(32), index=True)
    question_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    operator: Mapped[str] = mapped_column(String(128), default="统计员")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    opened_at: Mapped[str] = mapped_column(String(40), default=utc_now_iso)
    # open=已开批待结批；failed=上次结批失败可重试；closed=报告已生成且不可变
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    cohort_count: Mapped[int] = mapped_column(Integer, default=0)
    # 开批瞬间 answer_audit.id 的高水位；回放只看 id > audit_start_seq 的流水
    audit_start_seq: Mapped[int] = mapped_column(Integer, default=0)
    lock_json: Mapped[str] = mapped_column(Text, default="{}")
    report_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    report_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    close_attempts: Mapped[int] = mapped_column(Integer, default=0)
    closed_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_failed_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
