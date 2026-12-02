# 老试台复核接口（FastAPI + SQLite + Docker Compose）

老试台每轮只保留两类数据：**本轮接入的电表号**和**本轮未应答台数**。
本服务把这些轮次报告变成质检员可直接使用的判定：对每只表，只有当它在
**所有符合各轮计数的状态组合中**应答状态都一致时，才确认「应答」或
「未应答」；状态随可行情形变化的表一律列为「待单测」。

- 技术栈：Python 3.11+ / FastAPI / Pydantic v2 / SQLite（WAL）/ Uvicorn
- 部署：Dockerfile + Docker Compose（数据卷 `./data`）
- 自测：`tests/service_check.py`（服务层 31 项）、`tests/self_test.py`（真实 HTTP 42 项）、`scripts/demo.sh`（补报/换报/退回剧本）

---

## 1. 判定模型（与需求逐条对应）

1. 建批时给定 **至多 20 个表号**，构成该批的表全集；表号去重、去空白、限长。
2. 每轮报告包含：轮次号 `round_no`、接入表号列表 `connected_meter_ids`、
   未应答台数 `non_response_count`（约束 `0 ≤ count ≤ 接入表数`，且接入表
   必须属于本批清单）。
3. **同一只表在各轮的应答状态视为不变**：每只表只有一个全局二值状态。
   用位掩码 `x` 表示「未应答表集合」（第 i 位 = 1 表示第 i 只表未应答），
   一轮的计数约束即：

   ```
   popcount(x & connected_mask) == non_response_count
   ```

4. 枚举全部 `2^m`（`m ≤ 20`，最多 1,048,576 个组合）满足所有轮次约束的
   状态，对每只表统计它在可行解中出现过的取值：

   | 所有可行情形中的表现 | 判定 | API 状态码 | 中文标签 |
   |---|---|---|---|
   | 始终应答（从未出现在未应答集合） | 确认应答 | `responded` | 应答 |
   | 始终未应答（从未出现在应答集合） | 确认未应答 | `non_responded` | 未应答 |
   | 两种取值都出现过 | 待单测 | `pending_single_test` | 待单测 |
   | 没有任何可行组合 | 提交无解，整笔退回 | HTTP 409 `NO_SOLUTION` | — |

   建批后尚无轮次约束时，所有表天然两可，第 1 版判定全部为「待单测」。
   从未在任何一轮接入的表同样永远是「待单测」。

**演绎示例（`scripts/demo.sh` 的剧本，5 只表）：**

| 步骤 | 报告 | 可行情形数 | 判定结果 |
|---|---|---:|---|
| 建批 | — | 32 | 5 只全待单测（v1） |
| 补报 R1 | 接入 001/002/003，未应答 1 | 12 | 5 只全待单测（v2） |
| 补报 R2 | 接入 001/002，未应答 1 | 8 | **DDB-003 确认应答**，其余待单测（v3） |
| 换报 R2 | 同号改为接入 001，未应答 0 | 8 | **DDB-001 确认应答**；坏表在 002/003 之间，二者待单测（v4） |
| 补报 R3 | 接入 002，未应答 1 | 4 | 001 应答、**002 未应答**、**003 应答**；004/005 待单测（v5） |
| 退回 R4 | 接入 001/002，未应答 2 | 0 | 409 `NO_SOLUTION`，R4 不写入，判定仍是 v5 |

---

## 2. 做成的功能

### 2.1 批次与报告

- `POST /api/batches`：建批，表号 1–20 个，重复/空/超长返回 422；建批即
  生成第 1 版判定快照。
- `GET /api/batches`：批次列表（表数、轮数、当前版本、判定汇总）。
- `GET /api/batches/{id}`：批次详情，含全部已生效轮次与最近判定。
- `POST /api/batches/{id}/rounds`：**按轮补报或换报**——`round_no` 不存在
  即为补报（响应 `action="added"`），已存在即为换报（`action="replaced"`），
  同号覆盖旧报告并保留变更流水。
- `GET /api/batches/{id}/rounds`：当前有效轮次（按轮号排序）。
- `GET /api/batches/{id}/rounds/history`：轮次变更流水
  （`added` / `replaced` / `deleted`，带关联判定版本与时间戳）。
- `DELETE /api/batches/{id}/rounds/{round_no}`：删除一轮并原子重算。
- `POST /api/batches/{id}/recompute`：按当前全部有效报告重新复核并发布新版本。

### 2.2 判定与查询

- 每次成功提交返回本次判定（每只表的状态码、中文标签、两种取值是否可能、
  判定理由、可行情形总数、三态汇总）。
- `GET /api/batches/{id}/judgments`：**直接取最近生效的判定版本**；
  加 `?version=N` 可查历史版本，响应含 `is_current`。
- `GET /api/batches/{id}/judgment-versions`：版本链
  （建批 / 轮次提交 / 重算 / 删除轮次，含触发轮号与可行情形数）。
- 交互式文档：启动后访问 `http://localhost:8000/docs`（Swagger UI）。

### 2.3 一致性、事务与并发（本任务的关键约束）

- **新报告和判定一起生效**：一次提交在单个 SQLite 事务内完成
  `round_reports`  upsert + `round_report_history` 流水 + 新
  `judgment_versions` + 全部 `judgments` 行 + 推进 `batches.current_version`
  指针，随后 `COMMIT`。读者在 WAL 下要么看到旧版本、要么看到完整新版本。
- **无解退回**：锁外先基于「当前已生效轮次 + 本笔提交」精确求解；发布事务内
  用版本守卫确认期间无并发变更后才落库；若合并约束无解，`ROLLBACK` 并返回
  `409 NO_SOLUTION`（含矛盾轮号、提案内容、已生效轮号清单），已生效报告与
  判定原样保留。
- **保存失败退回**：任何 SQL 异常都触发事务回滚并向上抛出（HTTP 映射为
  `500 SAVE_FAILED`），本笔提交不留报告、流水、版本痕迹。已用触发器制造
  `judgments` 插入失败的方式实测验证（见第 7 节）。
- **重算期间别轮可先完成换报、查询取最近判定**：耗时的枚举求解在写事务
  之外完成，不持有 SQLite 写锁；发布时 `BEGIN IMMEDIATE` + 乐观版本号守卫，
  若期间同批其他轮次已提交（`current_version` 变化），则放弃陈旧结果、基于
  最新报告重新求解后重试（最多 8 次）。查询永远读 `current_version` 指向的
  已提交快照。确定性并发交错测试证明了「A 重算中 → B 先提交 v2 → 期间查询
  读到 v2 → A 重试发布 v3 且最终判定与全部报告一致」。
- SQLite 启用 `WAL`、`busy_timeout=8000`、外键约束；每个请求使用独立连接。

### 2.4 部署与试跑

- `Dockerfile`（`python:3.12-slim`，非 root 友好的健康检查）+
  `docker-compose.yml`（端口 `8000:8000`，`./data:/data` 持久化数据库，
  `restart: unless-stopped`，健康检查）。
- `scripts/demo.sh`：一键试跑建批 → 补报 → 换报 → 补报 → **矛盾提交退回**
  → 核对旧判定不变，全程打印 HTTP 状态与判定表，结尾带断言。
- `scripts/selfcheck.sh`：依次跑服务层测试与（服务在运行时的）HTTP 端到端测试。
- `scripts/run_local.sh`：无 Docker 时的本地启动脚本（自动使用工作区内
  `/.pydeps` 或系统已装依赖）。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── config.py          # 路径、上限、重试次数等配置（REVIEW_DB_PATH 可覆盖）
│   ├── db.py              # SQLite 连接/WAL/建表 schema
│   ├── solver.py          # 位掩码枚举求解器与三态判定
│   ├── schemas.py         # Pydantic 请求模型与入参校验
│   ├── service.py         # 业务逻辑、原子事务、乐观并发重试、版本化判定
│   └── main.py            # FastAPI 路由、异常映射、CORS、lifespan 建表
├── scripts/
│   ├── demo.sh            # 可试跑的补报/换报/退回剧本（curl）
│   ├── pretty.py          # demo.sh 使用的 JSON 取值/判定表打印工具（标准库）
│   ├── run_local.sh       # 本地 uvicorn 启动
│   └── selfcheck.sh       # 一键自测入口
├── tests/
│   ├── service_check.py   # 服务层：演绎/无解退回/保存失败退回/并发交错（31 项）
│   └── self_test.py       # HTTP 端到端：校验/剧本/版本/并发突发（42 项）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt       # 锁定实测版本
├── .dockerignore
├── .gitignore
└── README.md
```

运行期数据默认在 `./data/review.db`（Compose 中为容器内 `/data/review.db`，
绑定挂载到宿主机 `./data`）。

---

## 4. 快速开始

### 4.1 Docker Compose（推荐交付方式）

```bash
cd /workspace
docker compose up -d --build      # 构建并启动；首次会拉 python:3.12-slim 并装依赖
docker compose ps                 # 健康状态应为 healthy
curl http://127.0.0.1:8000/health
bash scripts/demo.sh              # 试跑补报/换报/退回（需要宿主机有 python3）
docker compose logs -f            # 看服务日志
docker compose down               # 停止；数据保留在 ./data
```

自定义端口或地址：`BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh`。

### 4.2 本地直接运行（无 Docker）

要求 Python 3.11+：

```bash
cd /workspace
python3 -m pip install -r requirements.txt
./scripts/run_local.sh            # 默认 127.0.0.1:8000，DB 在 ./data/review.db
# 或：REVIEW_DB_PATH=/tmp/review.db PYTHONPATH=.pydeps python3 -m uvicorn app.main:app --port 8000
```

本沙箱在 `/workspace/.pydeps` 内已用 `pip --target` 安装好锁定依赖
（fastapi 0.165.0 / uvicorn 0.55.0 / pydantic 2.14.4，Python 3.11），
`run_local.sh` 会自动把它加入 `PYTHONPATH`。该目录已被 `.gitignore` 与
`.dockerignore` 排除，不影响镜像构建。

---

## 5. 可试跑的 API 请求（补报与退回）

完整带断言的剧本见 `scripts/demo.sh`（可直接 `bash scripts/demo.sh`）。
核心请求如下：

```bash
BASE=http://127.0.0.1:8000/api

# 1) 建批（至多 20 个表号）
curl -X POST "$BASE/batches" -H 'Content-Type: application/json' -d '{
  "name": "试跑示例批",
  "meter_ids": ["DDB-001","DDB-002","DDB-003","DDB-004","DDB-005"]
}'
# -> 201，记下返回的 id（下文用 $BID）

# 2) 补报第 1 轮：接入 001/002/003，未应答 1 台
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 1,
  "connected_meter_ids": ["DDB-001","DDB-002","DDB-003"],
  "non_response_count": 1
}'

# 3) 补报第 2 轮
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 2,
  "connected_meter_ids": ["DDB-001","DDB-002"],
  "non_response_count": 1
}'

# 4) 换报第 2 轮（round_no 相同即覆盖；action 变为 replaced）
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 2,
  "connected_meter_ids": ["DDB-001"],
  "non_response_count": 0,
  "note": "第二轮换报"
}'

# 5) 补报第 3 轮：DDB-002 未应答，全部可确认表落定
curl -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 3,
  "connected_meter_ids": ["DDB-002"],
  "non_response_count": 1
}'

# 6) 退回演示：与已生效的 R2([DDB-001],0) 矛盾 -> 409 NO_SOLUTION，提交不生效
curl -i -X POST "$BASE/batches/$BID/rounds" -H 'Content-Type: application/json' -d '{
  "round_no": 4,
  "connected_meter_ids": ["DDB-001","DDB-002"],
  "non_response_count": 2
}'
# HTTP/1.1 409 Conflict
# {"detail":{"code":"NO_SOLUTION", "message":"第 4 轮……合起来无解；本笔提交已退回……", ...}}

# 7) 核对：轮次仍是 1/2/3，判定仍是退回前的 v5
curl "$BASE/batches/$BID/rounds"
curl "$BASE/batches/$BID/judgments"
curl "$BASE/batches/$BID/judgment-versions"
curl "$BASE/batches/$BID/rounds/history"
```

错误约定：422 入参校验失败（Pydantic 或服务端语义校验）；404 批次/版本/
轮次不存在；409 `NO_SOLUTION` 无解退回；503 `CONCURRENT_CONFLICT` 极端并发
重试耗尽（可重试）；500 `SAVE_FAILED` 保存失败（事务已回滚）。

---

## 6. 数据库模型（SQLite）

- `batches`：`id`、`name`、`meter_ids`（JSON 数组，保序）、时间戳、
  `current_version`（最近生效判定版本指针）。
- `round_reports`：`(batch_id, round_no)` 复合主键，当前有效轮次报告
  （`connected_meter_ids` JSON、`non_response_count`、`note`、时间戳）。
- `round_report_history`：每笔补报/换报/删除的流水，含 `action` 与当时发布的
  判定版本号。
- `judgment_versions`：`(batch_id, version)` 主键，触发类型
  （`batch_created`/`round_submit`/`recompute`/`round_delete`）、触发轮号、
  可行情形数、时间。
- `judgments`：`(batch_id, version, meter_id)` 主键，每版每表一行：
  `status`、`possible_responded`、`possible_non_responded`、理由；
  外键级联删除。

每次成功提交产生一个**不可变的新版本判定快照**，批次指针原子前移；查询默认
读指针版本，因此「查询直接取最近生效的判定」且历史可追溯。

---

## 7. 自测与实测结果（本环境真实执行）

> 执行环境：Linux 沙箱，Python 3.11.2；依赖按 `requirements.txt` 锁定版本
> 安装（fastapi 0.165.0、uvicorn 0.55.0、pydantic 2.14.4）。服务以
> `scripts/run_local.sh`（uvicorn）在 `127.0.0.1:8000` 实跑，数据库为全新
> 临时/`./data` SQLite。以下均为本轮交付前的实际输出。

### 7.1 自动化测试

| 套件 | 命令 | 结果 |
|---|---|---|
| 服务层测试 | `python3 tests/service_check.py` | **PASS=31 FAIL=0**，退出码 0 |
| HTTP 端到端 | `python3 tests/self_test.py http://127.0.0.1:8000` | **PASS=42 FAIL=0**，退出码 0 |
| 一键自检 | `bash scripts/selfcheck.sh` | 退出码 0（以上两套依次通过） |
| 试跑剧本 | `bash scripts/demo.sh` | 退出码 0，所有内置断言 `[OK]` |
| 语法检查 | `python3 -m py_compile app/*.py tests/*.py scripts/pretty.py`、`bash -n scripts/*.sh` | 全部通过 |
| Compose 配置校验 | `docker-compose -f docker-compose.yml config`（下载 Docker Compose v5.8.1 二进制） | **exit 0**，正确渲染端口 `8000:8000`、绑定 `./data:/data`、`REVIEW_DB_PATH=/data/review.db`、健康检查 |

`service_check.py` 覆盖：求解器演绎（含 4 情形计数、三态、矛盾无解）；
无解提交退回后版本/判定/轮次/流水不变；用
`CREATE TRIGGER ... RAISE(ABORT,'simulated save failure')` 制造判定写入失败，
验证报告与流水随事务回滚、指针停在旧版本、旧判定仍可查；以及**确定性并发
交错**（给求解器加一次性延迟并置事件）：

```
[PASS] A 已进入锁外重算
[PASS] B 在 A 重算期间先完成提交
[PASS] 此时 A 仍在重算中、尚未发布
[PASS] 重算期间查询直接取最近生效判定 v2（B 发布）
[PASS] A 重试后最终完成且无异常
[PASS] A 基于最新状态发布 v3
[PASS] 最终判定与两轮报告的独立求解完全一致
[PASS] 版本链为 v1(建批)/v2(B)/v3(A)
```

`self_test.py` 对真实 HTTP 覆盖：21 表/重复表/空表/空白表 422；
5 表剧本的全部演绎断言；历史版本 `?version=3` 与缺省 v5；版本链 1..5；
矛盾提交 409 + `NO_SOLUTION` 且退回后判定/轮次逐字不变；计数越界与批外表号
422；未知批次 404；`recompute` 发布 v6 结论一致；删除 R3 发布 v7 且演绎回退；
`/docs` 可访问；轮次流水 added/replaced/deleted 与「被退回 R4 无流水」；
以及**同批 6 个不同轮次并发突发**：

```
[PASS] 6 笔并发提交全部成功（codes 全 200）
[PASS] 每笔恰好发布一个唯一版本 2..7
[PASS] 并发结束后 6 轮齐全且无重复
[PASS] 查询取最近生效判定 v7
[PASS] 最终判定与独立枚举求解完全一致
[PASS] 并发期间轮询查询均成功且版本合法
  并发突发耗时 3.67s；轮询期间读到的判定版本集合: [1, 2, 3, 4, 5, 6, 7]
```

服务运行日志中 `Traceback/error/exception` 计数为 0（409 为预期业务响应）。

### 7.2 demo.sh 实测关键输出（干净库，末次运行 exit=0）

- 建批 `HTTP 201`；R1/R2补报/换报/R3 均 `HTTP 200`；矛盾 R4 `HTTP 409`。
- 各版可行情形数与判定汇总：

  | 版本 | 情形数 | 汇总（应答/未应答/待单测） | 关键判定 |
  |---|---:|---|---|
  | v2（R1） | 12 | 0 / 0 / 5 | 全部待单测 |
  | v3（R2 补） | 8 | 1 / 0 / 4 | DDB-003 应答 |
  | v4（R2 换） | 8 | 1 / 0 / 4 | DDB-001 应答，DDB-003 转待单测 |
  | v5（R3 补） | 4 | 2 / 1 / 2 | 001 应答、002 未应答、003 应答、004/005 待单测 |

- 退回后 `GET /judgments` 仍为 `v5`、内容与退回前一致；`GET /rounds` 轮次为
  `[(1,[001,002,003],1), (2,[001],0), (3,[002],1)]`；版本链
  `[(1,batch_created), (2..5,round_submit), v5 is_current=True]`。

### 7.3 性能观感

- 5 表剧本每次求解为毫秒级（响应内即时返回）。
- 最坏 20 表无强约束时枚举 2^20 ≈ 105 万掩码；单请求通常亚秒级。
- 6 个 20 表并发请求在 GIL 下墙钟约 3.3–3.7 秒全部成功（含乐观重试），
  期间查询不受阻塞、持续返回已提交版本。

---

## 8. 需求对照

| 需求 | 实现位置 | 实测 |
|---|---|---|
| FastAPI 复核接口 | `app/main.py`（10 个路径模板 / 11 个方法） | `/docs` 200，42 项 HTTP 断言 |
| SQLite 保存报告和判定 | `app/db.py`、`app/service.py` 五张表 + WAL | 全新库自动建表；重启后数据在卷中 |
| 建批至多 20 个表号 | `schemas.BatchCreate` + `service.normalize_meter_ids` | 21 表 422、重复/空 422 |
| 同表各轮状态不变 | `solver.py` 全局二值位掩码 + 跨轮约束合取 | 演绎剧本与独立求解比对一致 |
| 按轮补报 / 换报 | `POST .../rounds` 按 `(batch_id, round_no)` upsert，`action` 区分 | demo 中 added→replaced 断言通过 |
| 所有符合计数情形下一致才确认，否则待单测 | 枚举全部可行解 + 位并集分类 | 三态断言、历史版本断言 |
| 重算期间别轮可先完成换报、查询取最近判定 | 锁外求解 + `BEGIN IMMEDIATE` 版本守卫重试 + 版本指针 | 确定性交错测试 + 6 并发突发 + 轮询版本集合 |
| 新报告和判定一起生效 | 单事务写报告/流水/版本/判定/指针后提交 | 版本号严格 2..7 唯一；失败用例无残留 |
| 无解则退回、沿用已生效报告和判定 | 求解不可行 → 回滚 → 409 `NO_SOLUTION` | demo R4 与 self_test 退回断言 |
| 保存失败也退回 | 事务异常 ROLLBACK + 500 `SAVE_FAILED` | 触发器注入失败实测通过 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml` | `compose config` 校验 exit 0；**镜像未在本沙箱实建（见下）** |
| 附可试跑补报和退回的 API 请求 | `scripts/demo.sh` + 本文第 5 节 curl | `demo.sh` exit 0 |
| 交付前核对改动并自测、写明功能/结果/待办 | 本 README + 两套测试 | 见第 7、9 节 |

---

## 9. 待完成的工作 / 已知限制

1. **容器实跑冒烟待在有 Docker 的环境执行**：本交付沙箱内没有 `docker`
   二进制与容器守护进程（也无 root/sudo），因此只做了 Compose 配置校验和
   与容器内同一份代码/同一锁定依赖的 uvicorn 实测。建议交付环境执行：
   `docker compose up -d --build && bash scripts/demo.sh`，确认镜像构建与
   健康检查通过（Dockerfile 已带 `HEALTHCHECK`，Compose 也有 healthcheck）。
2. **无鉴权与操作人审计**：接口当前面向内网/质检工位，未加登录与权限；
   变更流水记录了动作、版本、时间和备注，但没有操作人字段。如需多人使用，
   建议加 API Key/OAuth 与 `actor` 列。
3. **无图形质检看板**：目前提供 Swagger UI、JSON API 和 curl 剧本；若质检员
   需要页面，可在 `app/` 外补一个静态页（批次/判定表 + 单测清单导出 CSV）。
4. **求解器为精确全枚举**：`m ≤ 20` 已满足题目上限且实测够用；若未来表数
   上调或轮次/约束规模显著增大，建议改为 DFS + 计数约束传播/早期分类，或
   增量维护可行域；也可把枚举放入后台任务并配合版本号轮询（当前同步接口
   在 20 表规模下响应可接受）。
5. **SQLite 单机定位**：适合单试台/单班组与 Compose 单实例；若要多副本
   水平扩展或多工位并发写入，需迁移到 PostgreSQL（SQL 基本兼容，替换
   `app/db.py` 连接层即可）。
6. **未提供批量导入**：表号与轮次目前通过 JSON 提交；如需从老试台导出文件
   （CSV/Excel）直接导入，可再加导入端点与格式校验。
7. `.pydeps/` 是本沙箱为无 pip/无 root 环境安装的本地依赖目录（19 MB，已被
   忽略）；在标准 Docker 或已 `pip install -r requirements.txt` 的环境中不需要它。

---

## 10. 复现实验的最短路径

```bash
# 终端 A：启动服务（Docker 或本地二选一）
docker compose up -d --build        # 方式一
./scripts/run_local.sh              # 方式二（本机已装依赖时）

# 终端 B：自测与试跑
bash scripts/selfcheck.sh           # 31 + 42 项自动化断言
bash scripts/demo.sh                # 补报/换报/退回全剧本
curl -s http://127.0.0.1:8000/health
```
