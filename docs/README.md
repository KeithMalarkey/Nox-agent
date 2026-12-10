# Nox 文档索引

> 实现版本：Nox 0.1.0（`src/nox`，CLI `nox`）｜ 更新：2026-12-10
> 当前验证：**78 passed**（Docker 引擎不可用时 1 个 Docker 测试 skip）；ruff 全绿；DeepSeek + Docker 真实链路已跑通。
> **交付记录看 [DELIVERY_LOG](DELIVERY_LOG.md)；当前设计看 [AGENT_DESIGN](AGENT_DESIGN.md)。**

## 文档

| 编号 | 文档 | 类型 | 状态 |
|---|---|---|---|
| — | [交付日志](DELIVERY_LOG.md) | **交付记录** | 持续更新 |
| — | [Agent 设计摘要](AGENT_DESIGN.md) | **当前设计** | v1.0 |
| 00 | [需求规格](00-requirements.md) | 需求 | v1.0 |
| 01 | [设计记录](01-design-notes.md) | 历史设计 | 保留 |
| 02 | [工具系统](02-tool-system.md) | 设计 | 已实现 |
| 03 | [事件协议](03-event-protocol.md) | 设计 | 已实现 |
| 04 | [任务模型与状态机](04-task-model.md) | 设计 | 已实现（有偏差） |
| 05 | [Agent 循环与上下文](05-agent-loop.md) | 设计 | 已实现（有偏差） |
| 06 | [Supervisor 逻辑](06-supervisor.md) | 设计 | 已实现（有偏差） |
| 07 | [持久化与恢复](07-persistence.md) | 设计 | 已实现 |
| 08 | [客户端接入](08-clients.md) | 设计 | 已实现（基础版） |
| 09 | [工程实现](09-engineering.md) | **实际实现** | v2.0 |
| 10 | [平台与多租户](10-platform.md) | 设计 | 基础版已实现 |
| 11 | [实现状态映射](11-implementation-status.md) | **实现对照** | v1.0 |
| 12 | [架构图](12-architecture-diagrams.md) | **图形** | v1.0（含 [HTML 预览](architecture.html)） |
| 13 | [Guardrails](13-guardrails.md) | **安全** | P0 已实现 |

## 架构快照

```
用户 / WebSocket 客户端 / TUI
        │
        ▼
EventBus（先写 SQLite，再投递订阅者）
        │
        ▼
SessionRunner
  ├── Decomposer（LLM）→ TaskGraph（DAG）
  ├── TaskTable + wave 调度
  ├── GlobalScheduler（跨会话槽位 / 普通用户保留位）
  └── RingRunner（每个叶子任务）
        ├── specs    → submit_spec（Check 校验）
        ├── DockerSandbox（每 task 一容器，workspace volume）
        ├── executor → 工具执行
        └── verifier → assert.run → submit_verdict
                │
                ├── 失败 → executor 重试 / spec 重写 / 单叶子 replan
                └── monitor hooks → orchestrator steer / abort / escalate
```

## 已定决策速查（与代码一致）

| 主题 | 实际结论 |
|---|---|
| 语言 / 构建 | Python 3.11+，**uv** 管理依赖与虚拟环境 |
| 架构 | 事件驱动，进程内 pub/sub EventBus |
| 持久化 | SQLite（WAL + `synchronous=FULL`），事件先落库再派发 |
| Agent 层次 | Worker（spec / executor / verifier）+ Supervisor（decomposer / monitor / orchestrator） |
| 协作 | 环形流：spec → executor → verifier，失败按类型回退 |
| 验收 | requirements + checks；`judge` 暂未配置，spec prompt 禁止使用 |
| 终止 | checks / session 预算 / **task 预算 90k** / max turns |
| 沙箱 | Docker，每 task 一容器，workspace volume 挂载；cap-drop / no-new-privileges / pids 限制 |
| 网络 | 容器默认断网；spec 声明 `network=true` 后走用户授权 |
| 工具 | 按 role 下发；工具名对 DeepSeek/OpenAI 做规范化 |
| Guardrails | workspace root、session 归属、镜像白名单、受保护路径、shell denylist、SSRF、WS 限流 |
| 任务 id | 持久化时加 graph 前缀，保证全局唯一 |
| 恢复 | 启动标记 `interrupted`，可配置自动 resume |
| 客户端 | aiohttp WebSocket + JSON 帧；Textual TUI |

## 阅读顺序

1. 先看 [DELIVERY_LOG](DELIVERY_LOG.md)：我交付了什么、如何验证、对应提交。
2. 再看 [AGENT_DESIGN](AGENT_DESIGN.md)：当前 Agent 的设计摘要。
3. 想看结构：打开 [架构图](12-architecture-diagrams.md) 或 [HTML 预览](architecture.html)。
4. 需要实现细节：看 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。
5. 安全相关：[13-Guardrails](13-guardrails.md)。
6. 需要理解背景时，按需读 01–08；它们是设计记录，不是当前代码规范。
