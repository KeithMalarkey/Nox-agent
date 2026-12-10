# 需求规格

> **我给你的交付**：这份需求规格是我根据你的口述整理的，作为我后续实现和验收的依据。
> 当前实现状态见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。
> 状态：v1.0 ｜ 更新：2026-12-08

我按你的目标整理了下面这些内容：功能范围、非功能约束和验收场景。

## 1. 我交付的产品定位

**Nox** 是我为你实现的多用户 agent 服务。你提交目标后，我会把它拆成任务图，调度多个 agent 在沙箱里执行、验收，最后把 workspace 变更和报告交给你。

## 2. 用户与场景

| 角色 | 场景 |
|---|---|
| 普通用户 | 提交任务、观察进度、运行中 steering、审批高风险操作、查看产物 |
| VIP 用户 | 同上，任务优先级更高、额度更大 |
| 管理员 | 配置模型、镜像白名单、额度策略、查看全局状态 |

## 3. 功能需求

| 编号 | 需求 | 验收点 |
|---|---|---|
| FR-1 | 会话与任务提交 | 创建 session，提交 goal + workspace + 预算 |
| FR-2 | 任务拆解 | decomposer 产出 DAG，校验无环、深度、叶子可验收 |
| FR-3 | Worker 环形流 | spec → executor → verifier，失败按类型回退 |
| FR-4 | Supervisor 调度 | 任务表、动态优先级、并发、blocked、升级 |
| FR-5 | 沙箱执行 | 每 task 一容器，workspace volume 挂载，镜像由 spec 指定 |
| FR-6 | 工具系统 | 按 role 下发工具集；宿主授权、容器执行；结果信封 |
| FR-7 | 事件总线 | 进程内 pub/sub，事件先落库再派发，可 replay |
| FR-8 | 客户端 | TUI 已实现；WebSocket 协议已就绪，Web 前端未实现 |
| FR-9 | 授权与安全 | `web.fetch` 走授权 broker；容器网络默认关闭，细粒度联网授权未实现 |
| FR-10 | 多用户 | 账号、tier、额度、普通用户保底并发 |
| FR-11 | 恢复与归档 | 崩溃后恢复；session 归档；事件压缩 |
| FR-12 | 可观测性 | 事件流、预算、agent 状态、工具调用可查 |

## 4. 非功能需求

| 编号 | 需求 | 目标 |
|---|---|---|
| NFR-1 | 崩溃恢复 | 已确认事件不丢（write-ahead）；恢复后任务可继续 |
| NFR-2 | 跨平台 | Windows / Linux / macOS 可运行（Docker 提供隔离） |
| NFR-3 | 可扩展 | 新增工具 / role / 模型无需改核心循环 |
| NFR-4 | 隔离 | 跨用户数据不可见；容器不持久；只挂载指定 workspace |
| NFR-5 | 成本可控 | session 级 token 预算 + task 级预算（默认 90k）；每 agent max turns |
| NFR-6 | 可测试 | 核心逻辑可脱离 Docker 与真实 LLM 单测 |

## 5. 技术约束

- Python 3.11+（实际开发环境 3.12），asyncio。
- **uv** 管理依赖与虚拟环境（`uv.lock` 已提交）。
- SQLite（WAL + `synchronous=FULL`）。
- Docker（CLI 调用，已实测）。
- OpenAI 兼容的 LLM API（流式 + tool calling）；当前使用 DeepSeek `deepseek-flash`。
- 前端：Textual（TUI）；WebSocket 服务已实现，Web 前端未实现。

## 6. 范围之外（首版）

- 分布式部署 / 多机调度。
- 计费系统与支付。
- 移动端。
- 代码托管平台深度集成（PR 创建等）。

## 7. 验收场景

1. **Happy path**：提交"实现一个 CLI"，decomposer 拆解，spec/executor/verifier 闭环，产物落 workspace。
2. **断言失败回退**：verifier 某条 check 失败，任务回 executor；spec 错误时回 spec。
3. **崩溃恢复**：executing 中途 kill 进程，重启后任务标 `interrupted` 并可重新派发。
4. **授权拒绝**：executor 请求联网，用户拒绝，工具收到拒绝结果并继续。
5. **Steering**：运行中插入"改用 pytest"，executor 下一回合采纳。
6. **并发**：两张无依赖任务图同时执行，资源上限生效。
7. **预算耗尽**：session 预算用尽，任务终止并发出 `budget.exceeded`。
