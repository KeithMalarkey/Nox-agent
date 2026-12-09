# Agent 项目文档索引

> 更新：2026-12-08

## 文档

| 编号 | 文档 | 状态 |
|---|---|---|
| 00 | [需求规格](00-requirements.md) | v1.0 已定 |
| 01 | [设计记录](01-design-notes.md) | v0.2 进行中（02–10 已覆盖） |
| 02 | [工具系统](02-tool-system.md) | v1.0 已定 |
| 03 | [事件协议与事件类型](03-event-protocol.md) | v1.0 已定（pi 模型） |
| 04 | [任务模型与状态机](04-task-model.md) | v1.0 已定（多用户外围延后） |
| 05 | [Agent 循环与上下文管理](05-agent-loop.md) | v1.0 已定 |
| 06 | [Supervisor 逻辑](06-supervisor.md) | v1.0 已定 |
| 07 | [持久化与恢复](07-persistence.md) | v1.0 已定 |
| 08 | [客户端接入](08-clients.md) | v1.0 已定 |
| 09 | [工程实现](09-engineering.md) | v1.0 已定 |
| 10 | [平台与多租户](10-platform.md) | v0.1 外围 |

## 已定决策速查

| 主题 | 结论 |
|---|---|
| 语言 / 框架 | Python，无框架，自研 runtime |
| 架构 | 事件驱动，进程内 pub/sub EventBus（双向） |
| 持久化 | SQLite；日志与交付物持久化，容器环境不保留 |
| Agent 层次 | Worker（spec / executor / verifier 三个独立 agent） + Supervisor（decomposer / monitor / orchestrator） |
| 协作 | 环形流：spec → executor → verifier → 未通过回 spec |
| 验收 | 混合 spec：requirements + checks（auto 断言 + judge） |
| 终止 | spec 规则 / session 级 token 预算 / max turns |
| 沙箱 | Docker，每 task 一容器，spec 指定镜像，workspace volume 挂载 |
| 网络 | 默认断网，需授权；超时拒绝 |
| 工具 | 宿主侧描述与授权，容器内执行；按 role 下发 toolset |
