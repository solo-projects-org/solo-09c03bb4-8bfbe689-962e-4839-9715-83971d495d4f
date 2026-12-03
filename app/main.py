"""FastAPI 入口：供暖调查跳题规则导入、按题领单、质检更正、凭据回填。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import config, models, seed, services, closing
from app.database import get_db, init_db
from app.domain import ApiError, rules_map
from app.schemas import (
    BackfillIn,
    ClaimIn,
    ClosingOpenIn,
    CorrectIn,
    ImportBundleIn,
    ImportResponsesIn,
    ImportRulesIn,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db = next(get_db())
    try:
        if config.AUTO_SEED and seed.is_empty(db):
            seed.seed_from_data_dir(db)
            print(f"[startup] 已自动导入样例数据：{config.DATA_DIR}", flush=True)
        else:
            print("[startup] 数据库已有数据或未开启 AUTO_SEED，跳过自动装载", flush=True)
    finally:
        db.close()
    yield


app = FastAPI(
    title=config.API_TITLE,
    version=config.API_VERSION,
    description=(
        "供暖调查漏答补访系统：导入跳题规则与匿名答卷（SQLite）；"
        "条件题只依赖一道更早的题，前题该答且命中指定选项才该答；"
        "按题领单并下发回填凭据；质检更正后名单按新答案重算；"
        "回填时校验路径前题领单后是否被改过、本题是否已填。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 试跑/演示环境放开；生产应按调查员前端域名收敛
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "ok": False,
            "error": {"code": exc.code, "message": exc.message, "details": exc.details},
        },
    )


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": config.API_TITLE,
        "version": config.API_VERSION,
        "docs": "/docs",
        "health": "/health",
        "trial": "python scripts/trial.py（或 bash scripts/trial_requests.sh）",
        "closing_trial": "python scripts/closing_trial.py（或 bash scripts/closing_requests.sh）",
    }


@app.get("/health", tags=["meta"])
def health(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"status": "ok", "service": config.API_TITLE, "version": config.API_VERSION, "stats": services.stats(db)}


# --------------------------------------------------------------------------- #
# 元数据
# --------------------------------------------------------------------------- #
@app.get("/api/questions", tags=["metadata"])
def list_questions(db: Session = Depends(get_db)) -> dict[str, Any]:
    questions = db.query(models.Question).order_by(models.Question.order_index.asc(), models.Question.id.asc()).all()
    rules = db.query(models.SkipRule).all()
    rules_by_target = {r.target_question_id: r for r in rules}
    qmap = {q.id: q for q in questions}
    return {
        "count": len(questions),
        "questions": [
            services.question_dict(q, rules_by_target.get(q.id), qmap) for q in questions
        ],
    }


@app.get("/api/skip-rules", tags=["metadata"])
def list_rules(db: Session = Depends(get_db)) -> dict[str, Any]:
    rules = db.query(models.SkipRule).order_by(models.SkipRule.id.asc()).all()
    qmap = {q.id: q for q in db.query(models.Question).all()}
    return {"count": len(rules), "rules": [services.rule_dict(r, qmap) for r in rules]}


# --------------------------------------------------------------------------- #
# 导入（FastAPI 导入跳题规则与匿名答卷 -> SQLite）
# --------------------------------------------------------------------------- #
@app.post("/api/admin/import/rules", tags=["import"])
def import_rules(body: ImportRulesIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    result = services.import_rules(db, body)
    return {"ok": True, "import": result}


@app.post("/api/admin/import/responses", tags=["import"])
def import_responses(body: ImportResponsesIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    result = services.import_responses(db, body)
    return {"ok": True, "import": result}


@app.post("/api/admin/import/bundle", tags=["import"])
def import_bundle(body: ImportBundleIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    result = services.import_bundle(db, body)
    return {"ok": True, "import": result}


@app.post("/api/admin/reset-demo", tags=["import"])
def reset_demo() -> dict[str, Any]:
    if not config.ALLOW_RESET:
        raise ApiError(403, "RESET_DISABLED", "当前环境未开放演示重置（ALLOW_RESET 未开启）")
    return {"ok": True, **seed.reset_demo_database()}


# --------------------------------------------------------------------------- #
# 按题领单 / 名单
# --------------------------------------------------------------------------- #
@app.get("/api/followups/{question_id}/pending", tags=["followup"])
def get_pending(question_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """实时名单预览：该答却未答的户（不生成凭据）。"""
    return {"ok": True, **services.pending_list(db, question_id)}


@app.post("/api/followups/claim", tags=["followup"])
def claim(body: ClaimIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    """调查员按题领单：为名单内每户生成一枚回填凭据与路径快照。"""
    return {"ok": True, **services.claim_list(db, body.question_id, body.investigator)}


@app.get("/api/followups/tickets/{credential}", tags=["followup"])
def ticket_status(credential: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"ok": True, "ticket": services.get_ticket(db, credential)}


# --------------------------------------------------------------------------- #
# 质检更正
# --------------------------------------------------------------------------- #
@app.post("/api/qc/correct", tags=["qc"])
def qc_correct(body: CorrectIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    """质检更正原答；版本递增、审计留痕，后续名单按新答案计算。"""
    return {"ok": True, **services.correct_answer(db, body)}


# --------------------------------------------------------------------------- #
# 凭据回填
# --------------------------------------------------------------------------- #
@app.post("/api/backfill", tags=["backfill"])
def backfill(body: BackfillIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    """凭领单凭据回填；路径前题领单后改过或本题已填一律退回。"""
    return services.backfill(db, body)


# --------------------------------------------------------------------------- #
# 收尾：按题开批 / 结批（三分类不可变报告）
# --------------------------------------------------------------------------- #
@app.post("/api/closing/batches/open", tags=["closing"])
def closing_open(body: ClosingOpenIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    """按题开批：锁定应答未答户、整条跳题路径与答案变更流水起点。"""
    return closing.open_batch(db, body)


@app.post("/api/closing/batches/{batch_no}/close", tags=["closing"])
def closing_close(batch_no: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """结批：沿开批路径逐笔回放流水，输出三分类报告并冻结；已成功则返回原报告。"""
    return closing.close_batch(db, batch_no)


@app.get("/api/closing/batches/{batch_no}", tags=["closing"])
def closing_get(batch_no: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """凭批号查询开批锁定物与（已结批的）原报告。"""
    return closing.get_batch(db, batch_no)


@app.get("/api/closing/batches", tags=["closing"])
def closing_list(
    question_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """列出收尾批次（可按题目/状态过滤），含已结批报告的分类计数。"""
    return closing.list_batches(db, question_id=question_id, status=status, limit=limit)


# --------------------------------------------------------------------------- #
# 核查 / 审计 / 统计
# --------------------------------------------------------------------------- #
@app.get("/api/households/{household_id}/answers", tags=["inspect"])
def household_answers(household_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"ok": True, **services.household_answers(db, household_id)}


@app.get("/api/audit", tags=["inspect"])
def audit(
    household_id: str | None = None,
    question_id: str | None = None,
    limit: int = 200,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"ok": True, **services.audit_list(db, household_id, question_id, limit)}


@app.get("/api/stats", tags=["meta"])
def stats(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"ok": True, "stats": services.stats(db)}


@app.get("/api/debug/due/{question_id}/{household_id}", tags=["inspect"])
def due_preview(
    question_id: str,
    household_id: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """返回某户某题的跳题判定明细（排查用）。"""
    from app.domain import due_explanation

    rules = rules_map(db)
    answers = services._answers_map(db, household_id)  # noqa: SLF001
    return {"ok": True, **due_explanation(question_id, answers, rules)}
