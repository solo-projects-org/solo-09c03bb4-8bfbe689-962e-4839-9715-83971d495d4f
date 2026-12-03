"""pytest 收尾开批 / 结批套件：锁定物、逐笔回放三分类、流水号来源、
幂等与不可变、失败重试、空队列与无条件题。

运行：.venv/bin/python -m pytest tests/test_closing.py -q
（每个用例经 /api/admin/reset-demo 回到同一套种子数据；库文件独立临时目录。）
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

# 必须在导入 app 之前指定独立测试库
_TMP = tempfile.mkdtemp(prefix="heating-closing-pytest-")
os.environ["HEATING_DB_PATH"] = str(Path(_TMP) / "closing_pytest.db")
os.environ["AUTO_SEED"] = "0"
os.environ["ALLOW_RESET"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.closing as closing_mod  # noqa: E402
from app import models  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import build_demo_bundle  # noqa: E402


@pytest.fixture()
def client() -> TestClient:
    c = TestClient(app)
    r = c.post("/api/admin/reset-demo")
    assert r.status_code == 200, r.text
    return c


def _import_extra_gap_households(client: TestClient) -> None:
    """导入两户 Q04 路径全命中但 Q04 漏答的新户（HH-020 全程不动；HH-021 先补后退）。"""
    r = client.post(
        "/api/admin/import/responses",
        json={
            "households": [
                {"id": "HH-020", "anon_label": "匿名户-020"},
                {"id": "HH-021", "anon_label": "匿名户-021"},
            ],
            "answers": [
                {"household_id": hh, "question_id": "Q01", "value": "central"}
                for hh in ("HH-020", "HH-021")
            ]
            + [
                {"household_id": hh, "question_id": "Q02", "value": "meter"}
                for hh in ("HH-020", "HH-021")
            ]
            + [
                {"household_id": hh, "question_id": "Q03", "value": "faulty"}
                for hh in ("HH-020", "HH-021")
            ],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["import"]["answers_inserted"] == 6


def test_open_batch_locks_cohort_path_and_audit_checkpoint(client: TestClient) -> None:
    r = client.post("/api/closing/batches/open", json={"question_id": "Q04", "operator": "统计员-赵"})
    assert r.status_code == 200, r.text
    body = r.json()
    batch = body["batch"]
    lock = body["lock"]

    assert batch["batch_no"].startswith("CB-")
    assert batch["status"] == "open"
    assert batch["question_id"] == "Q04"
    assert batch["cohort_count"] == 2
    assert batch["audit_start_seq"] == 53  # 种子 53 条答案各一条导入流水
    assert batch["close_attempts"] == 0

    assert [c["household_id"] for c in lock["cohort"]] == ["HH-002", "HH-010"]
    assert lock["predecessor_chain"] == ["Q03", "Q02", "Q01"]
    assert lock["path_question_ids"] == ["Q04", "Q03", "Q02", "Q01"]
    assert [e["target_question_id"] for e in lock["locked_edges"]] == ["Q04", "Q03", "Q02"]
    assert [(e["predecessor_question_id"], e["trigger_option"]) for e in lock["locked_edges"]] == [
        ("Q03", "faulty"),
        ("Q02", "meter"),
        ("Q01", "central"),
    ]
    # 锁定基线：队列户目标题均无答案，路径前题版本均为 1
    h2 = next(c for c in lock["cohort"] if c["household_id"] == "HH-002")
    assert h2["baseline_values"]["Q04"] is None
    assert h2["baseline_versions"]["Q03"] == 1
    assert h2["baseline_values"]["Q03"] == "faulty"

    # 不存在的题开批 -> 404
    r = client.post("/api/closing/batches/open", json={"question_id": "Q99"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND"


def test_close_three_categories_records_last_transition_seq_and_source(client: TestClient) -> None:
    # 先领 Q04 取得 HH-002 凭据（种子两户）
    claim1 = client.post("/api/followups/claim", json={"question_id": "Q04", "investigator": "王"})
    c2 = next(i["credential"] for i in claim1.json()["items"] if i["household_id"] == "HH-002")

    _import_extra_gap_households(client)

    # 导入后再领一次，取得 HH-021 凭据（此时四户均在名单）
    claim2 = client.post("/api/followups/claim", json={"question_id": "Q04", "investigator": "王"})
    items2 = {i["household_id"]: i["credential"] for i in claim2.json()["items"]}
    assert set(items2) == {"HH-002", "HH-010", "HH-020", "HH-021"}
    c21 = items2["HH-021"]

    opened = client.post("/api/closing/batches/open", json={"question_id": "Q04"}).json()
    no = opened["batch"]["batch_no"]
    start = opened["batch"]["audit_start_seq"]
    assert start == 59  # 53 种子 + 6 新户答案流水

    # 窗口动作 1：前题更正 HH-010/Q03 faulty->normal -> 退出应答范围
    a10 = client.post(
        "/api/qc/correct",
        json={"household_id": "HH-010", "question_id": "Q03", "value": "normal", "operator": "质检-李"},
    ).json()["audit"]["audit_id"]
    # 窗口动作 2：HH-002 凭据补齐 Q04
    a2 = client.post("/api/backfill", json={"credential": c2, "value": "pending", "investigator": "王"})
    assert a2.status_code == 200, a2.text
    a2_seq = a2.json()["audit_id"]
    # 窗口动作 3：HH-021 先补齐 Q04
    b21 = client.post("/api/backfill", json={"credential": c21, "value": "reported", "investigator": "王"})
    assert b21.status_code == 200, b21.text
    a21_seq = b21.json()["audit_id"]
    # 窗口动作 4：HH-021 前题再更正 -> 最终退出范围（最后一次分类落定是该更正）
    a21c = client.post(
        "/api/qc/correct",
        json={"household_id": "HH-021", "question_id": "Q03", "value": "normal", "operator": "质检-李"},
    ).json()["audit"]["audit_id"]

    assert all(seq > start for seq in (a10, a2_seq, a21_seq, a21c))

    closed = client.post(f"/api/closing/batches/{no}/close")
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["reused"] is False
    rep = body["report"]

    assert rep["counts"] == {
        "total": 4,
        "due_unanswered": 1,      # HH-020 全程无变更
        "due_answered": 1,        # HH-002 补齐
        "not_responding": 2,      # HH-010、HH-021 前题更正退出
    }
    assert {c["code"]: c["count"] for c in rep["categories"]} == {
        "due_unanswered": 1,
        "due_answered": 1,
        "not_responding": 2,
    }
    assert rep["audit_events_replayed"] == 4
    assert rep["audit_high_watermark_seq"] == a21c

    rows = {h["household_id"]: h for h in rep["households"]}
    assert list(rows) == ["HH-002", "HH-010", "HH-020", "HH-021"]  # 按户号稳定排序

    h2 = rows["HH-002"]
    assert h2["category"] == "due_answered" and h2["category_label"] == "该答且已答"
    assert h2["target_answer_value"] == "pending"
    assert h2["last_transition_seq"] == a2_seq
    assert h2["last_transition_source"] == "backfill"
    assert h2["last_transition_operator"] == "王"
    assert len(h2["transition_trail"]) == 1
    assert h2["transition_trail"][0]["category_before"] == "due_unanswered"
    assert h2["transition_trail"][0]["category_after"] == "due_answered"

    h10 = rows["HH-010"]
    assert h10["category"] == "not_responding" and h10["category_label"] == "按规则不再应答"
    assert h10["due_at_close_replay"] is False
    assert h10["last_transition_seq"] == a10
    assert h10["last_transition_source"] == "qc_correction"

    h20 = rows["HH-020"]
    assert h20["category"] == "due_unanswered" and h20["category_label"] == "该答未答"
    assert h20["last_transition_seq"] is None
    assert h20["last_transition_source"] is None
    assert h20["last_transition_at"] is None
    assert h20["replayed_event_count"] == 0 and h20["transition_trail"] == []

    h21 = rows["HH-021"]
    assert h21["category"] == "not_responding"
    # 虽已补齐 Q04，但期末沿锁定路径不再该答 -> 归退出类；末笔转态流水是 Q03 更正
    assert h21["target_answer_value"] == "reported"
    assert h21["last_transition_seq"] == a21c
    assert h21["last_transition_source"] == "qc_correction"
    assert [t["seq"] for t in h21["transition_trail"]] == [a21_seq, a21c]
    assert [t["category_after"] for t in h21["transition_trail"]] == [
        "due_answered", "not_responding",
    ]

    # 报告自带开批路径锁定，且批号/状态落库
    assert rep["locked_path"]["predecessor_chain"] == ["Q03", "Q02", "Q01"]
    assert body["batch"]["status"] == "closed"
    assert body["batch"]["close_attempts"] == 1
    assert len(body["batch"]["report_sha256"]) == 64


def test_churn_out_and_back_records_last_return_transition(client: TestClient) -> None:
    """前题更正使户退出、再次更正回命中：期末仍『该答未答』，但分类变动过，
    最后一次转回的流水号/来源仍须附上（只有全程分类未变才留空）。"""
    _import_extra_gap_households(client)  # HH-020、HH-021
    # 再导一户 HH-022 做退出-回归 churn
    r = client.post(
        "/api/admin/import/responses",
        json={"households": [{"id": "HH-022", "anon_label": "匿名户-022"}], "answers": [
            {"household_id": "HH-022", "question_id": "Q01", "value": "central"},
            {"household_id": "HH-022", "question_id": "Q02", "value": "meter"},
            {"household_id": "HH-022", "question_id": "Q03", "value": "faulty"},
        ]},
    )
    assert r.status_code == 200, r.text

    no = client.post("/api/closing/batches/open", json={"question_id": "Q04"}).json()["batch"]["batch_no"]
    t1 = client.post("/api/qc/correct", json={
        "household_id": "HH-022", "question_id": "Q03", "value": "normal", "operator": "质检-李"}).json()["audit"]["audit_id"]
    t2 = client.post("/api/qc/correct", json={
        "household_id": "HH-022", "question_id": "Q03", "value": "faulty", "operator": "质检-王"}).json()["audit"]["audit_id"]

    rep = client.post(f"/api/closing/batches/{no}/close").json()["report"]
    row = next(h for h in rep["households"] if h["household_id"] == "HH-022")
    assert row["category"] == "due_unanswered"
    assert row["last_transition_seq"] == t2 and row["last_transition_source"] == "qc_correction"
    assert row["last_transition_operator"] == "质检-王"
    assert [t["seq"] for t in row["transition_trail"]] == [t1, t2]
    assert [t["category_after"] for t in row["transition_trail"]] == [
        "not_responding", "due_unanswered",
    ]
    # 队列共 5 户：种子 HH-002/HH-010 与导入的 HH-020/HH-021 全程未动，
    # HH-022 退出后又转回 -> 期末全部仍为『该答未答』
    assert rep["counts"]["due_unanswered"] == 5
    assert rep["counts"]["not_responding"] == 0
    assert rep["counts"]["total"] == 5


def test_reclose_and_query_return_original_report_forever(client: TestClient) -> None:
    opened = client.post("/api/closing/batches/open", json={"question_id": "Q04"}).json()
    no = opened["batch"]["batch_no"]
    client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03", "value": "normal", "operator": "质检-李"})
    first = client.post(f"/api/closing/batches/{no}/close").json()
    assert first["reused"] is False
    report1 = first["report"]
    sha1 = first["batch"]["report_sha256"]

    # 再次结批 -> 原报告
    again = client.post(f"/api/closing/batches/{no}/close").json()
    assert again["reused"] is True
    assert again["report"] == report1
    assert again["batch"]["report_sha256"] == sha1
    # 凭批号查询 -> 原报告
    got = client.get(f"/api/closing/batches/{no}").json()
    assert got["batch"]["status"] == "closed"
    assert got["report"] == report1 and got["report_source"] == "stored"
    assert got["lock"]["question_id"] == "Q04"
    assert [c["household_id"] for c in got["lock"]["cohort"]] == ["HH-002", "HH-010"]

    # 结批之后继续更正/回填、甚至更换跳题规则，都不得改变原报告
    client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03", "value": "faulty", "operator": "质检-王"})
    client.post("/api/qc/correct", json={
        "household_id": "HH-002", "question_id": "Q10", "value": "s3", "operator": "质检-王"})
    bundle = build_demo_bundle().model_dump()
    for rule in bundle["rules"]:
        if rule["target_question_id"] == "Q04":
            rule["trigger_option"] = "normal"  # 后续换规则：Q04 改由 Q03==normal 触发
    assert client.post("/api/admin/import/bundle", json=bundle).status_code == 200

    after = client.post(f"/api/closing/batches/{no}/close").json()
    assert after["reused"] is True
    assert after["report"] == report1
    assert after["batch"]["report_sha256"] == sha1
    assert client.get(f"/api/closing/batches/{no}").json()["report"] == report1

    # 模拟重启：新数据库会话与新 TestClient 读到的仍是同一份冻结报告
    db = SessionLocal()
    try:
        row = db.get(models.ClosingBatch, no)
        assert row is not None and row.status == "closed"
        assert json.loads(row.report_json) == report1
        assert row.report_sha256 == sha1
    finally:
        db.close()
    restarted = TestClient(app)
    got2 = restarted.get(f"/api/closing/batches/{no}")
    assert got2.status_code == 200 and got2.json()["report"] == report1


def test_close_failure_is_retryable_and_then_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    no = client.post("/api/closing/batches/open", json={"question_id": "Q04"}).json()["batch"]["batch_no"]
    real_build = closing_mod.build_report
    calls = {"n": 0}

    def flaky(db, batch):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected close failure")
        return real_build(db, batch)

    monkeypatch.setattr(closing_mod, "build_report", flaky)
    r = client.post(f"/api/closing/batches/{no}/close")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "CLOSE_FAILED"
    assert "injected close failure" in r.json()["error"]["message"]

    g = client.get(f"/api/closing/batches/{no}").json()["batch"]
    assert g["status"] == "failed"
    assert g["close_attempts"] == 1
    assert "injected close failure" in (g["last_error"] or "")
    assert g["last_failed_at"]

    monkeypatch.setattr(closing_mod, "build_report", real_build)
    r2 = client.post(f"/api/closing/batches/{no}/close")
    assert r2.status_code == 200, r2.text
    assert r2.json()["reused"] is False
    assert r2.json()["report"]["counts"] == {
        "total": 2, "due_unanswered": 2, "due_answered": 0, "not_responding": 0,
    }
    g2 = client.get(f"/api/closing/batches/{no}").json()["batch"]
    assert g2["status"] == "closed" and g2["close_attempts"] == 2
    assert g2["last_error"] is None

    # 成功后再结批走幂等，不调用 build_report（计数不再增加尝试）
    r3 = client.post(f"/api/closing/batches/{no}/close")
    assert r3.status_code == 200 and r3.json()["reused"] is True
    assert client.get(f"/api/closing/batches/{no}").json()["batch"]["close_attempts"] == 2


def test_open_zero_cohort_closes_empty_report(client: TestClient) -> None:
    # Q02 在种子数据中无该答未答户
    opened = client.post("/api/closing/batches/open", json={"question_id": "Q02"}).json()
    no = opened["batch"]["batch_no"]
    assert opened["batch"]["cohort_count"] == 0
    assert opened["lock"]["cohort"] == []
    assert opened["lock"]["predecessor_chain"] == ["Q01"]

    closed = client.post(f"/api/closing/batches/{no}/close")
    assert closed.status_code == 200, closed.text
    rep = closed.json()["report"]
    assert rep["counts"] == {"total": 0, "due_unanswered": 0, "due_answered": 0, "not_responding": 0}
    assert rep["households"] == [] and rep["audit_events_replayed"] == 0
    # 空报告同样冻结、可重复查询/结批
    assert client.post(f"/api/closing/batches/{no}/close").json()["report"] == rep
    assert client.get(f"/api/closing/batches/{no}").json()["report"] == rep


def test_unconditional_question_closing_with_backfill(client: TestClient) -> None:
    claim = client.post("/api/followups/claim", json={"question_id": "Q11"}).json()
    c11 = next(i["credential"] for i in claim["items"] if i["household_id"] == "HH-009")

    opened = client.post("/api/closing/batches/open", json={"question_id": "Q11"}).json()
    no = opened["batch"]["batch_no"]
    assert [c["household_id"] for c in opened["lock"]["cohort"]] == ["HH-009"]
    assert opened["lock"]["path_question_ids"] == ["Q11"]
    assert opened["lock"]["locked_edges"] == []  # 无条件题没有规则边

    bf = client.post("/api/backfill", json={"credential": c11, "value": "yes"})
    assert bf.status_code == 200, bf.text
    seq = bf.json()["audit_id"]

    rep = client.post(f"/api/closing/batches/{no}/close").json()["report"]
    assert rep["counts"] == {"total": 1, "due_unanswered": 0, "due_answered": 1, "not_responding": 0}
    row = rep["households"][0]
    assert row["household_id"] == "HH-009" and row["category"] == "due_answered"
    assert row["last_transition_seq"] == seq and row["last_transition_source"] == "backfill"


def test_batch_list_filters_and_404s(client: TestClient) -> None:
    b4 = client.post("/api/closing/batches/open", json={"question_id": "Q04"}).json()["batch"]["batch_no"]
    b11 = client.post("/api/closing/batches/open", json={"question_id": "Q11"}).json()["batch"]["batch_no"]

    lst = client.get("/api/closing/batches").json()
    assert lst["count"] >= 2
    assert {b["batch_no"] for b in lst["batches"]} >= {b4, b11}

    q4 = client.get("/api/closing/batches", params={"question_id": "Q04"}).json()
    assert all(b["question_id"] == "Q04" for b in q4["batches"])
    assert {b["batch_no"] for b in q4["batches"]} == {b4}

    opened = client.get("/api/closing/batches", params={"status": "open"}).json()
    assert all(b["status"] == "open" for b in opened["batches"])

    client.post(f"/api/closing/batches/{b4}/close")
    closed_q4 = client.get("/api/closing/batches", params={"question_id": "Q04", "status": "closed"}).json()
    assert [b["batch_no"] for b in closed_q4["batches"]] == [b4]
    assert closed_q4["batches"][0]["counts"]["total"] == 2

    assert client.get("/api/closing/batches/CB-does-not-exist").status_code == 404
    r = client.post("/api/closing/batches/CB-does-not-exist/close")
    assert r.status_code == 404 and r.json()["error"]["code"] == "CLOSING_BATCH_NOT_FOUND"


def test_stats_include_closing_counters(client: TestClient) -> None:
    client.post("/api/closing/batches/open", json={"question_id": "Q04"})
    st = client.get("/health").json()["stats"]
    assert st["closing_batches"] >= 1
    assert st["closing_reports"] == 0
    no = client.get("/api/closing/batches", params={"question_id": "Q04"}).json()["batches"][0]["batch_no"]
    client.post(f"/api/closing/batches/{no}/close")
    st2 = client.get("/health").json()["stats"]
    assert st2["closing_batches"] >= 1 and st2["closing_reports"] >= 1
