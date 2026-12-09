# 事件协议与事件类型

> 设计记录：当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

> 状态：v0.1（基于 pi agent 设计）｜ 更新：2026-12-08
> 来源：`@earendil-works/pi-agent-core` 的事件模型（Agent + subscribe）。

## 1. 设计来源

本项目 agent 内部循环与事件模型**沿用 pi agent 的设计**：

- 状态化 `Agent`，通过 `subscribe` 消费事件流。
- 事件按 `agent_start → turn_* → message_* → tool_execution_* → agent_end` 的顺序产生。
- 消息分两层：`AgentMessage`（应用内）与 LLM Message（发给模型），中间由 `convertToLlm` 转换，`transformContext` 做裁剪/压缩。

在此之上，本项目增加**一层全局 EventBus**：

```
Agent 内部事件（pi 兼容，带 agent_id）
        ↓ 转发
全局 EventBus（信封 + 域事件 + 持久化 + 广播）
```

## 2. Agent 事件（pi 兼容）

| 事件 | 载荷 | 说明 |
|---|---|---|
| `agent_start` | — | 一次 run 开始 |
| `turn_start` | — | 新回合（一次 LLM 调用 + 工具执行） |
| `message_start` | `message` | 任意消息开始（user / assistant / toolResult） |
| `message_update` | `assistantMessageEvent` | **仅 assistant**，流式增量（如 `text_delta`） |
| `message_end` | `message` | 消息完成；assistant 完成是工具预检的屏障 |
| `tool_execution_start` | `toolCallId, toolName, args` | 工具开始 |
| `tool_execution_update` | `partialResult` | 工具流式进度（可选） |
| `tool_execution_end` | `toolCallId, result` | 工具结束（含错误） |
| `turn_end` | `message, toolResults` | 回合结束 |
| `agent_end` | `messages` | run 结束，之后不再有循环事件 |

顺序（带工具调用）：

```
agent_start
├─ turn_start
│  ├─ message_start/end {user}
│  ├─ message_start {assistant(toolCall)}
│  ├─ message_update...
│  ├─ message_end {assistant}
│  ├─ tool_execution_start/update/end
│  ├─ message_start/end {toolResult}
│  └─ turn_end
├─ turn_start
│  └─ ... assistant 最终回复 ...
└─ agent_end
```

关键语义（继承 pi）：

- 工具可并行：先串行预检，再并发执行，`tool_execution_end` 按完成顺序发，但 toolResult 消息按 assistant 源顺序排列。
- `beforeToolCall` 在参数校验后、执行前运行，可拦截。
- `afterToolCall` 在执行后、`tool_execution_end` 前运行，可改写结果。
- `abort()` 取消当前 run；`waitForIdle()` 等待完全结束。
- steering（运行中插入）与 follow-up（结束后追加）队列。

## 3. 总线信封

```json
{
  "event_id": "evt_01H...",
  "type": "agent.message_end",
  "ts": 1765000000000,
  "session_id": "ses_01H...",
  "task_id": "task_01H...",
  "agent_id": "agent_01H...",
  "role": "executor",
  "source": "agent:agent_01H",
  "target": null,
  "correlation_id": null,
  "payload": {}
}
```

- `type` 统一命名空间前缀：`session.* / task.* / agent.* / tool.* / permission.* / message.* / budget.* / sandbox.* / user.*`
- pi 的 `agent_start` 等映射为 `agent.started` 等（见 §4）。
- `source` 形如 `agent:<id>`、`supervisor:orchestrator`、`tool:<name>`、`client:tui`。
- `target` 为空表示广播；有值时表示定向事件（仍需订阅方过滤）。

## 4. 域事件清单

### session
`session.created` `session.closed` `session.resumed`
`budget.updated` `budget.consumed` `budget.exceeded`

### task
`task.created` `task.decomposed` `task.assigned` `task.started`
`task.spec_ready` `task.executed` `task.verified`
`task.failed` `task.retried` `task.completed` `task.cancelled`

### agent（映射 pi 事件）
`agent.started` `agent.turn_started` `agent.message_started`
`agent.message_delta` `agent.message_completed` `agent.turn_completed`
`agent.completed` `agent.failed` `agent.aborted`

### tool
`tool.requested` `tool.completed`

### permission
`permission.requested` `permission.responded`

### message（agent 间通信）
`message.sent` `message.delivered` `message.replied`

### sandbox
`sandbox.created` `sandbox.exec` `sandbox.destroyed`

### user
`user.input` `user.steer` `user.follow_up` `user.cancel` `user.permission`

## 5. 请求 / 响应

- 用 `correlation_id` 关联：请求事件的 `event_id` 写入响应事件的 `correlation_id`。
- 授权：`permission.requested(correlation_id=…)` → 客户端回 `permission.responded(correlation_id=…)`；超时默认拒绝。
- agent 间消息：`message.sent(correlation_id=…)` → `message.replied(correlation_id=…)`。
- 工具调用不需要跨进程关联：`toolCallId` 只在 agent 循环内使用。

## 6. 派发语义

- 单进程 asyncio，`bus.publish(event)` 的顺序：
  1. 校验信封
  2. **写 SQLite**（write-ahead）
  3. 投递到各订阅者的内存队列
- 顺序：全局按 append 顺序；每个 agent 的 turn/message 事件天然 FIFO（单循环产生）。
- 订阅者过滤维度：`type` 前缀、`session_id`、`task_id`、`role`。
- 慢订阅者不阻塞发布：每订阅者独立队列，满则丢弃/合并 UI 类事件（不丢关键事件）。
- 关键订阅者（持久化、预算计量、授权闸门）在发布路径内同步执行；UI/观测类异步。

## 7. 持久化

- **除流式增量外全量落库**：`agent.message_delta`、`tool_execution_update` 不写库。
- 只保存 `message_end` 的完整消息与 `tool_execution_end` 的最终结果。
- 目的：避免 SQLite 被 token 级事件撑爆，同时保证可 replay。
- 事件表：`events(event_id PK, session_id, task_id, agent_id, type, ts, correlation_id, payload JSON)`。

## 8. 流式粒度

- pi 在 agent 流上逐 delta 发 `message_update`。
- 总线上转成 `agent.message_delta`，**向 UI 合并推送**（约 50ms 一批），不落库。
- 上下文与 replay 只依赖 `message_end`。

## 9. 与 pi 的差异

| 点 | pi agent | 本项目 |
|---|---|---|
| 订阅范围 | 每个 Agent 自己的 subscribe | 全局总线广播 + 过滤 |
| 持久化 | session 存 JSONL | SQLite，事件先落库 |
| 工具错误 | handler 抛异常，agent 捕获转 tool error | 同一语义，序列化为 `{ok:false,error}` 信封 |
| 中断 | steering / follow-up 队列 | 转成 `user.steer` / `user.follow_up` 事件后进入同一队列 |
| 多 agent | 单 agent | 事件带 `agent_id / task_id / role`，supervisor 可全量订阅 |

## 10. 保留策略（已定）

- **按 session 归档**：session 结束后整体归档（独立归档文件或 `archived` 标记）。
- **定期压缩**：清理 token 级增量与超长工具输出原文，只保留摘要与 `output_ref`；task / agent 的关键节点事件保留。
- 归档数据仍可按 session replay。

## 11. 订阅范围（已定）

| 订阅者 | 范围 |
|---|---|
| monitor（supervisor） | **全量事件** |
| orchestrator（supervisor） | 仅 `task.*`、`budget.*` |
| TUI / 本地客户端 | 默认 UI 类 + 状态类；可切全量调试模式 |

## 12. 中断 / Steering（已定）

- **TUI 与本地客户端都支持 steering**（运行中插入指令）。
- `user.steer` 事件定向到目标 agent，进入其 steering 队列；`user.follow_up` 进入 follow-up 队列。
- `user.cancel` → `abort()`；`user.permission` → 授权响应。
