"""pytest 端到端测试：每个用例通过 /api/admin/reset-demo 回到同一套种子数据。

运行：.venv/bin/python -m pytest tests/ -q
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

# 必须在导入 app 之前指定独立测试库
_TMP = tempfile.mkdtemp(prefix="heating-pytest-")
os.environ["HEATING_DB_PATH"] = str(Path(_TMP) / "pytest.db")
os.environ["AUTO_SEED"] = "0"
os.environ["ALLOW_RESET"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture()
def client() -> TestClient:
    c = TestClient(app)
    r = c.post("/api/admin/reset-demo")
    assert r.status_code == 200, r.text
    return c


def test_health_and_seed_stats(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    stats = r.json()["stats"]
    assert (stats["questions"], stats["skip_rules"], stats["households"], stats["answers"]) == (
        11, 7, 10, 53,
    )


def test_metadata_skip_chain(client: TestClient) -> None:
    rules = client.get("/api/skip-rules").json()["rules"]
    assert len(rules) == 7
    by_target = {r["target_question_id"]: r for r in rules}
    assert by_target["Q04"]["predecessor_question_id"] == "Q03"
    assert by_target["Q04"]["trigger_option"] == "faulty"
    qs = {q["id"]: q for q in client.get("/api/questions").json()["questions"]}
    assert qs["Q04"]["conditional"] is True
    assert qs["Q10"]["conditional"] is False


def test_pending_lists_match_seed_gaps(client: TestClient) -> None:
    q04 = client.get("/api/followups/Q04/pending").json()
    assert q04["skip_path"] == ["Q03", "Q02", "Q01"]
    assert {p["household_id"] for p in q04["pending"]} == {"HH-002", "HH-010"}
    assert [p["household_id"] for p in client.get("/api/followups/Q06/pending").json()["pending"]] == ["HH-006"]
    assert [p["household_id"] for p in client.get("/api/followups/Q08/pending").json()["pending"]] == ["HH-008"]
    assert [p["household_id"] for p in client.get("/api/followups/Q11/pending").json()["pending"]] == ["HH-009"]
    assert client.get("/api/followups/Q02/pending").json()["pending_count"] == 0


def test_claim_attaches_credentials_and_snapshot(client: TestClient) -> None:
    r = client.post("/api/followups/claim", json={"question_id": "Q04", "investigator": "测试员"})
    assert r.status_code == 200
    body = r.json()
    assert body["item_count"] == 2
    for item in body["items"]:
        assert item["credential"].startswith("bf_")
        assert [s["question_id"] for s in item["path_snapshot"]] == ["Q03", "Q02", "Q01"]
        assert all(s["version"] == 1 for s in item["path_snapshot"])
    assert client.post("/api/followups/claim", json={"question_id": "NOPE"}).status_code == 404


def test_qc_correction_reshapes_list(client: TestClient) -> None:
    r = client.post("/api/qc/correct", json={
        "household_id": "HH-010", "question_id": "Q03",
        "value": "normal", "operator": "质检",
    })
    assert r.status_code == 200
    assert r.json()["answer"]["version"] == 2
    impact = {a["question_id"]: a for a in r.json()["affected_questions"]}
    assert impact["Q04"]["was_due_before_correction"] is True
    assert impact["Q04"]["is_due_after_correction"] is False
    pending = client.get("/api/followups/Q04/pending").json()
    assert [p["household_id"] for p in pending["pending"]] == ["HH-002"]


def test_path_changed_credential_rejected(client: TestClient) -> None:
    claim = client.post("/api/followups/claim", json={"question_id": "Q04"}).json()
    c10 = next(i["credential"] for i in claim["items"] if i["household_id"] == "HH-010")
    client.post("/api/qc/correct", json={"household_id": "HH-010", "question_id": "Q03", "value": "normal"})
    r = client.post("/api/backfill", json={"credential": c10, "value": "reported"})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PATH_CHANGED"
    changed = err["details"]["changed_predecessors"]
    assert changed[0]["question_id"] == "Q03"
    assert (changed[0]["snapshot_version"], changed[0]["current_version"]) == (1, 2)
    # 被退回后目标题仍为空
    answers = client.get("/api/households/HH-010/answers").json()["answers"]
    assert not [a for a in answers if a["question_id"] == "Q04"]


def test_unrelated_question_change_allows_backfill(client: TestClient) -> None:
    claim = client.post("/api/followups/claim", json={"question_id": "Q04"}).json()
    c2 = next(i["credential"] for i in claim["items"] if i["household_id"] == "HH-002")
    r = client.post("/api/qc/correct", json={"household_id": "HH-002", "question_id": "Q10", "value": "s3"})
    assert r.json()["affected_questions"] == []
    r = client.post("/api/backfill", json={"credential": c2, "value": "pending"})
    assert r.status_code == 200, r.text
    assert r.json()["answer"]["source"] == "backfill"
    assert r.json()["ticket"]["status"] == "filled"


def test_duplicate_backfill_already_filled(client: TestClient) -> None:
    claim = client.post("/api/followups/claim", json={"question_id": "Q04"}).json()
    c2 = next(i["credential"] for i in claim["items"] if i["household_id"] == "HH-002")
    assert client.post("/api/backfill", json={"credential": c2, "value": "pending"}).status_code == 200
    r = client.post("/api/backfill", json={"credential": c2, "value": "reported"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ALREADY_FILLED"
    # 成功凭据状态不被重复尝试覆盖
    ticket = client.get(f"/api/followups/tickets/{c2}").json()["ticket"]
    assert ticket["status"] == "filled"


def test_invalid_option_and_bad_credential(client: TestClient) -> None:
    c8 = client.post("/api/followups/claim", json={"question_id": "Q08"}).json()["items"][0]["credential"]
    r = client.post("/api/backfill", json={"credential": c8, "value": "bogus"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "OPTION_INVALID"
    assert client.get(f"/api/followups/tickets/{c8}").json()["ticket"]["status"] == "open"
    assert client.post("/api/backfill", json={"credential": c8, "value": "gt8"}).status_code == 200
    r = client.post("/api/backfill", json={"credential": "bf_nope_0000000000000000", "value": "yes"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "CREDENTIAL_INVALID"


def test_unconditional_question_backfill(client: TestClient) -> None:
    c11 = client.post("/api/followups/claim", json={"question_id": "Q11"}).json()
    item = next(i for i in c11["items"] if i["household_id"] == "HH-009")
    assert item["path_snapshot"] == []
    r = client.post("/api/backfill", json={"credential": item["credential"], "value": "yes"})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_import_validation_rejects_bad_rules(client: TestClient) -> None:
    r = client.post("/api/admin/import/rules", json={
        "questions": [{"id": "QA", "title": "A", "options": [{"value": "yes", "label": "是"}]}],
        "rules": [{"target_question_id": "QB", "predecessor_question_id": "QA", "trigger_option": "yes"}],
    })
    assert r.status_code == 422 and r.json()["error"]["code"] == "QUESTION_NOT_FOUND"
    # 失败的整表替换不应破坏既有规则
    assert client.get("/api/skip-rules").json()["count"] == 7


def test_audit_trail_records_correction_and_backfill(client: TestClient) -> None:
    claim = client.post("/api/followups/claim", json={"question_id": "Q04"}).json()
    c10 = next(i["credential"] for i in claim["items"] if i["household_id"] == "HH-010")
    client.post("/api/qc/correct", json={"household_id": "HH-010", "question_id": "Q03", "value": "normal"})
    client.post("/api/backfill", json={"credential": c10, "value": "reported"})  # 被拒
    audit = client.get("/api/audit?household_id=HH-010&question_id=Q03").json()["audit"]
    assert any(e["source"] == "qc_correction" and e["old_value"] == "faulty"
               and e["new_value"] == "normal" for e in audit)
