"""FastAPI 请求体模型（响应统一用 dict 序列化，便于附带判定明细）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class OptionIn(BaseModel):
    value: str
    label: str


class QuestionIn(BaseModel):
    id: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=500)
    order_index: int = 0
    qtype: str = "single_choice"
    options: list[OptionIn] = []


class RuleIn(BaseModel):
    target_question_id: str
    predecessor_question_id: str
    trigger_option: str
    note: str | None = None


class HouseholdIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    anon_label: str | None = None


class AnswerIn(BaseModel):
    household_id: str
    question_id: str
    value: str


class ImportRulesIn(BaseModel):
    questions: list[QuestionIn] = []
    rules: list[RuleIn] = []


class ImportResponsesIn(BaseModel):
    households: list[HouseholdIn] = []
    answers: list[AnswerIn] = []


class ImportBundleIn(BaseModel):
    questions: list[QuestionIn] = []
    rules: list[RuleIn] = []
    households: list[HouseholdIn] = []
    answers: list[AnswerIn] = []


class ClaimIn(BaseModel):
    question_id: str
    investigator: str | None = Field(default=None, max_length=128)
    batch_note: str | None = None


class CorrectIn(BaseModel):
    household_id: str
    question_id: str
    value: str
    operator: str | None = "质检员"
    reason: str | None = None


class BackfillIn(BaseModel):
    credential: str = Field(min_length=8)
    value: str
    investigator: str | None = None


class ClosingOpenIn(BaseModel):
    """按题开批：锁定该题当前『该答未答户』、整条跳题路径与变更流水起点。"""

    question_id: str = Field(min_length=1, max_length=32)
    operator: str | None = Field(default=None, max_length=128)
    note: str | None = None


# 供脚本/文档参考的响应示例类型（不强制校验）
JsonDict = dict[str, Any]
