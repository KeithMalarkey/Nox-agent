# Nox Agent 设计摘要

> 当前实现快照：Nox 0.1.0（`src/nox`）｜ 更新：2026-12-10
> 详细实现见 [09-工程实现](09-engineering.md)；设计与代码差异见 [11-实现状态映射](11-implementation-status.md)；安全见 [13-Guardrails](13-guardrails.md)；交付记录见 [DELIVERY_LOG](DELIVERY_LOG.md)。

## 1. 定位

Nox 是一个事件驱动的多 agent 运行时：

- 用户提交目标；
- decomposer 拆成 DAG；
- orchestrator 调度；
- spec / executor / verifier 环形协作；
- 在 Docker 沙箱中执行与验收；
- 交付 workspace 变更、事件记录与 artifacts。

## 2. 运行时拓扑

```
Client / TUI
    │ WebSocket JSON
    ▼
AgentServer（aiohttp）
    │
SessionRunner ── Decomposer（LLM）
    │                 └── TaskGraph
    ├── Scheduler / GlobalScheduler（槽位、tier、保底）
    ├── RingRunner（每个叶子任务）
    │     ├── Specs Agent    → submit_spec
    │     ├── Docker Sandbox → shell / python
    │     ├── Executor Agent → tools
    │     └── Verifier Agent → assert.run → submit_verdict
    ├── Monitor（事件状态机 + hooks）
    └── Orchestrator（steer / abort / escalate）
    │
EventBus → SQLite（先落库再 fan-out）
```

## 3. 角色

| 角色 | 形态 | 职责 |
|---|---|---|
| Decomposer | LLM | goal → DAG；当前只返回 leaf |
| Specs | LLM | 产出 requirements + checks + image + network |
| Executor | LLM + tools | 在容器/workspace 中实现 |
| Verifier | LLM + assert | 执行 checks，提交 verdict |
| Monitor | 规则 | 订阅全量事件，输出 alert |
| Orchestrator | 确定性 | 调度、steer、abort、升级 |

## 4. 任务生命周期

```
created → assigned → spec_writing → spec_ready
        → executing → verifying → passed → done
                     ├─ 断言失败 → executing
                     ├─ spec 缺陷 → spec_writing
                     ├─ 重试耗尽 → failed
                     └─ 依赖失败 → blocked
```

- spec 阶段校验 Check 必填字段与 workspace 相对路径。
- verifier 判定为 spec 缺陷时直接回 spec。
- 每任务 token 预算默认 90k；session 预算默认 500k。

## 5. 事件与持久化

- Event 信封：`event_id / type / ts / session_id / task_id / agent_id / role / source / target / correlation_id / payload / seq`。
- 发布顺序：校验 → `Repo.append_event` 写 SQLite → 投递订阅者。
- SQLite：WAL + `synchronous=FULL`；`Repo` 内 `asyncio.Lock` 串行化写事务。
- 核心表：`users / sessions / task_graphs / tasks / task_edges / agents / events / messages / artifacts / permissions / alerts`。
- 任务 id 持久化为 `<graph_id>:<node_id>`，保证全局唯一。
- 启动恢复：中间态任务标记 `interrupted`；可配置自动 resume。

## 6. Guardrails

| 层 | 控制 |
|---|---|
| 会话 | session 归属、workspace root |
| 镜像 | allowed_images 白名单 |
| 路径 | `.env`/`.git`/密钥受保护；相对路径 |
| Shell | 危险命令 denylist |
| 网络 | 容器默认断网；spec `network=true` 走授权 |
| URL | 拒绝 localhost / 私网 / 保留地址 |
| 容器 | cap-drop ALL、no-new-privileges、pids 限制、`--init` |
| 成本 | session + task 预算、max turns |
| 循环 | monitor hooks、steering 超限 abort |
| 平台 | token 认证、tier、额度原子预留、WS 限流 |

## 7. 关键配置

```toml
[models]
default = "deepseek-flash"

[budget]
default_session_tokens = 500000
task_tokens = 90000

[sandbox]
backend = "docker"
default_image = "python:3.12-slim"
pids_limit = 512
cap_drop = true
no_new_privileges = true

[guardrails]
workspace_root = ""
allowed_images = ["python:3.12-slim"]
max_ws_messages_per_sec = 20
allow_private_urls = false

[scheduler]
max_concurrent = 4
reserved_normal = 1

[recovery]
resume_on_start = false
archive_on_close = false
```

## 8. 已知限制

- `judge` 未配置模型，spec prompt 禁止使用。
- 工具大输出仍是截断，`output_ref` 未实现。
- secret 脱敏、提示注入防护、非 root 容器、内存/磁盘配额未完成。
- Web UI 未实现；TUI 未做交互式端到端测试。
- 全局调度是槽位限流，不是抢占式优先级。

## 9. 相关文档

- [交付日志](DELIVERY_LOG.md)
- [架构图](12-architecture-diagrams.md) / [HTML 预览](architecture.html)
- [工程实现](09-engineering.md)
- [实现状态映射](11-implementation-status.md)
- [Guardrails](13-guardrails.md)
