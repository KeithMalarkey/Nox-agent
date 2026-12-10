# 实现状态映射

> **我给你的交付**：这是我给你的设计 → 代码对照表，说明我把哪些设计落成了代码、哪些有偏差。
> 更新：2026-12-09 ｜ 你验收时可以直接对照代码路径和测试结果。
> 修改架构/模块后，我会同步更新本文档和 [工程实现](09-engineering.md)。

下面是我逐项对照的代码落点和状态。

## 1. 我交付的当前快照

| 项 | 值 |
|---|---|
| 产品名 | **Nox** |
| 发行包名 | `nox-agent` |
| Python 包 | `nox`（`src/nox`） |
| CLI | `uv run nox ...`（`nox = "nox.__main__:main"`） |
| 版本 | 0.1.0 |
| 构建 | uv（`uv.lock` 已提交） |
| 测试 | 78 passed（Docker 引擎不可用时 1 个 Docker 测试 skip） |
| 质量 | ruff 全绿 |
| 默认模型 | DeepSeek `deepseek-flash` |
| 默认沙箱 | Docker `python:3.12-slim` |
| 最近验证 | 3 任务 todo CLI：3/3 done，165,380 tokens，16 个 unittest 通过 |

## 2. 模块映射

| 设计主题 | 设计文档 | 实际代码 | 状态 |
|---|---|---|---|
| 需求 / 验收场景 | 00 | `tests/*` + 真实运行 | ✅ |
| 原始设计与决策 | 01 | —（历史记录） | 📝 |
| 工具系统 | 02 | `tools/registry.py`、`tools/builtin/*` | ✅ |
| 事件协议 | 03 | `events.py`、`server/connection.py` | ✅ |
| 任务模型 / 状态机 | 04 | `models.py`、`runtime/session.py` | ✅（有偏差） |
| Agent 循环 / 上下文 | 05 | `agent/loop.py`、`agent/context.py` | ✅（有偏差） |
| Supervisor | 06 | `runtime/{decomposer,monitor,orchestrator}.py` | ✅（有偏差） |
| 持久化 / 恢复 | 07 | `storage/{db,repo,archive}.py`、`runtime/recovery.py` | ✅ |
| 客户端 | 08 | `server/*`、`tui/app.py` | ✅（基础版） |
| 工程实现 | 09 | 全部 `src/nox` | ✅ |
| 平台 / 多租户 | 10 | `[auth]` / `[scheduler]` / `users` 表 | ✅（基础版） |
| 工具名 / 模型适配 | — | `tools/registry.py`、`agent/messages.py` | ✅ |
| 任务预算 / 死循环保护 | — | `runtime/ring.py`、`runtime/orchestrator.py` | ✅ |
| 任务 id 全局唯一 | 04 | `models.TaskGraph.prefix_node_ids()` | ✅ |
| Guardrails | 13 | `guardrails/policy.py` + server/tools/sandbox | ✅ P0 |

## 3. 与设计文档的主要偏差

### 3.1 包名与产品名

- 设计阶段使用 `agentrt`；现已重命名为 **Nox**。
- 代码路径 `src/nox`，CLI `nox`，配置示例中的 key 路径 `~/.nox/deepseek.key`。
- 旧文档中的 `agentrt` 字样仅作为历史记录保留。

### 3.2 数据模型

- 设计写的是 pydantic；实际使用 **dataclass + 手写 JSON Schema 子集校验**，pydantic 已从依赖中移除。
- `Check.from_dict()` 现在按 kind 校验必填字段：
  - `shell` → 非空 `cmd`
  - `file_exists` → `path`
  - `file_contains` / `regex` → `path` + `pattern`
  - `json_schema` → `path` + `expect.schema`
  - `judge` → `prompt`
- 所有 `path` 必须是 workspace 相对路径，拒绝绝对路径与 `..`。

### 3.3 任务模型

- 节点 id 持久化前会加 graph 前缀：`<graph_id>:<node_id>`。
  原因：`tasks.id` 是全局主键，不同 session 的 `readme` / `tests` 会互相覆盖。
- 每个任务新增 **token 预算**：`[budget].task_tokens`（默认 90,000）。
- replan 只接受 decomposer 返回的**单叶子**计划；失败原因含 `budget` 时不 replan。
- 恢复：启动时把中间态任务标记 `interrupted`；`[recovery].resume_on_start` 可自动重跑。

### 3.4 执行与监控

- monitor 是无 LLM 的事件状态机 + hook；orchestrator 是确定性动作层。
- 同一 agent steering 超过 2 次后直接 `abort()`（设计只写了升级）。
- verifier 判定为 spec 缺陷（`Malformed check`、`missing cmd` 等）时直接回 spec，不再浪费 executor 重试。
- 全局并发由 `GlobalScheduler` 控制：`max_concurrent` + `reserved_normal` 保留位。

### 3.5 工具与模型适配

- DeepSeek 要求工具名匹配 `^[a-zA-Z0-9_-]+$`；发送前 `fs.read` → `fs_read`，响应映射回内部名。
- `judge` 检查保留在代码中，但当前没有配置 judge 模型，spec prompt 已禁止使用。
- `ask_user` 需要运行时注入回调，CLI 默认不可用。
- 容器默认断网；`web.fetch` 走宿主网络并经过权限 broker，但容器内 `pip install` 还没有细粒度授权。

### 3.6 客户端

- 服务端为 aiohttp WebSocket，JSON 帧。
- 已实现：`auth.login`、`session.create/list/resume/close/archive/compact`、`task.submit/cancel/list/show`、`user.steer`、`permission.respond`、`subscribe/unsubscribe`、`config.get/set`、`run.resume`、`ping`。
- `user.follow_up` 目前返回未接入。
- TUI 是单文件 `tui/app.py`，支持 `/new`、`/steer`、`/approve`、`/deny`、`/tasks`、`/stop`、`/quit`。

### 3.7 文档结构

- `docs/01`–`docs/08` 是设计记录，保留当时的推理与取舍。
- **`docs/09-engineering.md`** 描述实际目录、模块、配置与生命周期。
- 本文档记录偏差；冲突时以 09 + 本文档为准。

### 3.8 Guardrails（P0 已实现）

- workspace root、session 归属、镜像白名单、受保护路径、shell denylist、SSRF 防护。
- 容器：`--cap-drop ALL`、`no-new-privileges`、`--pids-limit`、`--init`、默认断网。
- spec 可声明 `network=true`，runtime 通过 permission broker 请求用户批准。
- 额度预留：`create_session_with_quota` 在事务内检查并预留运行中 session 的 `budget_total`。
- WebSocket 消息限流；CI 工作流已加入。
- 未完成：secret 脱敏、提示注入防护、非 root 容器、磁盘/内存配额、`output_ref`、`guardrail.decision` 审计事件、全局 kill switch。

## 4. 验证方式

```powershell
uv sync
uv run pytest -q
uv run ruff check src tests
uv run nox demo-e2e
```

真实链路（需要 key 与 Docker）：

```powershell
uv run nox run "<goal>" --workspace <dir> --budget 300000
```

## 5. 维护约定

- 新增/删除模块时，同步更新 09 的目录结构。
- 改变预算、状态机、事件类型、RPC 方法时，同步更新 04/05/06/07/08 与本文档。
- 设计文档可以保留历史内容，但必须在文首标注"设计记录，实现见 09/11"。
