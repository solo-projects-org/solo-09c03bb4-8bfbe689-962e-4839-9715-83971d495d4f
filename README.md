# 供暖调查 · 跳题规则补访 API（FastAPI + SQLite + Docker Compose）

供暖调查出数前，按跳题规则把“该答却未答”的住户漏答补齐：

- **导入**：用 FastAPI 导入一套跳题规则和匿名答卷，落入 SQLite。
- **跳题判定**：每道条件题只看一道更早的题；前题本身沿路径“该答”，且答案命中规则指定选项，本题才轮到作答（支持链式路径，如 `Q04 ← Q03 ← Q02 ← Q01`）。
- **按题领单**：调查员按题领取补访名单，只列“该答却未答”的匿名户，并为每户、每题生成一枚一次性回填凭据（含领单瞬间的跳题路径快照）。
- **质检更正**：更正原答后，名单始终按最新答案实时重算，并返回受影响条件题的“更正前/后是否该答”。
- **凭据回填**：回填时若跳题路径上任一前题在领单后被改过（版本/值变化），或本题已填，一律 `409` 退回；只改同户路径外无关题（如家庭人数 Q10）不拦截。
- **留痕**：导入、质检更正、回填全部写入审计表；凭据批次/状态可查。

---

## 1. 题面要求与实现对照

| 题面要求 | 实现 | 验证 |
| --- | --- | --- |
| FastAPI 导入跳题规则与匿名答卷，存 SQLite | `POST /api/admin/import/rules`、`/responses`、`/bundle`；SQLAlchemy + SQLite（WAL、外键开）；样例数据在 `app/data/*.json`，首启自动播种 | `trial.py` 第 2 步；pytest `test_*` |
| 条件题只看一道更早的题，前题该答且答中指定选项才轮到 | `app/domain.py::is_due` 递归判定；`skip_rules.target_question_id` 唯一（一题一规则）；导入校验前题 `order_index` 更小、触发选项合法、无环 | selftest A 组 11 项领域断言 |
| 按题领名单，只列该答未答户，每户附本题回填凭据 | `GET /api/followups/{qid}/pending`（实时预览）、`POST /api/followups/claim`（建批次+凭据+路径快照） | trial 第 4–5 步 |
| 质检更正原答后按新答案出名单 | `POST /api/qc/correct`（版本 +1、审计）；名单实时重算；响应含 `affected_questions` 前后该答对比 | trial 第 6 步；pytest `test_qc_correction_reshapes_list` |
| 路径任一前题领单后改过 → 退回 | 凭据保存路径快照（值/版本/时间 + SHA256 指纹）；回填逐项比对版本与值，不一致返回 `409 PATH_CHANGED` 并列出被改前题 | trial 第 7 步（HH-010/Q03 v1→v2） |
| 本题已填 → 退回 | 回填前查当前答案/凭据状态，返回 `409 ALREADY_FILLED`；重复回填同样拒绝 | trial 第 10 步 |
| 只改同户无关题仍可回填 | 比对范围仅限跳题链上的前题；Q10 不在任何路径上，更正后 Q04 凭据仍可回填 | trial 第 8–9 步（HH-002/Q10） |
| Docker Compose 拉起 API，附试跑请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 SQLite、健康检查、自动播种）；`scripts/trial.py`（45 断言）与 `scripts/trial_requests.sh`（curl+jq，22 断言） | 见第 7 节实测结果 |
| 交付前核对、自测、说明功能/结果/未完成项 | `scripts/selftest.py`（42 断言）、`tests/test_flow.py`（12 pytest）、本 README 第 7–9 节 | 已全部实跑 |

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
│   ├── models.py                  # Question/SkipRule/Household/Answer/AnswerAudit/ListBatch/FollowupTicket
│   ├── schemas.py                 # Pydantic 请求模型
│   ├── domain.py                   # 路径链、is_due 递归、快照指纹、变更比对、选项校验
│   ├── services.py                # 导入/领单/更正/回填/审计/统计业务逻辑
│   ├── seed.py                    # 读取 app/data JSON 装载 / 重置演示库
│   └── data/
│       ├── questions.json          # 11 道供暖调查题（含选项）
│       ├── skip_rules.json        # 7 条跳题规则（每条条件题仅一个前题）
│       └── responses.json          # 10 户匿名答卷、53 条答案（含 4 处刻意漏答）
├── scripts/
│   ├── trial.py                   # 端到端试跑 + 45 项断言（纯标准库，系统 python3 可跑）
│   ├── trial_requests.sh           # 可照抄的 curl 试跑请求 + jq 断言（22 项）
│   ├── selftest.py                # 临时库 + TestClient 交付自测（42 项）
│   └── run_dev.sh                 # 本地 uvicorn 启动脚本
└── tests/test_flow.py             # pytest 端到端套件（12 用例）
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
| POST | `/api/backfill` | 凭据回填：`{credential, value, investigator?}` |
| GET | `/api/households/{hid}/answers` | 某户当前全部答案 |
| GET | `/api/audit?household_id=&question_id=` | 变更审计 |
| GET | `/api/stats` | 题/规则/户/答案/凭据状态/审计计数 |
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
- 若宿主机没有 jq，curl 脚本会提示改用 `trial.py`。

### 方式 B：本地 Python（无 Docker 时）

```bash
# 任选其一准备依赖
python3 -m pip install -r requirements.txt        # 系统 Python（需 pip）
# 或本机已验证的 uv：
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt

bash scripts/run_dev.sh                            # 默认 0.0.0.0:8000，自动播种
python3 scripts/trial.py
# 交付自测（临时库 + TestClient，不碰开发库）
python3 scripts/selftest.py
.venv/bin/python -m pytest tests/ -q
```

`trial.py` 常用参数：`--base http://localhost:8000`、`--no-reset`（保留当前库状态）、`--skip-import`；也可用环境变量 `API_BASE`。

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

## 7. 实测结果（本环境 2026-12-03 实跑）

| 验证手段 | 命令 | 结果 |
| --- | --- | --- |
| 语法编译 | `python -m compileall app scripts` | OK |
| 交付自测（临时 SQLite + TestClient + 领域断言） | `.venv/bin/python scripts/selftest.py` | **PASS=42 / FAIL=0，退出码 0** |
| pytest 套件 | `.venv/bin/python -m pytest tests/ -q` | **12 passed** |
| 真实 HTTP 端到端（uvicorn + 锁定依赖） | `.venv/bin/python scripts/trial.py` | **45 项断言全过，退出码 0**；终态统计 `answers=57`（import 51 / qc 2 / backfill 4），`tickets filled=4 rejected=1`，审计 59 条 |
| 系统 Python 标准库跑试跑 | `/usr/bin/python3 scripts/trial.py` | **45/45 通过**（无需第三方包） |
| curl+jq 试跑清单 | `bash scripts/trial_requests.sh` | **PASS=22 / FAIL=0，退出码 0** |
| OpenAPI / 文档 | `GET /openapi.json`、`/docs` | 16 个路径全部注册，`/docs` 200；`/api/debug/due/Q04/HH-002` 逐跳判定正确 |
| Compose/Dockerfile 静态校验 | PyYAML 解析 `docker-compose.yml` | YAML 合法，服务/端口/卷/健康检查齐备；Dockerfile 指令完整 |

> 关键拒绝路径均拿到真实 HTTP 响应并被脚本断言：`PATH_CHANGED`（含被改前题版本明细）、`ALREADY_FILLED`、`OPTION_INVALID`、`CREDENTIAL_INVALID`、导入侧 `QUESTION_NOT_FOUND / TRIGGER_OPTION_INVALID / RULE_ORDER_INVALID / RULE_SELF_REFERENCE`。

## 8. 交付前改动核对

- 仓库基线为初始归档提交（`74381f4`），工作区新增全部为本项目文件；`.gitignore` 已排除 `.venv/`、`data/`、`*.db*`、`__pycache__/`，`git status` 中不含依赖与运行库。
- 依赖版本在本机虚拟环境实装并验证：`fastapi 0.165.0`、`uvicorn 0.55.0`、`sqlalchemy 2.1.9`、`pydantic 2.14.4`、`httpx 0.29.0`（与 `requirements.txt` 锁定一致；`requirements-dev.txt` 另锁 `pytest 8.4.2`）。
- 试跑后本地 uvicorn 日志无 error/traceback，启动时自动播种日志正常。

## 9. 未完成项 / 限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：该环境没有 `docker`/`docker compose` CLI，也没有 `/var/run/docker.sock`（且无 sudo）。已完成 Compose/YAML 与 Dockerfile 的静态核对，并用同一套锁定依赖在本地 uvicorn 上完成全部 HTTP 实测；在有 Docker 的机器上按第 5 节 A 即可拉起。镜像构建需访问 PyPI 拉取依赖。
2. **无登录与角色权限**：调查员/质检员目前只是请求里的署名标签，凭据为不透明随机串但明文存库（演示尺度）。生产化需加认证、角色（调查员/质检/管理员）、凭据哈希存储、HTTPS 与操作鉴权。
3. **无前端页面**：交付物为 API + Swagger 文档 + 可执行试跑脚本；领单/回填的可视化界面未做（题面要求的是 FastAPI 导入与流程能力）。
4. **导入格式仅 JSON API**：未提供 Excel/CSV 导入与批量导出；`app/data` 的 JSON 既是样例也是导入载荷模板（`_comment` 注解行会被装载/试跑脚本过滤）。
5. **单机 SQLite、未做并发压测**：已开 WAL 与 `busy_timeout`，适合调查批次规模；多进程/多实例部署应换 PostgreSQL。
6. **重置接口为试跑便利项**：`/api/admin/reset-demo` 可删库重建，默认在镜像中开放（`ALLOW_RESET=1`）；正式部署请设 `ALLOW_RESET=0` 或移除该路由。
7. 未添加 GitHub Actions / CI 工作流；自测命令已齐备，可直接接入 CI（`selftest.py` 与 `pytest` 均为零外部服务依赖）。
