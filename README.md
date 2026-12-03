# 供暖调查 · 跳题规则补访与收尾结批 API（FastAPI + SQLite + Docker Compose）

供暖调查出数前，按跳题规则把“该答却未答”的住户漏答补齐；收尾时按题开批/结批，
分清哪些漏答已补齐、哪些因前题更正退出了应答范围：

- **导入**：用 FastAPI 导入一套跳题规则和匿名答卷，落入 SQLite。
- **跳题判定**：每道条件题只看一道更早的题；前题本身沿路径“该答”，且答案命中规则指定选项，本题才轮到作答（支持链式路径，如 `Q04 ← Q03 ← Q02 ← Q01`）。
- **按题领单**：调查员按题领取补访名单，只列“该答却未答”的匿名户，并为每户、每题生成一枚一次性回填凭据（含领单瞬间的跳题路径快照）。
- **质检更正**：更正原答后，名单始终按最新答案实时重算，并返回受影响条件题的“更正前/后是否该答”。
- **凭据回填**：回填时若跳题路径上任一前题在领单后被改过（版本/值变化），或本题已填，一律 `409` 退回；只改同户路径外无关题（如家庭人数 Q10）不拦截。
- **收尾开批/结批（v1.1 新增）**：按题开批时从同一份已提交数据锁定「应答未答户队列 + 整条跳题路径（含触发选项）+ 答案变更流水起点」；结批以取数时已提交的审计流水为准，沿锁定路径按流水号逐笔回放，把锁定户分为**该答未答 / 该答且已答 / 按规则不再应答**三类并各计户数；逐户附**最后一次转入期末状态的流水号与来源**（状态没变过则两项留空）。报告落库即不可变：凭批号查询或再次结批都返回原报告，之后换规则、改答案、重启均不变；结批失败置 `failed` 可重试，报告生成期间更正与回填照常。
- **留痕**：导入、质检更正、回填、开批、结批全部写入审计/批次表；凭据批次/状态可查。

---

## 1. 题面要求与实现对照

| 题面要求 | 实现 | 验证 |
| --- | --- | --- |
| FastAPI 导入跳题规则与匿名答卷，存 SQLite | `POST /api/admin/import/rules`、`/responses`、`/bundle`；SQLAlchemy + SQLite（WAL、外键开）；样例数据在 `app/data/*.json`，首启自动播种 | `trial.py` 第 2 步；pytest `test_*` |
| 条件题只看一道更早的题，前题该答且答中指定选项才轮到 | `app/domain.py::is_due` 递归判定；`skip_rules.target_question_id` 唯一（一题一规则）；导入校验前题 `order_index` 更小、触发选项合法、无环 | selftest A 组 11 项领域断言 |
| 按题领名单，只列该答未答户，每户附本题回填凭据 | `GET /api/followups/{qid}/pending`（实时预览）、`POST /api/followups/claim`（建批次+凭据+路径快照） | trial 第 4–5 步 |
| 质检更正原答后按新答案出名单 | `POST /api/qc/correct`（版本 +1、审计，响应回带 `audit_id` 流水号）；名单实时重算；响应含 `affected_questions` 前后该答对比 | trial 第 6 步；pytest `test_qc_correction_reshapes_list` |
| 路径任一前题领单后改过 → 退回 | 凭据保存路径快照（值/版本/时间 + SHA256 指纹）；回填逐项比对版本与值，不一致返回 `409 PATH_CHANGED` 并列出被改前题 | trial 第 7 步（HH-010/Q03 v1→v2） |
| 本题已填 → 退回 | 回填前查当前答案/凭据状态，返回 `409 ALREADY_FILLED`；重复回填同样拒绝 | trial 第 10 步 |
| 只改同户无关题仍可回填 | 比对范围仅限跳题链上的前题；Q10 不在任何路径上，更正后 Q04 凭据仍可回填 | trial 第 8–9 步（HH-002/Q10） |
| **按题开批：锁定应答未答户、整条跳题路径、答案变更流水起点** | `POST /api/closing/batches/open`；`app/closing.py::open_batch` 在同一事务内复用 `_pending_households` 锁定队列、固化路径边（target/pred/trigger+中文标签）与每户基线值版本，并以 `MAX(answer_audit.id)` 为 `audit_start_seq`；落 `closing_batches.lock_json` | `closing_trial.py` 第 4 节；pytest `test_open_batch_locks_*`；selftest G2–G6 |
| **结批沿开批路径逐笔回看流水，分三类各计户数** | `POST /api/closing/batches/{批号}/close`；`build_report` 取 `id>起点`、队列户、路径题的审计按 id 升序，用锁定边状态机逐笔回放；三分类 `due_unanswered/due_answered/not_responding`，`counts` 各计 | `closing_trial.py` 第 6 节（1/1/2）；pytest `test_close_three_categories_*`；selftest G9–G13 |
| **逐户附最后一次转入期末状态的流水号和来源；没变过留空** | 每笔回放记录 `category_before/after`；仅分类变化时更新 `last_transition_*`；户行输出 `last_transition_seq`（审计 id）、`last_transition_source`（import/qc_correction/backfill）及时间/操作人/轨迹；全程未变则为 `null` | 同上（HH-020 两项 null；HH-021 末笔为 Q03 更正 63/qc_correction）；churn 回归用例 `test_churn_out_and_back_*` |
| **生成报告期间仍可更正和回填** | 结批只做读回放 + 最后一次短写，不锁答卷/审计；开批后、结批前的 `/api/qc/correct`、`/api/backfill` 全部正常受理并进入回放 | `closing_trial.py` 第 5 节四笔窗口流水；selftest G7–G8 |
| **结批失败可重试** | 任意异常落 `status=failed` + `last_error` + `close_attempts`，返回 `500 CLOSE_FAILED`；再次 close 即重算；成功后 `status=closed` | pytest `test_close_failure_is_retryable_*`（monkeypatch 注入）；selftest G18–G19 |
| **成功后凭批号查询或再次结批返回原报告；换规则/改答案/重启不变** | 报告 JSON（含锁定路径与轨迹）整体存 `report_json` + SHA256；closed 后 close/GET 直接返回存储报告（`reused=true`），绝不重算；新表随 `create_all` 对旧卷自动补建 | pytest `test_reclose_and_query_return_original_report_forever`（含换规则+新会话/新 Client）；真实 uvicorn 杀进程重启后哈希一致（见第 7 节） |
| Docker Compose 拉起 API，附前题更正和结批复查 API 示例 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 SQLite、健康检查、自动播种）；`scripts/closing_requests.sh`（curl+jq，48 断言）与本文第 4.2 节可照抄示例；`scripts/closing_trial.py`（41 断言） | 见第 7 节实测结果 |
| 交付前核对、自测、说明功能/结果/未完成项 | `scripts/selftest.py`（**64 断言**）、`tests/test_flow.py`（12）+ `tests/test_closing.py`（9）共 **21 pytest**、两套 HTTP 试跑脚本 | 已全部实跑 |

## 2. 目录结构

```
/workspace
├── Dockerfile                     # python:3.12-slim + 锁定依赖 + uvicorn
├── docker-compose.yml             # 一键拉起 API，SQLite 放命名卷 /data
├── requirements.txt               # 运行依赖（本机实测版本锁定）
├── requirements-dev.txt           # httpx / pytest（自测用）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                    # FastAPI 路由、异常处理、启动播种
│   ├── config.py                  # 环境变量配置（DB 路径/自动播种/重置开关）
│   ├── database.py                # 引擎、会话、SQLite PRAGMA、建表
│   ├── models.py                  # Question/SkipRule/Household/Answer/AnswerAudit/
│   │                              #   ListBatch/FollowupTicket/ClosingBatch
│   ├── schemas.py                 # Pydantic 请求模型（含 ClosingOpenIn）
│   ├── domain.py                   # 路径链、is_due 递归、快照指纹、变更比对、选项校验
│   ├── closing.py                  # 【新】开批锁定、流水回放、三分类报告、幂等/重试
│   ├── services.py                # 导入/领单/更正/回填/审计/统计业务逻辑
│   ├── seed.py                    # 读取 app/data JSON 装载 / 重置演示库
│   └── data/
│       ├── questions.json          # 11 道供暖调查题（含选项）
│       ├── skip_rules.json         # 7 条跳题规则（每条条件题仅一个前题）
│       └── responses.json          # 10 户匿名答卷、53 条答案（含 4 处刻意漏答）
├── scripts/
│   ├── trial.py                   # 补访端到端试跑 + 45 项断言（纯标准库，系统 python3 可跑）
│   ├── trial_requests.sh          # 可照抄的 curl 试跑请求 + jq 断言（22 项）
│   ├── closing_trial.py           # 【新】收尾开批/结批端到端 + 41 项断言（纯标准库）
│   ├── closing_requests.sh        # 【新】前题更正 + 开批/结批复查 curl 示例 + jq 断言（48 项）
│   ├── selftest.py                # 临时库 + TestClient 交付自测（64 项，含 G 组结批）
│   └── run_dev.sh                 # 本地 uvicorn 启动脚本
└── tests/
    ├── test_flow.py               # pytest 补访端到端套件（12 用例）
    └── test_closing.py            # 【新】pytest 开批/结批套件（9 用例）
```

## 3. 数据与规则模型

- **questions**：题目 id、标题、顺序、题型、选项 JSON（`value/label`）。
- **skip_rules**：`target_question_id` 唯一（保证每题只看一道前题），`predecessor_question_id`、`trigger_option`。
- **households**：匿名户（`HH-001…HH-010`，只有编号与匿名标签，无个人信息）。
- **answers**：一户一题唯一当前答案；`source ∈ {import, qc_correction, backfill}`；每次真实变更 `version+1`、刷新 `updated_at`。
- **answer_audit**：所有答案变更的旧值/新值/来源/操作人/原因/版本/时间。
- **list_batches**：一次按题领单的批次（题、调查员、时间、条数）。
- **followup_tickets**：回填凭据。`credential = bf_ + secrets.token_urlsafe(24)`；`path_snapshot_json` 记录领单时路径上每个前题的 `{question_id, value, version, updated_at}`；`path_fingerprint` 为 `qid=value@version` 串联后的 SHA256 前 32 位；状态 `open/filled/rejected`。

**该答判定（递归）**：

```python
def is_due(qid, answers, rules):
    edge = rules.get(qid)
    if edge is None:          # 无条件题恒该答
        return True
    return is_due(edge.predecessor, answers, rules) \
        and answers.get(edge.predecessor) == edge.trigger_option
```

样例规则链（触发条件）：

```
Q01 供暖方式 ──central──▶ Q02 计费方式 ──meter──▶ Q03 热量表状态 ──faulty──▶ Q04 故障报修
Q01 ──gas──▶ Q05 燃气设备 ──wall_hung──▶ Q06 安检维护
Q01 ──electric──▶ Q07 电暖设备 ──heater──▶ Q08 使用时长
Q10 人数 / Q11 保温改造 / Q12 费用区间：无条件题（其中 Q11 被安排了漏答户）
```

样例漏答分布（也是试跑剧本）：

| 题 | 该答且未答的户 | 设计用途 |
| --- | --- | --- |
| Q04 | HH-002、HH-010 | 主场景：路径最长（3 个前题）；HH-010 用于路径变更拒填，HH-002 用于无关题改动后成功回填 |
| Q06 | HH-006 | 燃气链领单+回填 |
| Q08 | HH-008 | 非法选项 422 → 合法回填 |
| Q11 | HH-009 | 无条件题（空路径快照）领单+回填 |

其余户/题构成“已答但路径不命中”的反例（如 HH-004 的 Q03=normal，Q04 不该答；HH-007 的 Q05=stove，Q06 不该答）。

**回填校验顺序**：凭据存在（404 `CREDENTIAL_INVALID`）→ 答案选项合法（422 `OPTION_INVALID`，不核销凭据）→ 目标题无现有答案且凭据未核销（否则 409 `ALREADY_FILLED`）→ 路径前题快照版本/值全部一致（否则 409 `PATH_CHANGED`，明细列出每个被改前题的快照/当前版本与值）→ 写入答案（`source=backfill`）、写审计、凭据置 `filled`。

> 变更判定以**版本号**为准：质检提交与原值相同的更正视为 no-op（`changed=false`，版本不增）；任何真实更正都使版本 +1，即使改回原值也属于“领单后改过”，旧凭据仍失效——符合题面“改过即退回”。

### 3.1 收尾开批/结批模型（`closing_batches`，v1.1 新增）

- **closing_batches**：一个按题收尾批次一行。`batch_no = CB-<uuid12>` 为主键；`question_id`、`operator`、`note`、`opened_at`；`status ∈ {open, failed, closed}`；`cohort_count`；`audit_start_seq`（开批瞬间 `answer_audit.id` 高水位）；`lock_json`（开批锁定物）；`report_json` + `report_sha256`（结批冻结报告）；`close_attempts`、`closed_at`、`last_error`、`last_failed_at`。
- **开批锁定物 `lock_json`**（同一事务内从同一份已提交数据读出）：
  - `cohort[]`：应答未答户队列（与 `/api/followups/{qid}/pending` 完全同一判定 `_pending_households`，按户号升序），每户含 `baseline_values` / `baseline_versions`（路径各题开批时的值与版本，目标题必为 `null/0`）；
  - `predecessor_chain`：前题链（如 Q04 → `[Q03, Q02, Q01]`）；`path_question_ids`：含目标题的完整路径 `[Q04, Q03, Q02, Q01]`；
  - `locked_edges[]` / `edge_map`：路径上每条规则边固化为 `{target_question_id, predecessor_question_id, trigger_option, trigger_label}`——**结批回放只用开批时的规则边，不读当前规则表**，所以事后换规则不影响报告。
- **结批回放算法**（`app/closing.py::build_report`）：
  1. 取数时点高水位 `audit_high_watermark_seq = MAX(answer_audit.id)`；
  2. 取 `id > audit_start_seq` 且 `household_id ∈ 锁定队列` 且 `question_id ∈ 路径题` 的全部审计，按 `id`（流水号）升序——即“沿开批时的跳题路径逐笔回看”；路径外题（如 Q10）的流水不参与；
  3. 每户从开批基线值出发，逐笔把 `new_value` 压入路径答案，用**锁定边**递归判定 `due`，并按优先级分类：`not_responding`（不再该答，优先）→ `due_answered`（该答且目标题有值）→ `due_unanswered`（该答且目标题空）；
  4. 每笔记录 `{seq, source, operator, old/new_value, version, changed_at, category_before, category_after, category_changed}` 到 `transition_trail`；仅当分类发生变化时刷新 `last_transition_*`——因此户行的 `last_transition_seq/last_transition_source` 是**最后一次使其转入期末状态（最终分类）的流水号与来源**；若窗口内分类从未变动（如全程无相关流水），两项为 `null`（JSON 中即 `null`，复查表显示 `—`）。
- **三类口径与计数**：`counts = {total, due_unanswered, due_answered, not_responding}`，与 `categories[]`（含中文标签）一致，各计户数且合计 = 开批队列户数（队列在开批时冻结，事后新增户不进入本批）。
- **幂等与不可变**：`closed` 后任何 `POST .../close` 或 `GET .../{batch_no}` 都直接反序列化并返回首次 `report_json`（响应 `reused=true` / `report_source=stored`），不再读流水重算；报告自带锁定路径与完整轨迹，事后 `skip_rules` 整表替换、答案继续更正、进程/容器重启（SQLite 命名卷）都不改变它。结批计算为纯读 + 末步一次短写，不阻塞同期更正/回填；异常时落 `failed` + 错误摘要，重试即重新生成（`close_attempts` 累加）。

> 语义细则：若某户先补齐目标题（→该答且已答）、随后路径前题被更正使其不再该答，期末归入**按规则不再应答**，其末笔转态流水是那条前题更正（轨迹中两笔都保留）；若前题更正使户退出后又被改回命中，期末虽回到“该答未答”，但分类确实变动过，末笔流水为改回的那笔（见 pytest `test_churn_out_and_back_records_last_return_transition`）。

## 4. API 一览

交互文档：服务启动后访问 `http://localhost:8000/docs`（OpenAPI）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 + 全局统计 |
| GET | `/api/questions` | 题目（含选项与规则摘要） |
| GET | `/api/skip-rules` | 全部跳题规则（含触发选项中文标签） |
| POST | `/api/admin/import/rules` | 导入题目 + 一套规则（规则整表替换，带完整性校验） |
| POST | `/api/admin/import/responses` | 导入匿名户 + 答卷（同值幂等，异值留审计） |
| POST | `/api/admin/import/bundle` | 一次性导入 `{questions, rules, households, answers}` |
| POST | `/api/admin/reset-demo` | 删表重建并装入样例（试跑重复执行；`ALLOW_RESET=0` 时关闭） |
| GET | `/api/followups/{qid}/pending` | 实时名单：该答未答户 + 跳题路径（不发凭据） |
| POST | `/api/followups/claim` | 按题领单：`{question_id, investigator?}` → 批次 + 每户凭据/快照 |
| GET | `/api/followups/tickets/{credential}` | 查凭据状态与快照 |
| POST | `/api/qc/correct` | 质检更正：`{household_id, question_id, value, operator?, reason?}` |
| POST | `/api/backfill` | 凭据回填：`{credential, value, investigator?}`；响应回带 `audit_id` 流水号 |
| POST | `/api/closing/batches/open` | **按题开批**：`{question_id, operator?, note?}` → 批号 `CB-…` + 锁定队列/路径/流水起点 |
| POST | `/api/closing/batches/{batch_no}/close` | **结批**：逐笔回放生成三分类报告并冻结；已结批再调返回原报告（`reused=true`）；失败 `500 CLOSE_FAILED` 可重试 |
| GET | `/api/closing/batches/{batch_no}` | **凭批号查询**：批次状态 + 开批锁定物 + 已冻结原报告 |
| GET | `/api/closing/batches?question_id=&status=&limit=` | 批次列表（含每批分类计数） |
| GET | `/api/households/{hid}/answers` | 某户当前全部答案 |
| GET | `/api/audit?household_id=&question_id=&limit=` | 变更审计（`id` 即答案变更流水号） |
| GET | `/api/stats` | 题/规则/户/答案/凭据状态/审计/收尾批次计数 |
| GET | `/api/debug/due/{qid}/{hid}` | 某户某题的逐跳判定明细（排查用） |

关键请求/响应示例：

```bash
# 领单（Q04）
curl -s -X POST http://localhost:8000/api/followups/claim \
  -H 'Content-Type: application/json' \
  -d '{"question_id":"Q04","investigator":"王调查员"}'
# → {"ok":true,"batch_id":"B-...","item_count":2,"items":[
#   {"household_id":"HH-002","credential":"bf_...","path_snapshot":[
#      {"question_id":"Q03","value":"faulty","version":1}, ...]}, ...]}

# 质检更正路径前题
curl -s -X POST http://localhost:8000/api/qc/correct \
  -H 'Content-Type: application/json' \
  -d '{"household_id":"HH-010","question_id":"Q03","value":"normal","operator":"质检-李"}'

# 旧凭据回填 → 409 PATH_CHANGED
curl -s -X POST http://localhost:8000/api/backfill \
  -H 'Content-Type: application/json' \
  -d '{"credential":"bf_...","value":"reported"}'
# → {"ok":false,"error":{"code":"PATH_CHANGED",
#     "details":{"changed_predecessors":[{"question_id":"Q03",
#        "snapshot_value":"faulty","snapshot_version":1,
#        "current_value":"normal","current_version":2}]}}}
```

### 4.1 收尾示例：前题更正 → 按题开批 → 结批复查（可照抄）

完整可执行版：`bash scripts/closing_requests.sh`（curl+jq，48 项断言）或
`python3 scripts/closing_trial.py`（纯标准库，41 项断言）。下面是手工照抄的最小链路
（剧本基于种子数据 + 两户导入新户；流水号为本环境 2026-12-03 实跑值）。

```bash
BASE=http://localhost:8000

# ① 按题开批 Q04：锁定 应答未答户 / 整条路径 / 流水起点
curl -s -X POST "$BASE/api/closing/batches/open" \
  -H 'Content-Type: application/json' \
  -d '{"question_id":"Q04","operator":"统计员-赵","note":"2026 供暖季收尾第一批"}'
# → {"ok":true,"batch":{"batch_no":"CB-172a7abf7b66","status":"open","question_id":"Q04",
#     "cohort_count":4,"audit_start_seq":59,"close_attempts":0, ...},
#    "lock":{"question_id":"Q04","predecessor_chain":["Q03","Q02","Q01"],
#            "path_question_ids":["Q04","Q03","Q02","Q01"],
#            "locked_edges":[{"target_question_id":"Q04","predecessor_question_id":"Q03",
#                             "trigger_option":"faulty","trigger_label":"故障/读数异常"}, ...],
#            "cohort":[{"household_id":"HH-002","baseline_values":{"Q04":null,"Q03":"faulty",...},
#                       "baseline_versions":{"Q04":0,"Q03":1,...}}, ...]}}
BNO=CB-172a7abf7b66   # 记住批号，结批/复查都用它
```

开批队列构成为：种子漏答户 `HH-002、HH-010`，外加通过导入接口补入的两户
`HH-020`（Q01=central/Q02=meter/Q03=faulty，Q04 空，全程不再动）与
`HH-021`（同路径基线）。`audit_start_seq=59` = 种子 53 条导入流水 + 新户 6 条流水。

```bash
# ② 前题更正（关键动作）：HH-010 的 Q03 由 faulty 改为 normal
#    → 沿锁定路径 Q04 不再该答，该户结批时归入「按规则不再应答」
curl -s -X POST "$BASE/api/qc/correct" \
  -H 'Content-Type: application/json' \
  -d '{"household_id":"HH-010","question_id":"Q03","value":"normal",
       "operator":"质检-李","reason":"收尾复核：热量表已恢复正常"}'
# → {"changed":true,"answer":{"version":2,"source":"qc_correction",...},
#    "audit":{"audit_id":60,"old_value":"faulty","new_value":"normal","version":2,...},
#    "affected_questions":[{"question_id":"Q04","was_due_before_correction":true,
#       "is_due_after_correction":false,"question_already_answered":false,"pending_after":false}]}

# ③ 漏答补齐（沿用既有领单凭据；HH-002 路径未变，凭据有效）
curl -s -X POST "$BASE/api/backfill" \
  -H 'Content-Type: application/json' \
  -d '{"credential":"bf_<HH-002 的凭据>","value":"pending","investigator":"王调查员"}'
# → {"ok":true,"audit_id":61,"answer":{"question_id":"Q04","value":"pending","source":"backfill"},
#    "ticket":{"status":"filled", ...}}

# ④ HH-021 先补齐 Q04（流水 62/backfill），随后其前题 Q03 也被更正为 normal（流水 63）
#    → 期末虽有 Q04 答案，仍归「按规则不再应答」；末笔转态流水取 63
curl -s -X POST "$BASE/api/qc/correct" \
  -H 'Content-Type: application/json' \
  -d '{"household_id":"HH-021","question_id":"Q03","value":"normal","operator":"质检-李"}'
```

```bash
# ⑤ 结批：以取数时已提交流水为准，沿开批路径逐笔回放，返回三分类报告并冻结
curl -s -X POST "$BASE/api/closing/batches/$BNO/close" | jq '.report'
# {
#   "batch_no": "CB-172a7abf7b66", "question_id": "Q04",
#   "audit_start_seq": 59, "audit_high_watermark_seq": 63, "audit_events_replayed": 4,
#   "locked_path": {"predecessor_chain": ["Q03","Q02","Q01"],
#                   "path_question_ids": ["Q04","Q03","Q02","Q01"],
#                   "locked_edges": [ ...开批固化的三条边... ]},
#   "counts": {"total": 4, "due_unanswered": 1, "due_answered": 1, "not_responding": 2},
#   "categories": [{"code":"due_unanswered","label":"该答未答","count":1},
#                  {"code":"due_answered","label":"该答且已答","count":1},
#                  {"code":"not_responding","label":"按规则不再应答","count":2}],
#   "households": [
#     {"household_id":"HH-002","category":"due_answered","category_label":"该答且已答",
#      "target_answer_value":"pending","last_transition_seq":61,
#      "last_transition_source":"backfill","last_transition_operator":"王调查员",
#      "transition_trail":[{"seq":61,"question_id":"Q04","source":"backfill",
#         "category_before":"due_unanswered","category_after":"due_answered", ...}]},
#     {"household_id":"HH-010","category":"not_responding","category_label":"按规则不再应答",
#      "due_at_close_replay":false,"target_answer_value":null,
#      "last_transition_seq":60,"last_transition_source":"qc_correction",
#      "transition_trail":[{"seq":60,"question_id":"Q03","source":"qc_correction",
#         "old_value":"faulty","new_value":"normal",
#         "category_before":"due_unanswered","category_after":"not_responding", ...}]},
#     {"household_id":"HH-020","category":"due_unanswered","category_label":"该答未答",
#      "last_transition_seq":null,"last_transition_source":null,
#      "transition_trail":[]},
#     {"household_id":"HH-021","category":"not_responding",
#      "target_answer_value":"reported",
#      "last_transition_seq":63,"last_transition_source":"qc_correction",
#      "transition_trail":[{"seq":62,...,"category_after":"due_answered"},
#                          {"seq":63,"question_id":"Q03",...,"category_after":"not_responding"}]}
#   ]
# }
```

```bash
# ⑥ 结批复查：凭批号查询（返回同一原报告 + 开批锁定物）
curl -s "$BASE/api/closing/batches/$BNO" | jq '{status:.batch.status, counts:.report.counts,
  rows:[.report.households[]|{household_id,category,last_transition_seq,last_transition_source}]}'

# ⑦ 再次结批：不重算，直接返回原报告（reused=true，report_sha256 不变）
curl -s -X POST "$BASE/api/closing/batches/$BNO/close" | jq '{reused, sha:.batch.report_sha256}'
# {"reused":true,"sha":"<64 位 SHA256，与首次结批相同>"}

# ⑧ 结批后继续更正/换规则/重启都不影响该报告；失败批次可重试：
#    POST .../close 对 status=failed 的批次重新生成；不存在批号 -> 404 CLOSING_BATCH_NOT_FOUND
curl -s "$BASE/api/closing/batches" | jq '.batches[] | {batch_no,question_id,status,counts}'
```

> 流水号就是 `answer_audit.id`（自增、单调）；`/api/qc/correct` 与 `/api/backfill`
> 的响应现在都回带 `audit_id`，可直接与报告中的 `last_transition_seq` 对账，
> 也可用 `GET /api/audit?household_id=HH-010&question_id=Q03` 逐笔核对。

## 5. 启动方式

### 方式 A：Docker Compose（交付主推）

```bash
docker compose up --build          # 首次构建并启动；首启自动导入样例数据
docker compose ps                  # 健康检查通过后访问
curl http://localhost:8000/health  # {"status":"ok", ...}

# 另开终端跑试跑请求（二选一或都跑）
python3 scripts/trial.py                     # 纯标准库断言版（默认会先 reset 演示库）
bash   scripts/trial_requests.sh             # curl + jq 清单版
```

- 端口：`8000:8000`；SQLite 文件在命名卷 `heating-data` 的 `/data/heating.db`，`docker compose down` 不删卷；加 `-v` 才清空。
- 环境变量：`HEATING_DB_PATH=/data/heating.db`、`AUTO_SEED=1`、`ALLOW_RESET=1`（试跑脚本需要重置接口；生产可置 `ALLOW_RESET=0`）。
- 镜像内自带健康检查（标准库探测 `/health`，不依赖 curl）。
- 若宿主机没有 jq，curl 脚本会提示改用 `closing_trial.py` / `trial.py`。

```bash
# 补访主流程回归（二选一或都跑）
python3 scripts/trial.py                     # 纯标准库断言版（默认会先 reset 演示库）
bash   scripts/trial_requests.sh             # curl + jq 清单版（22 断言）

# 收尾开批/结批专项（本次新增）
python3 scripts/closing_trial.py             # 纯标准库，41 断言，含三分类/幂等/重启语义
bash   scripts/closing_requests.sh           # 前题更正 + 开批/结批复查 curl 示例，48 断言
```

### 方式 B：本地 Python（无 Docker 时）

```bash
# 任选其一准备依赖
python3 -m pip install -r requirements.txt        # 系统 Python（需 pip）
# 或本机已验证的 uv：
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt

bash scripts/run_dev.sh                            # 默认 0.0.0.0:8000，自动播种
python3 scripts/trial.py                           # 补访主流程 45 断言
python3 scripts/closing_trial.py                   # 收尾开批/结批 41 断言
# 交付自测（临时库 + TestClient，不碰开发库）
.venv/bin/python scripts/selftest.py               # 64 断言（A–G 组，G 组为结批）
.venv/bin/python -m pytest tests/ -q               # 21 passed（test_flow 12 + test_closing 9）
```

`trial.py` / `closing_trial.py` 常用参数：`--base http://localhost:8000`、`--no-reset`（保留当前库状态）；也可用环境变量 `API_BASE`。两个 curl 脚本同样支持 `API_BASE=... bash scripts/...sh`。

## 6. 试跑剧本与预期（脚本已自动化断言）

1. `GET /health`；`POST /api/admin/reset-demo` 回到 11 题/7 规则/10 户/53 答案的标准状态；`POST /api/admin/import/bundle` 再导一次（同值 → 53 条 unchanged，验证导入幂等）。
2. `GET /api/followups/Q04/pending` → 恰为 `HH-002、HH-010`，路径 `[Q03,Q02,Q01]`。
3. `POST /claim Q04`（王调查员）→ 2 枚 `bf_` 凭据，快照三前题版本均为 1。
4. Q06/Q08/Q11 名单分别只有 `HH-006/HH-008/HH-009`；Q02 无漏答。
5. 质检把 `HH-010/Q03` 由 `faulty` 更正为 `normal`（版本 1→2）；影响分析显示 Q04 由该答变不该答；Q04 实时名单收缩为仅 `HH-002`。
6. 用 HH-010 旧凭据回填 `reported` → **409 PATH_CHANGED**，明细定位 Q03 v1→v2；HH-010/Q04 仍空。
7. 质检把 `HH-002/Q10`（路径外人数题）`s2→s3`，影响题列表为空；用 HH-002 原凭据回填 Q04=`pending` → **200**，答案来源 `backfill`、凭据 `filled`。
8. 同一凭据再回填 → **409 ALREADY_FILLED**，且成功凭据状态不被覆盖。
9. 重新领 Q04 → 0 户；Q06 回填 `done` 成功；Q08 先提交非法值 → **422 OPTION_INVALID** 且凭据仍 `open`，再提交 `gt8` 成功；Q11（无条件）凭据空路径快照，回填 `yes` 成功。
10. 伪造凭据 → **404 CREDENTIAL_INVALID**；审计接口可查到 Q03 质检事件与 Q04 回填事件；`/api/stats` 核对凭据状态 `filled=4, rejected=1`。

### 6.1 收尾开批/结批剧本（`closing_trial.py` 41 断言 / `closing_requests.sh` 48 断言）

在重置后的标准库上，先用既有接口准备剧本，再走收尾 API：

| 步 | 动作 | 流水号（实跑） | 对分类的影响 |
| --- | --- | --- | --- |
| 0 | `reset-demo` → 11 题/7 规则/10 户/53 答案；首次 `claim Q04` 取 HH-002 凭据 | 审计 1–53 | — |
| 1 | 导入 HH-020、HH-021 的 Q01=central/Q02=meter/Q03=faulty（各 3 条） | 54–59 | 两户进入 Q04 该答未答 |
| 2 | 再次 `claim Q04`（名单 4 户）取 HH-021 凭据 | 无审计 | — |
| 3 | **开批 Q04**：锁定 4 户、路径 `[Q04,Q03,Q02,Q01]`、起点 `audit_start_seq=59` | — | 队列冻结为 {HH-002,HH-010,HH-020,HH-021} |
| 4 | 前题更正 HH-010/Q03 `faulty→normal` | **60 / qc_correction** | HH-010 → 按规则不再应答 |
| 5 | HH-002 凭据回填 Q04=`pending` | **61 / backfill** | HH-002 → 该答且已答 |
| 6 | HH-021 凭据回填 Q04=`reported` | 62 / backfill | HH-021 → 该答且已答（暂时） |
| 7 | 前题更正 HH-021/Q03 `faulty→normal` | **63 / qc_correction** | HH-021 → 按规则不再应答（末笔转态=63） |
| 8 | **结批** | 回放 4 笔 | 计数 **该答未答=1（HH-020，两项留空）/ 该答且已答=1（HH-002，seq=61）/ 不再应答=2（HH-010 seq=60、HH-021 seq=63）** |
| 9 | 凭批号 GET、再次 POST close | — | 均返回同一报告，`reused=true`，SHA256 不变 |
| 10 | 结批后更正 HH-002/Q10、把 HH-010/Q03 改回 `faulty` 再结批；pytest 另把 Q04 触发规则换成 `normal` 并新开会话/Client | 64+ | 原报告逐字段不变 |
| 11 | Q11（无条件题）开批/结批：锁定边为空；异常批号 404 | — | 空路径链恒该答分支覆盖 |

失败重试路径由 `tests/test_closing.py::test_close_failure_is_retryable_and_then_succeeds`
与 selftest G18–G19 覆盖（注入一次 `build_report` 异常 → `500 CLOSE_FAILED` +
`status=failed / close_attempts=1 / last_error` → 恢复后重试 200 + `close_attempts=2`）。

## 7. 实测结果（本环境 2026-12-03 实跑）

| 验证手段 | 命令 | 结果 |
| --- | --- | --- |
| 语法编译 | `.venv/bin/python -m compileall app scripts tests` | OK（含新 `app/closing.py` 与两个新脚本） |
| 交付自测（临时 SQLite + TestClient + 领域断言） | `.venv/bin/python scripts/selftest.py` | **PASS=64 / FAIL=0，退出码 0**（原 A–F 42 项 + 新增 G 组结批 22 项） |
| pytest 套件 | `.venv/bin/python -m pytest tests/ -q` | **21 passed**（`test_flow.py` 12 + 新增 `test_closing.py` 9） |
| 收尾开批/结批 HTTP 端到端（真实 uvicorn） | `/usr/bin/python3 scripts/closing_trial.py --base http://127.0.0.1:8000` | **41 项断言全过，退出码 0**；结批计数 `{total:4, due_unanswered:1, due_answered:1, not_responding:2}`，户级流水号 60/61/空/63 全部核对一致 |
| 前题更正 + 结批复查 curl 清单 | `bash scripts/closing_requests.sh`（curl+jq） | **PASS=48 / FAIL=0，退出码 0** |
| 补访主流程回归（同一服务、改动后） | `/usr/bin/python3 scripts/trial.py` | **45/45 通过，退出码 0**（未受新功能影响） |
| 补访 curl 清单回归 | `bash scripts/trial_requests.sh` | **PASS=22 / FAIL=0，退出码 0** |
| 重启持久性 / 不可变 | 结批后 `pkill` 停掉 uvicorn 再以同一命令、同一 SQLite 文件重启，`GET /api/closing/batches/CB-3e3d2e767493` 并再次 close | 重启后报告规范化哈希 `253ddd422982daa3…` 与批次 `report_sha256` 前缀 `863dcd82ccc574e1…` 均与重启前一致；再次结批 `reused=true`；启动日志显示“数据库已有数据…跳过自动装载” |
| OpenAPI / 文档 | `GET /openapi.json`、`/docs` | **21 个路径**全部注册（新增 4 个 `/api/closing/...`），`/docs` 200；服务版本 `1.1.0`；`/health` 含 `closing_batches/closing_reports` 计数 |
| 真实 HTTP 日志巡检 | 两轮脚本全量请求后的 uvicorn 日志 | 无 ERROR/Traceback/5xx（日志内 404×12、409×4、422×2 均为脚本断言的预期拒绝路径） |
| Compose/Dockerfile 静态校验 | PyYAML 解析 `docker-compose.yml`；核对 `Dockerfile`/`.dockerignore` | YAML 合法，服务/端口/卷/健康检查齐备；`COPY app ./app` 自动包含新 `closing.py`；`.dockerignore` 排除 `.venv/`、`*.db` |

> 关键拒绝路径均拿到真实 HTTP 响应并被脚本断言：补访侧 `PATH_CHANGED`（含被改前题版本明细）、`ALREADY_FILLED`、`OPTION_INVALID`、`CREDENTIAL_INVALID`、导入侧 `QUESTION_NOT_FOUND / TRIGGER_OPTION_INVALID / RULE_ORDER_INVALID / RULE_SELF_REFERENCE`；收尾侧 `CLOSING_BATCH_NOT_FOUND`（查询/结批假批号、对不存在题开批）、`CLOSE_FAILED`（失败重试在 pytest/selftest 中以注入方式验证）。

> 本沙箱初始无 Python 依赖与 Docker：已用 PyPI 下载的 pip wheel 在 `.venv/`（gitignored）中按 `requirements.txt`/`requirements-dev.txt` 锁定版本实装 `fastapi 0.165.0 / uvicorn 0.55.0 / sqlalchemy 2.1.9 / pydantic 2.14.4 / httpx 0.29.0 / pytest 8.4.2`，并用 **Dockerfile 中完全相同的启动命令** `.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` 完成全部真实 HTTP 实测。

## 8. 交付前改动核对（本次收尾结批需求）

- 仓库当前分支 `main`，基线提交为归档初始提交 `ba14e16`（`GSB solo-baseline-… initial: platform archive`）；归档中旧文件在索引里标记删除、现有工程为未跟踪新树，本次所有改动都在工作区，**未做 git commit**（按约定待用户确认后再提交）。
- 本次新增/修改文件：
  - 新增 `app/closing.py`（开批锁定、锁定边递归判定、流水回放状态机、报告组装、幂等结批、失败落盘重试、批次查询/列表）；
  - 修改 `app/models.py`（新增 `ClosingBatch` 表）、`app/schemas.py`（`ClosingOpenIn`）、`app/main.py`（4 个 `/api/closing/batches...` 路由、根提示）、`app/config.py`（版本 `1.0.0 → 1.1.0`）、`app/services.py`（更正/回填响应回带 `audit_id`；`/health` 统计增加 `closing_batches/closing_reports`）；
  - 新增 `tests/test_closing.py`（9 用例）、`scripts/closing_trial.py`（41 断言）、`scripts/closing_requests.sh`（48 断言）；扩展 `scripts/selftest.py`（+G 组 22 项，总计 64）；
  - 更新本 README（对照矩阵、模型与算法、API 表、4.1 可照抄示例、6.1 剧本、第 7 节实测、本节与第 9 节）。
- 兼容性：新表由 `Base.metadata.create_all` 在启动/重置时自动创建，旧命名卷升级无需手工迁移；既有 12 个 pytest、`trial.py` 45 断言、`trial_requests.sh` 22 断言在改动后全部复跑通过；所有新增响应字段均为追加式，不破坏旧客户端。
- 依赖版本仍与 `requirements.txt` / `requirements-dev.txt` 锁定一致（本沙箱在 `.venv/` 实装验证，`.venv/` 已被 `.gitignore`/`.dockerignore` 排除；运行库 `data/heating.db*` 同样被忽略）。
- 真实 uvicorn 全量脚本运行后日志无 error/traceback/5xx；结批后的服务进程已做过杀进程重启验证。

## 9. 未完成项 / 限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：该环境没有 `docker`/`docker compose`/`podman` CLI，也没有 `/var/run/docker.sock`（无 sudo）。已完成 Compose/YAML 解析与 Dockerfile/`.dockerignore` 静态核对，并在本机用与镜像 `CMD` 完全相同的 uvicorn 命令 + 同一套锁定依赖完成全部 HTTP 实测，且验证了 SQLite 文件在进程重启后报告不变；在有 Docker 的机器上按第 5 节 A（`docker compose up --build`）即可拉起，镜像构建需访问 PyPI。
2. **结批为请求内同步生成**：当前批次规模（调查户数级）下回放是少量索引查询 + 纯计算，毫秒级完成；题面“生成报告期间仍可更正和回填”由“不锁业务数据、只冻结本批行”保证。若未来单批达数十万户或报告需复杂导出，可再改为异步任务 + `status=generating` 轮询（表结构已预留 `status/attempts/last_error` 演进空间）。
3. **无登录与角色权限**：调查员/质检员/统计员目前只是请求里的署名标签，凭据为不透明随机串但明文存库（演示尺度）；开批/结批接口也暂无角色鉴权。生产化需加认证、角色（调查员/质检/统计管理员）、凭据哈希存储、HTTPS 与操作鉴权。
4. **无前端页面**：交付物为 API + Swagger 文档 + 可执行试跑脚本与可照抄 curl 示例；开批/结批报告的可视化页面未做（题面要求的是 API 与收尾统计能力）。
5. **导入格式仅 JSON API**：未提供 Excel/CSV 导入与报告导出（如 CSV/PDF）；`app/data` 的 JSON 既是样例也是导入载荷模板（`_comment` 注解行会被装载/试跑脚本过滤）。结批报告目前以 JSON 提供，`report_json` 内已含全部户级轨迹，可直接二次导出。
6. **单机 SQLite、未做并发压测**：已开 WAL 与 `busy_timeout`，适合调查批次规模；多进程/多实例部署应换 PostgreSQL（`HEATING_DATABASE_URL` 已支持切换，但 `ClosingBatch` 的原子状态推进目前依赖单库事务语义）。
7. **重置接口为试跑便利项**：`/api/admin/reset-demo` 会删表重建（含 `closing_batches`），默认在镜像中开放（`ALLOW_RESET=1`）；正式部署请设 `ALLOW_RESET=0` 或移除该路由——注意重置会清掉所有批次与报告，这是演示重置的预期行为。
8. 未添加 GitHub Actions / CI 工作流；自测命令已齐备且零外部服务依赖，可直接接入 CI（`scripts/selftest.py`、`pytest tests/ -q`、两个 HTTP 脚本需先起服务）。
