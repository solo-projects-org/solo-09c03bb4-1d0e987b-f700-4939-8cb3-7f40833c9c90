# 老试台复核接口（FastAPI + SQLite + Docker Compose）

老试台每轮只保留两类数据：**本轮接入的电表号**和**本轮未应答台数**。
本服务把这些轮次报告变成质检员可直接使用的判定：对每只表，只有当它在
**所有符合各轮计数的状态组合中**应答状态都一致时，才确认「应答」或
「未应答」；状态随可行情形变化的表一律列为「待单测」。

在此之外，本交付新增**整批互证核查 API**：对每一轮做 leave-one-out
分析——排除本轮后，列出其余轮计数所允许的全部状态中本轮未应答台数的
所有不同取值；取值只有原报数即标「互证通过」（该轮计数能由其他轮独立
核实，抽查底单时可跳过/优先放行），否则列入「需查底单」。核查可指定
判定版号（省略取核查开始时的生效版并按该版流水还原报告），结果按所据
版号整份保存，支持现行版/旧版回查，核查期间同批补报、换报、删报照常
生效。

- 技术栈：Python 3.11+ / FastAPI / Pydantic v2 / SQLite（WAL）/ Uvicorn
- 部署：Dockerfile + Docker Compose（数据卷 `./data`）
- 自测：`tests/service_check.py`（服务层 31 项）、`tests/crosscheck_check.py`
  （整批核查服务层 566 项，含引擎随机对拍/版本还原/并发换报交错/失败保留）、
  `tests/self_test.py`（真实 HTTP 42 项）、`tests/crosscheck_http.py`
  （整批核查真实 HTTP 45 项）、`scripts/demo.sh`（补报/换报/退回剧本）、
  `scripts/crosscheck_demo.sh`（**互证 / 历史回查 / 核查遇上换报**三场景）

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

### 1.1 整批互证核查模型（leave-one-out，本次新增）

质检员抽查试台底单前，需要知道**哪些轮的未应答数能由其他轮独立核实**。
对所据判定版还原出的 `N` 轮报告，逐轮 `k` 只排除本轮约束，令

```
S_{-k} = { x ∈ {0,1}^m : 对所有 j≠k，popcount(x & connected_mask_j) == count_j }
V_k    = { popcount(x & connected_mask_k) : x ∈ S_{-k} }   # 本轮计数的全部可能取值
```

判定规则：

| `V_k` 的取值 | 含义 | API 状态码 | 中文标签 |
|---|---|---|---|
| `V_k == {原报数}` | 其余轮在所有相容状态下都唯一推出本轮报数 | `mutual_verified` | 互证通过 |
| `V_k` 含原报数之外的取值 | 其余轮不足以独立确定本轮计数 | `needs_base_sheet` | 需查底单 |

所据版本由成功发布的判定快照产生，其全部轮次必可行（至少一个状态满足
所有轮），因此原报数一定在 `V_k` 中；接口仍把 `V_k` 的完整升序列表、
`|S_{-k}|`（排除集状态数）和中文理由逐轮返回。

**复用求解工作、不逐轮全枚举**：朴素做法对每轮各枚举一次 `2^m` 并检查
`N-1` 条约束，复杂度约 `O(N·2^m·N)`，上百轮时不可行。
`app/crosscheck.py` 与判定求解器共用同一套位掩码模型与
`solver.build_constraints`，先把完全相同的 `(接入掩码, 计数)` 约束合并为
约束组（重复轮号报告同一谓词时只算一次），再对 `2^m` 个状态只做**一次
共享扫描**，按每个状态的「违例约束组集合」一次求出所有轮的答案：

- 违例组数 `0`（全批可行状态）：对每轮贡献原报数；
- 恰有 1 个违例组且该组只含本轮 `k`（唯一谓词）：该状态属于 `S_{-k}`，
  扫描时算出的本轮实际计数记入第 `k` 轮的取值集合；
- 恰有 1 个违例组但组内有多轮（重复谓词）：排除组内任一轮后兄弟约束
  仍在，该状态不进入任何相关排除集；组内各轮因重复谓词直接被钉在原报数，
  天然互证通过；
- 违例组数 `≥2`：不属于任何 `S_{-k}`，扫描发现第 2 个违例组即停止检查
  该状态；约束组按选择度（满足该计数的局部赋值数）排序以尽早早退。

复杂度约为 `O(2^m · G)`（`G` 为不同约束组数，`G ≤ N`）。实测（本机
Python 3.11）：20 表、120/300/500 轮相互一致的稀疏或随机报告，引擎
约 **0.65–1.2 秒**且基本不随轮数增长（固定的 `2^20` 扫描底耗）；
极端的「数百轮全部接入 20 表且同一计数」重复约束，分组后 500 轮也仅
**0.4 秒**（分组前约 7.6 秒）。正确性由 40 组随机例与逐轮独立枚举
对拍保证（566 项服务层断言）。

**按版还原**：判定快照只存每表判定，不存轮次；轮次完整载荷在
`round_report_history` 流水中且每条带其所发布的版本号。核查时重放
`version <= V` 的流水（`added/replaced` upsert、`deleted` 移除），
即可精确还原任意历史版（含 recompute 版本——重算不产生流水、不改轮次）。
引擎同时重算全可行状态数并与该版 `judgment_versions.solution_count`
比对，响应中 `reconstruction_matches_snapshot=true` 即还原无误。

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

### 2.5 整批互证核查（本任务新增）

- `POST /api/batches/{id}/cross-checks`：发起整批核查。请求体可选
  `{"version": N}`，也支持查询参数 `?version=N`（两者都给以请求体为准）；
  **省略版号时取核查开始瞬间 `batches.current_version` 指向的生效版**，
  随后按该版流水还原轮次并冻结计算。核查在写事务/锁之外完成，期间同批
  补报、换报、删报仍可经既有接口正常提交并发布新判定版，不影响本次核查
  所据版号与结果。
- 响应为整份核查文档：`check_id`、`based_version`、`version_source`
  （`current_at_check_start` / `requested`）、开始时现行版
  `start_current_version`、`reconstruction_matches_snapshot`、引擎耗时、
  汇总（互证轮号 / 需查轮号 / 全可行情形数 / 扫描状态数），以及**逐轮**
  的 `possible_non_response_counts`（其余轮允许的全部取值，升序）、
  `reported_non_response_count`（原报数）、`leave_one_out_state_count`
  （`|S_{-k}|`）、`status`（`mutual_verified` / `needs_base_sheet`）、
  中文标签与理由、该版还原出的接入表与备注。
- `GET /api/batches/{id}/cross-checks`：核查记录列表（按保存倒序的
  元数据：所据版号、该版是否当前、轮数、互证/需查计数、时间戳），可一眼
  看出哪些判定版已核查。
- `GET /api/batches/{id}/cross-checks/current`：取**现行生效版**最新一份
  核查；现行版尚未核查时返回 **404 `CROSS_CHECK_NOT_FOUND`**，报文明示
  当前版号并给出发起核查的调用方式（即「该版尚未核查就明示」）。
- `GET /api/batches/{id}/cross-checks/versions/{version}`：**旧版按号回查**
  该版最新整份核查；版号不存在为 404 `NOT_FOUND`，版号存在但未核查为
  404 `CROSS_CHECK_NOT_FOUND`（报文提示可对该版发起核查）。
- `GET /api/batches/{id}/cross-checks/{check_id}`：按核查记录 id 取整份结果。
- **整份保存、失败保留原记录**：每次核查把完整文档序列化写入新表
  `cross_checks`（只追加、不覆盖；同版可多次核查，回查取最新）。计算阶段
  不写库；保存用短事务，任何 SQL 异常回滚并按既有约定映射 500
  `SAVE_FAILED`，不产生半成品行，此前的核查记录（含同版旧记录）原样可查。
- 试跑脚本 `scripts/crosscheck_demo.sh`：依次演示**互证判定**（5 表剧本
  v5：R2 互证通过、R1/R3 需查底单）、**历史回查**（v3 还原与按号 GET、
  列表、未核查明示）、**核查遇上换报**（调用
  `scripts/crosscheck_concurrent_demo.py` 对真实 HTTP 做 20 表 20 轮并发，
  实测核查冻结 v21 旧 R1、换报发布 v22、旧版可回查、新版 404 明示后补查）。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── config.py          # 路径、上限、重试次数等配置（REVIEW_DB_PATH 可覆盖）
│   ├── db.py              # SQLite 连接/WAL/建表 schema（含 cross_checks）
│   ├── solver.py          # 位掩码枚举求解器与三态判定
│   ├── crosscheck.py      # 整批互证核查：单次共享扫描的 leave-one-out 引擎
│   ├── schemas.py         # Pydantic 请求模型与入参校验（含 CrossCheckRequest）
│   ├── service.py        # 业务逻辑、原子事务、乐观并发重试、版本化判定、核查持久化
│   └── main.py            # FastAPI 路由、异常映射、CORS、lifespan 建表
├── scripts/
│   ├── demo.sh            # 可试跑的补报/换报/退回剧本（curl）
│   ├── crosscheck_demo.sh # 整批核查三场景：互证 / 历史回查 / 核查遇上换报
│   ├── crosscheck_concurrent_demo.py  # 核查与换报真实 HTTP 并发实跑驱动（标准库）
│   ├── pretty.py          # demo 使用的 JSON 取值/判定表/核查表打印工具（标准库）
│   ├── run_local.sh       # 本地 uvicorn 启动
│   └── selfcheck.sh       # 一键自测入口（4 套测试）
├── tests/
│   ├── service_check.py   # 服务层：演绎/无解退回/保存失败退回/并发交错（31 项）
│   ├── crosscheck_check.py# 核查服务层：引擎对拍/按版还原/持久化/并发换报/失败保留/性能（566 项）
│   ├── self_test.py       # HTTP 端到端：校验/剧本/版本/并发突发（42 项）
│   └── crosscheck_http.py # 核查 HTTP 端到端：接口/回查/未核查明示/并发换报（45 项）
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
bash scripts/crosscheck_demo.sh    # 试跑整批核查：互证 / 历史回查 / 核查遇上换报
docker compose logs -f            # 看服务日志
docker compose down               # 停止；数据保留在 ./data
```

自定义端口或地址：`BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh`
（核查剧本同样支持 `BASE_URL=... bash scripts/crosscheck_demo.sh`，
并发驱动可用 `OVERLAP_DELAY=0.25` 调换报延迟）。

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

### 5.1 整批互证核查请求（本任务新增）

沿用上面建好的 5 表剧本批（R1、R2 补报→换报、R3 后现行版为 v5）：

```bash
BASE=http://127.0.0.1:8000/api
BID=<上面的批次 id>

# 1) 发起整批核查：省略 version -> 取核查开始时的生效版 v5，按 v5 还原报告
curl -X POST "$BASE/batches/$BID/cross-checks" \
  -H 'Content-Type: application/json' -d '{}'
# -> 200；关键字段：
#    based_version=5, version_source="current_at_check_start",
#    reconstruction_matches_snapshot=true
#    summary={total_rounds:3, mutual_verified:1, needs_base_sheet:2,
#             feasible_solution_count:4, states_scanned:32, elapsed_ms:0}
#    passed_round_numbers=[2]
#    needs_base_sheet_round_numbers=[1,3]
#    rounds[*].possible_non_response_counts:
#      R1(原报1) -> [1,2]  status=needs_base_sheet   （需查底单）
#      R2(原报0) -> [0]    status=mutual_verified    （互证通过）
#      R3(原报1) -> [0,1]  status=needs_base_sheet   （需查底单）

# 2) 指定判定版号核查旧版 v3（按 v3 流水还原：R2 还是补报载荷 [001,002] 计数1）
curl -X POST "$BASE/batches/$BID/cross-checks" \
  -H 'Content-Type: application/json' -d '{"version": 3}'
# 也可用查询参数（请求体可省略）：
curl -X POST "$BASE/batches/$BID/cross-checks?version=2"

# 3) 查现行生效版的核查结果；若 v5 已核查 -> 200 整份文档
curl "$BASE/batches/$BID/cross-checks/current"
# 若现行版尚未核查（例如核查后又发生了换报/补报使版本前进）：
# -> HTTP 404
# {"detail":{"code":"CROSS_CHECK_NOT_FOUND",
#   "message":"批次 ... 当前生效判定版为 v6，该版尚未做整批互证核查。请调用
#              POST /api/batches/<BID>/cross-checks（省略 version 即核查生效版 v6）...",
#   "version":6,"current_version":6,"checked":false,...}}

# 4) 旧版按号回查（取该版最新一份整份核查）；v3 未核查时同样 404 明示
curl "$BASE/batches/$BID/cross-checks/versions/3"

# 5) 核查记录列表（元数据倒序；based_version_is_current 标示各版是否现行）
curl "$BASE/batches/$BID/cross-checks"

# 6) 按核查记录 id 取整份结果
curl "$BASE/batches/$BID/cross-checks/cc_xxxxxxxxxxxxxxxx"
```

一键试跑以上（含「核查遇上换报」真实并发）：

```bash
bash scripts/crosscheck_demo.sh                 # 默认 http://127.0.0.1:8000
BASE_URL=http://主机:8000 bash scripts/crosscheck_demo.sh
```

错误约定：422 入参校验失败（Pydantic 或服务端语义校验，含
`version` 非正整数）；404 批次/判定版本/轮次不存在，或判定版存在但尚未
核查（`CROSS_CHECK_NOT_FOUND`，报文明示版号与发起方式）；409 `NO_SOLUTION`
无解退回；503 `CONCURRENT_CONFLICT` 极端并发重试耗尽（可重试）；
500 `SAVE_FAILED` 保存失败（事务已回滚，原有核查记录保留）。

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
- `cross_checks`（本次新增）：每次整批核查一行（`id` 为 `cc_<hex>` 主键，
  普通 rowid 表以自增顺序表示保存先后），记录 `based_version`（所据判定版
  号）、`based_version_created_at`、引擎名、表数/轮数、全可行情形数、
  互证/需查轮数、`result_json`（**整份核查文档**，含按该版还原的全部轮次
  与逐轮取值集合/理由）、`status`、时间戳；索引
  `(batch_id, based_version, created_at)`。只追加不覆盖，按版号回查取
  `rowid` 最大的 completed 记录；插入失败随事务回滚，旧记录保留。

每次成功提交产生一个**不可变的新版本判定快照**，批次指针原子前移；查询默认
读指针版本，因此「查询直接取最近生效的判定」且历史可追溯。核查记录独立于
判定版本链，不移动 `batches.current_version`；即使核查期间版本前进，核查
仍按其 `based_version` 永久可回查。

---

## 7. 自测与实测结果（本环境真实执行）

> 执行环境：Linux 沙箱，Python 3.11.2；依赖按 `requirements.txt` 锁定版本
> 安装（fastapi 0.165.0、uvicorn 0.55.0、pydantic 2.14.4；本次另用
> `pip --target /workspace/.pydeps` 复现同一锁定环境）。服务以
> uvicorn（`PYTHONPATH=/workspace/.pydeps`）在 `127.0.0.1:8000` 实跑，
> 数据库为全新临时 SQLite（末次全量自检与三场景试跑均在
> `REVIEW_DB_PATH=/tmp/cc-final2/review.db` 上；核查引擎为分组后的
> `shared_mask_sweep_leave_one_out_v2`）。
> 以下均为本轮交付前的真实输出；`bash scripts/selfcheck.sh` 末次运行
> **退出码 0，四套合计 684 项断言全部 PASS、0 FAIL**。

### 7.1 自动化测试

| 套件 | 命令 | 结果 |
|---|---|---|
| 判定服务层测试 | `python3 tests/service_check.py` | **PASS=31 FAIL=0**，退出码 0 |
| 核查服务层测试 | `python3 tests/crosscheck_check.py` | **PASS=566 FAIL=0**，退出码 0 |
| 判定 HTTP 端到端 | `python3 tests/self_test.py http://127.0.0.1:8000` | **PASS=42 FAIL=0**，退出码 0 |
| 核查 HTTP 端到端 | `python3 tests/crosscheck_http.py http://127.0.0.1:8000` | **PASS=45 FAIL=0**，退出码 0 |
| 一键自检 | `bash scripts/selfcheck.sh http://127.0.0.1:8000` | 退出码 0（以上四套依次通过） |
| 判定试跑剧本 | `bash scripts/demo.sh` | 退出码 0，所有内置断言 `[OK]` |
| 核查三场景剧本 | `bash scripts/crosscheck_demo.sh` | 退出码 0，互证/历史回查/核查遇上换报断言全过 |
| 语法检查 | `python3 -m py_compile app/*.py tests/*.py scripts/*.py`、`bash -n scripts/*.sh` | 全部通过 |
| Compose 配置校验 | `./docker-compose -f docker-compose.yml config`（Compose v2.40.3 二进制） | 见 7.5，**exit 0**，正确渲染端口 `8000:8000`、绑定 `./data:/data`、`REVIEW_DB_PATH=/data/review.db`、健康检查 |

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

`crosscheck_check.py`（566 项）覆盖：引擎与**逐轮独立全枚举参考实现**
在 40 组随机小例（m≤5、n≤7，含全批可行与随机计数无解两种生成方式）上
逐轮比对取值集合、排除集状态数与分类；5 表剧本 v1/v2/v3/v5/v7 的按版
流水还原（含 R2 补报→换报、recompute 不产生流水、删除 R3 的 deleted
流水）与 `reconstruction_matches_snapshot`；记录整份保存、列表倒序、
按 id/按版号回查取最新、现行版未核查 `CrossCheckNotFound` 明示、未知
批次/版号/非法 version；**确定性「核查遇上换报」交错**（给核查引擎加
一次性闸门：核查进入共享枚举后置事件，主线程在此窗口换报 R2 发布 v6，
释放后断言核查仍保存所据 v5 且冻结文档含换报前 R2 旧载荷、查现行 v6
核查 404、旧版 v5 可回查、补查 v6 后 `/current` 可取）；用触发器令
`cross_checks` 插入失败，验证事务回滚且原记录仍可查；以及 20 表 120 轮
性能与不变量。`crosscheck_http.py`（45 项）在真实 HTTP 上覆盖全部新
路由、422/404/`CROSS_CHECK_NOT_FOUND` 报文、OpenAPI 注册，并做 20 表
20 轮「核查与换报同时发起」的并发不变量测试（实测核查 0.71–0.79s、
换报 0.55–0.63s，核查所据 v21 冻结旧 R1，换报发布 v22）。

服务运行日志中 `Traceback/error/exception` 计数为 0（409/404 为预期业务响应）；
本次核查接口的 404 `CROSS_CHECK_NOT_FOUND` 同样是预期业务响应。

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
- 整批核查为**单次共享扫描 + 同谓词分组**：5 表 3 轮引擎耗时 <1ms；
  20 表 20 轮约 0.5–0.9s；20 表 120 轮相互一致随机报告引擎实测约
  **0.7–0.9s**（服务端含整份保存总耗时 <1s，测试阈值 10s）；20 表
  500 轮稀疏/随机报告约 0.7–1.2s。极端构造（数百轮全部接入 20 表且同一
  计数的重复约束）在分组优化前 300 轮约 4.7s、500 轮约 7.6s，分组后
  不同谓词只有 1 个，500 轮降至约 **0.4s**。该核查为质检员触发的
  离线分析接口，同步返回在题目规模（≤20 表、上百轮）下响应可接受；
  若未来轮次到数千或要求亚秒级以下，可再加 DFS 传播或后台任务（见第 9 节）。
  注意：经既有 `POST /rounds` 顺序补 120 轮时，每笔提交都会对累计轮次
  重算判定（既有设计），准备约 20s；这与核查引擎无关，HTTP 并发剧本用
  20 轮规模以控制准备时间。

### 7.4 本任务三个必试场景的实测记录（`scripts/crosscheck_demo.sh`，末次 exit=0）

服务：uvicorn `app.main:app`（最终分组引擎 v2）@ `127.0.0.1:8000`，
全新 SQLite `/tmp/cc-final2/review.db`；以下为末次 `crosscheck_demo.sh`
（exit=0）的真实输出（ANSI 与 curl 回显已略，批次/记录 id 为当次实跑值）。

**场景一 · 互证（5 表剧本现行 v5，`POST /cross-checks` 空体）：**

```
整批核查 | 所据判定版 v5 (current_at_check_start) | 轮数=3 扫描状态=32 | 全可行情形=4 | 引擎耗时=0ms
  汇总：互证通过 1 轮，需查底单 2 轮；互证轮号=[2]，需查轮号=[1, 3]
  轮号  结论       原报数  其余轮允许的取值      排除集状态数  接入表
  R1   需查底单    1      [1, 2]               8           DDB-001,DDB-002,DDB-003
        理由：排除第 1 轮后，其余 2 轮仍允许本轮接入表未应答台数取 [1, 2]；原报数 1 不是唯一取值，需抽查试台底单核实。
  R2   互证通过    0      [0]                 4           DDB-001
        理由：排除第 2 轮后，其余 2 轮的计数约束在 4 个相容状态下，本轮接入表未应答台数只能是 0，与原报数一致，可由其他轮独立核实。
  R3   需查底单    1      [0, 1]               8           DDB-002
        理由：排除第 3 轮后，其余 2 轮仍允许本轮接入表未应答台数取 [0, 1]；原报数 1 不是唯一取值，需抽查试台底单核实。
  [OK] 互证断言全部通过：仅 R2 互证通过，R1/R3 需查底单
```

人工复核与定义一致：R2（换报为 `[DDB-001] k0`）被 R1（001/002/003 恰 1
未应答）与 R3（`[DDB-002] k1`）联合唯一推出 DDB-001 必应答，故其原报
0 可独立核实；R1 的计数在 003 状态两可下可为 1 或 2；R3 查询的 DDB-002
在 R1+R2 下可为应答（坏表是 003）或未应答，取值 [0,1]。

**场景二 · 历史回查（`POST /cross-checks {"version":3}` →
`GET /cross-checks/versions/3` → 列表 → 未核查明示）：**

```
POST .../cross-checks  {"version": 3}      -> HTTP 200
  整批核查 | 所据判定版 v3 (requested) | 轮数=2 ... 全可行情形=8
  R1 需查底单 原报1 possible=[1,2]；R2 需查底单 原报1 possible=[0,1]
  [OK] 历史 v3 还原与取值断言通过（R2 为补报时 [001,002] 计数1）
GET .../cross-checks/versions/3            -> HTTP 200
  [OK] GET versions/3 回查到同一份整份结果 (cc_06d96310def54a5b)
GET .../cross-checks                       -> HTTP 200
  当前生效版 v5；核查记录（倒序）:
   - check=cc_06d963... based=v3 current=False 轮=2 互证=0 需查=2
   - check=cc_f0061e... based=v5 current=True  轮=3 互证=1 需查=2
  [OK] 列表含 v3/v5 两份按版号整份保存的核查记录
GET .../cross-checks/current  （新批 batch_03a6c137... v1 从未核查） -> HTTP 404
  {"detail":{"code":"CROSS_CHECK_NOT_FOUND",
   "message":"批次 batch_03a6c137cd4a4a94 当前生效判定版为 v1，该版尚未做整批互证核查。
              请调用 POST /api/batches/batch_03a6c137cd4a4a94/cross-checks（省略 version
              即核查生效版 v1）；已核查的旧版可通过
              GET /api/batches/batch_03a6c137cd4a4a94/cross-checks 查看记录。",
   "version":1,"current_version":1,"checked":false}}
  [OK] 现行版未核查时返回 404 CROSS_CHECK_NOT_FOUND 并明示如何发起
```

**场景三 · 核查遇上换报（`crosscheck_concurrent_demo.py` 对真实 HTTP）：**

20 表批顺序准备 20 轮相互一致报告（当前 v21；换报前 R1 接入
`['K05','K01','K13','K18','K11','K20','K03','K09','K08','K19']`、
未应答 6）；核查线程发出后等待 0.25s 进入计算窗口，再并发换 R1 为
`['K01']`（计数由同一隐藏状态导出，保证与其余轮相容）：

```
  时序：核查墙钟 0.85s，换报墙钟 0.66s，换报延迟 0.25s，总墙钟 0.91s
  [OK] 核查 HTTP 200
  [OK] 换报 HTTP 200 且 action=replaced
  [OK] 换报发布 v22
  [OK] 核查所据版号冻结为核查开始时的 v21
  [OK] 核查版本来源标记 current_at_check_start
  [OK] 冻结核查还原快照计数自洽
  [OK] 冻结文档中的 R1 是换报前旧载荷
  冻结核查结论：互证通过 20 轮，需查底单 0 轮，引擎 645ms
  [OK] 换报后查现行版 v22 核查 -> 404 CROSS_CHECK_NOT_FOUND 明示
  明示报文：批次 batch_429a9d25994e41b3 当前生效判定版为 v22，该版尚未做
           整批互证核查；请 POST .../cross-checks（省略 version 即核查 v22）
  [OK] 旧版 v21 可按号回查到冻结核查（同一 check_id）
  [OK] 对现行 v22 补核查 -> 200 且基于 v22
  [OK] v22 核查文档含换报后 R1=['K01']
  [OK] 补核查后 /current 返回 v22 结果
  [OK] 记录列表含 v21 冻结记录与 v22 新记录
[OK] 核查遇上换报：冻结版核查整份保存、换报正常生效、旧版可回查、
     新版未核查被明示、补核查后现行版可取。
```

确定性的交错正确性另由 `crosscheck_check.py` 的闸门测试保证（不依赖
计时）：核查引擎内一次性 `Event` 闸门确保换报发生在核查计算窗口内，
断言同上文场景三，全部 PASS。

### 7.5 Docker Compose 配置校验

沙箱无 `docker` 守护进程与 root，无法实建镜像；已下载 Docker Compose
**v2.40.3** 独立二进制（`/tmp/cc-tools/docker-compose`）执行
`docker-compose -f docker-compose.yml config` 与
`config --quiet`，**均 exit 0 / VALID**。渲染结果确认：

- 服务 `meter-review-api`，`image: meter-review-api:latest`，
  `build.context: /workspace`、`dockerfile: Dockerfile`；
- 端口 `8000:8000`（ingress）；环境 `REVIEW_DB_PATH=/data/review.db`；
- 绑定挂载 `./data -> /data`（渲染为 `source: /workspace/data, target: /data`，
  `create_host_path: true`）；`restart: unless-stopped`；
- healthcheck 为 `python -c "import urllib.request; ... /health"`，
  interval 10s / timeout 3s / retries 5 / start_period 5s。

本次新增代码仅使用标准库与既有 `requirements.txt` 依赖
（`app/crosscheck.py` 只 import `app.solver` 与标准库），`Dockerfile`
的 `COPY app ./app` 会自动包含新模块，`docker-compose.yml`、`Dockerfile`、
`requirements.txt` 本次**零改动**（已用 md5/行数核对）。镜像实建冒烟仍建议
在有 Docker 的交付环境执行一次（见第 9 节第 1 条）。

---

## 8. 需求对照

| 需求 | 实现位置 | 实测 |
|---|---|---|
| FastAPI 复核接口 | `app/main.py`（`/api` 下 12 个路径模板 / 15 个操作） | `/docs` 200，原 42 项 + 核查 45 项 HTTP 断言 |
| SQLite 保存报告和判定 | `app/db.py`、`app/service.py` 六张表 + WAL | 全新库自动建表（含 `cross_checks`）；重启后数据在卷中 |
| 建批至多 20 个表号 | `schemas.BatchCreate` + `service.normalize_meter_ids` | 21 表 422、重复/空 422 |
| 同表各轮状态不变 | `solver.py` 全局二值位掩码 + 跨轮约束合取 | 演绎剧本与独立求解比对一致 |
| 按轮补报 / 换报 | `POST .../rounds` 按 `(batch_id, round_no)` upsert，`action` 区分 | demo 中 added→replaced 断言通过 |
| 所有符合计数情形下一致才确认，否则待单测 | 枚举全部可行解 + 位并集分类 | 三态断言、历史版本断言 |
| 重算期间别轮可先完成换报、查询取最近判定 | 锁外求解 + `BEGIN IMMEDIATE` 版本守卫重试 + 版本指针 | 确定性交错测试 + 6 并发突发 + 轮询版本集合 |
| 新报告和判定一起生效 | 单事务写报告/流水/版本/判定/指针后提交 | 版本号严格 2..7 唯一；失败用例无残留 |
| 无解则退回、沿用已生效报告和判定 | 求解不可行 → 回滚 → 409 `NO_SOLUTION` | demo R4 与 self_test 退回断言 |
| 保存失败也退回 | 事务异常 ROLLBACK + 500 `SAVE_FAILED` | 触发器注入失败实测通过 |
| **整批核查：逐轮排除本轮、列出其余轮下本轮计数全部取值** | `app/crosscheck.py` 单次共享扫描 + `service.create_cross_check` | 40 组随机例与逐轮独立枚举对拍 566 项全过；v5 输出 `[1,2]/[0]/[0,1]` 与手算一致 |
| **取值仅原报数标互证通过，其余列需查底单** | `crosscheck.MUTUAL_VERIFIED/NEEDS_BASE_SHEET` + 中文标签/理由 | demo 场景一断言 R2 互证、R1/R3 需查 |
| **可指定判定版号；省略取核查开始时生效版并按版还原报告** | `CrossCheckRequest.version` + `reconstruct_rounds_at_version` 流水重放 | v1/v2/v3/v5/v7 还原断言；`reconstruction_matches_snapshot` 全 true |
| **上百轮×20 表须复用求解、不逐轮全枚举** | 一次 `2^m` 共享扫描按违例轮集合划分；复用 `build_constraints` | 20 表 120 轮引擎 0.79s；复杂度 O(2^m·N) 且带第 2 违例早退 |
| **核查期间同批补报/换报/删报仍可生效** | 核查只读冻结快照、计算在锁外；不碰 `current_version` | 闸门确定性交错 + 真实 HTTP 并发（核查墙钟约 0.85s 窗口内换报发布 v22） |
| **核查结果按所据版号整份保存；失败保留原记录** | `cross_checks` 表 + `result_json` 整文档追加插入 + 短事务回滚 | 触发器插入失败后旧记录仍可查；同版多次核查取最新 |
| **查现行版结果：未核查明示；旧版按号回查** | `GET .../cross-checks/current`、`/versions/{v}`、`/{check_id}`、列表 | 未核查 404 `CROSS_CHECK_NOT_FOUND` 报文断言；v3/v21 回查实测 |
| Docker Compose 启动 | `Dockerfile`、`docker-compose.yml`（本次无需改动，新模块随 `COPY app` 入镜像） | Compose v2.40.3 `config` exit 0；**镜像未在本沙箱实建（见 7.5/第 9 节）** |
| 附可试跑补报、退回与核查 API 请求示例 | `scripts/demo.sh`、`scripts/crosscheck_demo.sh` + 本文第 5、5.1 节 curl | 两个脚本末次运行均 exit 0 |
| 交付前核对改动并自测、写明功能/结果/待办 | 本 README + 四套测试（684 项断言） | `bash scripts/selfcheck.sh` exit 0；见第 7、9 节 |

---

## 9. 待完成的工作 / 已知限制

1. **容器实跑冒烟待在有 Docker 的环境执行**：本交付沙箱内没有 `docker`
   二进制与容器守护进程（也无 root/sudo），因此只做了 Compose 配置校验
   （下载 Compose v2.40.3 二进制执行 `config`，exit 0）和与容器内同一份
   代码/同一锁定依赖的 uvicorn 实测（四套测试 684 项断言全过）。本次新增
   代码无第三方依赖、`Dockerfile` 自动 `COPY app`，镜像构建风险极低；
   建议交付环境执行：
   `docker compose up -d --build && bash scripts/demo.sh && bash scripts/crosscheck_demo.sh`，
   确认镜像构建与健康检查通过（Dockerfile 已带 `HEALTHCHECK`，Compose 也有
   healthcheck）。
2. **无鉴权与操作人审计**：接口（含核查触发与结果）当前面向内网/质检工位，
   未加登录与权限；轮次变更流水记录了动作、版本、时间和备注，但没有操作人
   字段，核查记录也未记录触发人。如需多人使用，建议加 API Key/OAuth 与
   `actor` 列。
3. **无图形质检看板**：目前提供 Swagger UI、JSON API 和 curl 剧本；核查
   结果已含逐轮取值集合与结论，若质检员需要页面，可在 `app/` 外补一个静态页
   （批次/判定表 + 互证/需查底单清单 + 导出 CSV）。
4. **求解器与核查引擎均为精确枚举/单次扫描**：`m ≤ 20` 已满足题目上限；
   判定求解最坏 `2^20` 掩码，核查为一次共享扫描（20 表 120 轮约 0.8s）。
   若未来表数上调、轮次到数千或要求核查亚秒级，建议：对重复 `(mask,count)`
   约束分组复用、DFS + 计数约束传播/早期分类，或把核查放入后台任务并以
   `cross_checks` 记录/轮询驱动（当前同步接口在题目规模下可接受）。
5. **SQLite 单机定位**：适合单试台/单班组与 Compose 单实例；若要多副本
   水平扩展或多工位并发写入，需迁移到 PostgreSQL（SQL 基本兼容，替换
   `app/db.py` 连接层即可；`cross_checks.result_json` 可用 JSONB/text）。
6. **未提供批量导入**：表号与轮次目前通过 JSON 提交；如需从老试台导出文件
   （CSV/Excel）直接导入，可再加导入端点与格式校验。
7. `.pydeps/` 是本沙箱为无 pip/无 root 环境重新安装的本地依赖目录
   （fastapi 0.165.0 等锁定版本，已被 `.gitignore` 与 `.dockerignore`
   排除）；在标准 Docker 或已 `pip install -r requirements.txt` 的环境中
   不需要它。
8. **核查记录不随轮次修订自动失效/重算**：核查按所据版号不可变保存；若该版
   之后同批发生补报/换报/删报，现行版指针前进，`/current` 会明确提示新版
   尚未核查，需对新版再发起一次核查（这正是需求要求的语义）。当前没有
   「版本前进后自动后台补核查」的任务，如需可加调度。

---

## 10. 复现实验的最短路径

```bash
# 终端 A：启动服务（Docker 或本地二选一）
docker compose up -d --build        # 方式一
./scripts/run_local.sh              # 方式二（本机已装依赖时；沙箱用 PYTHONPATH=.pydeps）

# 终端 B：自测与试跑
bash scripts/selfcheck.sh           # 31 + 566 + 42 + 45 = 684 项自动化断言
bash scripts/demo.sh                # 补报/换报/退回全剧本
bash scripts/crosscheck_demo.sh     # 整批核查：互证 / 历史回查 / 核查遇上换报
curl -s http://127.0.0.1:8000/health

# 单独跑核查测试（无需服务的服务层套件 / 需服务的 HTTP 套件）
python3 tests/crosscheck_check.py
python3 tests/crosscheck_http.py http://127.0.0.1:8000
```
