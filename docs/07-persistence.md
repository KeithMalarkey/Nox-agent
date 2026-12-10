# 持久化与恢复（SQLite）

> 设计记录：当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)；schema 以 `src/nox/storage/schema.sql` 为准。

## 0. 实现偏差（以代码为准）

- 实际 schema 额外包含 `users`（tier / quota）、`sessions.tier/archived/archive_path`。
- 没有独立 writer 队列：`Repo` 用 `asyncio.Lock` 串行化写事务。
- `messages` 表存在；事件仍是事实来源。
- 归档/压缩已实现（`storage/archive.py` + CLI `archive/compact`）。
- 启动恢复标记 `interrupted`；`[recovery].resume_on_start` 可自动重跑。
- 新增 `budget_accounts` / `budget_reservations`（预扣账本与 TTL）、`checkpoints`（agent messages、spec、workspace manifest）、`actions`（工具调用副作用日志）。
- resume 会保留 task spec 并加载 checkpoint；已成功的 action 直接回放，未完成的 action 标记 `unknown`。

> 状态：v0.1（提案）
> 目标：崩溃后能恢复到"可继续执行"的状态，且全链路可审计、可 replay。

## 1. 目标与非目标

| 目标 | 说明 |
|---|---|
| 崩溃恢复 | 进程/系统崩溃后，session、任务表、消息、预算可恢复 |
| 可审计 | 每个决策、工具调用、授权都有记录 |
| 可 replay | 按事件重建状态，用于调试与复现 |
| 多租户隔离 | 所有数据按 `user_id / session_id` 作用域查询 |

非目标：分布式一致性、跨机 HA、实时同步（首版单机）。

## 2. 存储分层

| 数据 | 位置 | 说明 |
|---|---|---|
| 事件、任务、消息、预算、授权、告警 | SQLite | 事实来源 |
| workspace、大产物、归档 | 文件系统 | 路径 + 哈希登记在库 |
| 容器内环境 | 不持久 | 每 task 一个容器，结束即销毁 |

## 3. 表结构

```sql
CREATE TABLE sessions (
  id            TEXT PRIMARY KEY,
  user_id       TEXT NOT NULL,
  status        TEXT NOT NULL,           -- running | closed | crashed | recovering
  budget_total  INTEGER NOT NULL,
  budget_used   INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);

CREATE TABLE tasks (
  id            TEXT PRIMARY KEY,
  session_id    TEXT NOT NULL,
  graph_id      TEXT NOT NULL,
  parent_id     TEXT,
  title         TEXT NOT NULL,
  goal          TEXT,
  kind          TEXT NOT NULL,           -- leaf | composite
  status        TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 0,
  depth         INTEGER NOT NULL DEFAULT 0,
  image         TEXT,
  spec_json     TEXT,                    -- requirements + checks
  attempts_json TEXT,                    -- {spec, executor, verifier}
  budget_used   INTEGER NOT NULL DEFAULT 0,
  container_id  TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX idx_tasks_session_status ON tasks(session_id, status);

CREATE TABLE task_edges (
  graph_id TEXT NOT NULL,
  node_id  TEXT NOT NULL,
  dep_id   TEXT NOT NULL,
  PRIMARY KEY (graph_id, node_id, dep_id)
);

CREATE TABLE agents (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT,
  role       TEXT NOT NULL,              -- specs | executor | verifier | decomposer
  model      TEXT,
  status     TEXT NOT NULL,              -- idle | running | lost
  created_at INTEGER NOT NULL
);

CREATE TABLE events (
  seq            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id       TEXT UNIQUE NOT NULL,
  session_id     TEXT NOT NULL,
  task_id        TEXT,
  agent_id       TEXT,
  type           TEXT NOT NULL,
  ts             INTEGER NOT NULL,
  correlation_id TEXT,
  payload_json   TEXT NOT NULL
);
CREATE INDEX idx_events_session_seq ON events(session_id, seq);
CREATE INDEX idx_events_task_seq    ON events(task_id, seq);

CREATE TABLE messages (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT,
  agent_id   TEXT NOT NULL,
  turn       INTEGER,
  role       TEXT NOT NULL,
  content_json TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_messages_agent ON messages(agent_id, id);

CREATE TABLE artifacts (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT NOT NULL,
  path       TEXT NOT NULL,
  sha256     TEXT NOT NULL,
  size       INTEGER,
  kind       TEXT,
  created_at INTEGER NOT NULL
);

CREATE TABLE permissions (
  id            TEXT PRIMARY KEY,
  session_id    TEXT NOT NULL,
  task_id       TEXT,
  kind          TEXT NOT NULL,           -- network | image | budget | path
  request_json  TEXT NOT NULL,
  response      TEXT,                    -- approved | denied | timeout
  status        TEXT NOT NULL,
  expires_at    INTEGER,
  created_at    INTEGER NOT NULL
);

CREATE TABLE alerts (
  id         TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  task_id    TEXT,
  agent_id   TEXT,
  hook       TEXT NOT NULL,
  level      TEXT NOT NULL,
  payload    TEXT NOT NULL,
  created_at INTEGER NOT NULL
);

CREATE TABLE schema_version (
  version    INTEGER PRIMARY KEY,
  applied_at INTEGER NOT NULL
);
```

- 时间统一用 Unix 毫秒。
- `messages` 是查询/恢复优化表；`events` 仍是事实来源，两者在同一事务写入。
- `task_edges` 与 `tasks` 一起重建 DAG。

## 4. 写入路径

```
bus.publish(event)
  → 校验信封
  → BEGIN IMMEDIATE
      INSERT event
      UPSERT task / session / agent / budget
      （message_end 时同事务写 messages）
  → COMMIT
  → 投递到订阅者队列
```

- **先落库、再派发**，保证崩溃时不会"事件丢了但动作做了"。
- **单写者**：一个 asyncio 写队列串行化写事务，读者用独立连接。
- SQLite 参数：
  - `journal_mode=WAL`
  - `synchronous=FULL`（崩溃安全优先；性能可接受）
  - `foreign_keys=ON`
  - `busy_timeout=5000`
- 幂等：`event_id` 唯一，恢复重放用 `INSERT OR IGNORE`。

## 5. 崩溃恢复流程

启动时：

1. 打开数据库，执行迁移（`schema_version`）。
2. 找出 `status='running'` 的 session，标记 `recovering`。
3. 加载 `tasks + task_edges`，重建任务表与 DAG。
4. 处于中间态的任务（`assigned / spec_writing / executing / verifying`）标记 `interrupted`。
5. `agents.status='running'` 的标记 `lost`。
6. 按 `session_id` 标签查 Docker 容器：存在则 kill + remove（避免孤儿容器和双写）。
7. 重建就绪堆，`orchestrator` 恢复调度。
8. 发 `system.recovered` 事件，UI 显示恢复摘要。

恢复策略（`[建议]`）：

- **重跑当前阶段**，而不是续跑半截：
  - `executing` → 重新派发 executor（workspace 已有产物，可继续）；
  - `verifying` → 重新执行 checks；
  - `spec_writing` → 重新生成 Spec。
- 崩溃不计入 retry 次数。
- 大产物在 workspace 中仍在，按 `artifacts` 表做存在性/哈希校验。

## 6. Replay

| 模式 | 用途 | 做法 |
|---|---|---|
| 状态重建（默认） | 快速恢复 | 从表读取 task / message / budget，重建内存 |
| 全量 replay | 调试、复现 | 按 `seq` 顺序应用事件，跳过外部副作用，工具结果用 `output_ref` |

- 事件 payload 必须自包含（含关键参数与结果摘要），不能只存引用。
- 副作用（联网、docker exec）在 replay 中标记为 `replayed`，不真正执行。

## 7. 归档与压缩

- session `closed` 后：事件归档到 `archives/session_<id>.sqlite`（或同库 `archived=1`），主库只留摘要与索引。
- 定期压缩：
  - 删除/折叠超长工具输出，保留摘要 + `output_ref`；
  - 保留所有任务状态迁移与 agent 关键节点；
  - 增量事件（token delta）本来就不入库。
- 保留期默认 30 天，可配。

## 8. 一致性边界

- SQLite 事务覆盖"事件 + 状态"。
- 容器、网络、文件写入不在事务内：
  - 崩溃后一律**重新验证**，不信任"上次可能完成"；
  - 外部调用尽量带幂等键（如 request id），失败可安全重试。
- token 用量按 provider 响应持久化，允许少量漂移（以账本为准）。

## 9. 多租户

- 每张业务表带 `session_id`（间接关联 `user_id`）。
- 所有查询必须带 session 作用域；禁止跨 session 的 `SELECT`。
- 后续可选：SQLCipher 加密、按用户分库。

## 10. 已定结论

1. 访问层：**raw SQL + repository**（aiosqlite），不引入 ORM。
2. `messages` **单独建表**（与 events 同事务写入）。
3. `synchronous=FULL`，崩溃安全优先。
4. 恢复时**重跑当前阶段**，崩溃不计 retry。
5. 归档：独立文件、保留 30 天，可配。
