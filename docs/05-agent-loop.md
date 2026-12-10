# Agent 循环与上下文管理

> 设计记录：当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

## 0. 实现偏差（以代码为准）

- 上下文压缩目前是**裁剪 + 工具输出截断**，没有 LLM 摘要；摘要参数保留设计位。
- 每次 agent 调用还受**任务级预算**约束（默认 90k），不只是 session 预算。
- 发送给 provider 的工具名会规范化（`fs.read` → `fs_read`），回包再映射回内部名。
- `judge` 检查未配置模型，spec prompt 已禁止使用。
- `max_turns` 默认 30，每回合 tool_calls 上限 10。

> 状态：v0.1（提案，基于 pi agent）
> 说明：标 `[本项目]` 的是结合现有架构的落地选择，标 `[待确认]` 的需要作者拍板。

## 1. 单个 Agent 的构成

每个 worker 是一个 pi 式 `Agent` 实例：

| 组成 | 说明 |
|---|---|
| system prompt | 由用户指定的 role label / description 生成 |
| model | 每个 role 可配不同模型与 thinking level |
| tools | 按 role 下发的 toolset（见 02 文档） |
| messages | `AgentMessage[]`，含 user / assistant / toolResult / 自定义消息 |
| state | `isStreaming`、`streamingMessage`、`pendingToolCalls`、`errorMessage` |
| session_id | 供 provider 缓存 |

`[本项目]` 一个 agent 实例只服务一个任务的一个 role，任务结束后可回收复用。

## 2. 消息模型

- `AgentMessage` 支持：
  - 标准：`user` / `assistant` / `toolResult`
  - 自定义：`agent_msg`（agent 间消息）、`notification`、`artifact` 等
- 每次请求前经两级转换：

```
AgentMessage[] → transformContext() → AgentMessage[] → convertToLlm() → LLM Message[]
```

  - `transformContext`：裁剪旧消息、注入任务上下文、压缩。
  - `convertToLlm`：过滤 UI 消息，把自定义消息转成 LLM 可读的 user 内容。

- `[本项目]` `agent_msg` 在 `convertToLlm` 中转为 user 消息：

```
[from executor | task_123]
<内容>
```

避免模型把"其他 agent 说的话"误当成系统指令。

## 3. 循环流程

```
agent_start
└─ turn_start
   ├─ prepareRequest          注入任务 brief / 恢复持久化上下文
   ├─ LLM 流式请求
   │  ├─ message_start
   │  ├─ message_update       token 增量
   │  └─ message_end
   ├─ 若有 tool_calls
   │  ├─ beforeToolCall       参数校验 + 权限 + 沙箱路由
   │  ├─ 并行执行（sequential 工具单独排队）
   │  ├─ afterToolCall        截断 + 落库
   │  └─ toolResult 消息
   ├─ finishTurn              决定 continue / end
   └─ turn_end
└─ agent_end
```

- `max_turns`：单次 run 的回合上限（`[本项目]` 默认 30，可配）。
- 停止条件：无 tool_calls、`finishTurn` 返回 `end`、达到 `max_turns`、用户 abort、预算耗尽、provider 错误。
- `abort()` 必须能中断流式请求与运行中的容器命令。

## 4. 上下文构建

### 4.1 分层

| 层 | 内容 | 生命周期 |
|---|---|---|
| 系统层 | role 定义、行为约束、输出格式要求 | 固定 |
| 任务 brief | 目标、spec、依赖产物摘要、镜像与 workspace 路径 | 每次请求注入 |
| 工作消息 | user / assistant / toolResult | 持续增长 |
| 摘要层 | 旧回合压缩后的 summary | 触发压缩时生成 |

### 4.2 压缩策略

`[本项目]` 在 `transformContext` 中实现：

1. 消息数或 token 超过阈值（如上下文窗口 70%）触发；
2. 保留系统层、任务 brief、最近 N 个回合（默认 8）；
3. 更早的回合压成一条 `summary` 自定义消息（LLM 生成，保留决策、失败原因、文件路径）；
4. 工具输出只留"摘要 + `output_ref`"，原文不回灌。

### 4.3 预算计量

- 每次 provider 调用前按 `input_est + max_output_tokens` 预扣 user/session/task 预算，响应后按实际 usage 结算；预扣失败直接终止该 run。
- 发 `budget.consumed` / `budget.overrun`；预扣记录带 TTL，崩溃恢复时按预扣额保守记账。
- `[budget].rate_tokens_per_sec` / `rate_burst_tokens` 控制 provider 速率（令牌桶），与预算硬上限分离。
- 预算按 session 预设（VIP/普通用户的额度差异见 04 文档 §3.2.1，外围能力）。

## 5. 角色差异

| Role | 输入 | 工具 | 终止方式 |
|---|---|---|---|
| specs | 任务目标 + 依赖产物 | 只读 + `submit_spec` | 调用 `submit_spec` 提交合法 Spec 后结束 |
| executor | Spec + workspace | 读写 + shell + web | 无 tool_calls 或显式 `finish` |
| verifier | Spec.checks + runtime 执行结果 | 只读（`fs.read/list/glob/grep`）+ `submit_verdict` | 调用 `submit_verdict` 提交逐条结果 |

- **确定性 checks 由 runtime 在独立 checker 容器中执行**（同镜像、同网络策略，执行后立即销毁）；verifier 只能读取 runtime 结果并追加语义判断，不能把失败的 check 改成通过；verifier 的工具集因此是只读的。
- `submit_spec` / `submit_verdict` 用工具调用强制结构化输出：runtime 校验 schema，失败则把错误作为 tool error 返回，让模型重试。
- `[本项目]` 工具可返回 `terminate: true`，整批 toolResult 都终止时跳过后续 LLM 调用（pi 语义），用于 spec/verdict 一次成功即收尾。

## 6. 工具调用策略

- 默认 `parallel`；写文件、shell 等标 `executionMode: "sequential"`。
- 每回合 tool_calls 数上限（`[本项目]` 默认 10）。
- `beforeToolCall`：权限判定 + 沙箱路由 + 参数校验。
- `afterToolCall`：输出截断、写事件与产物记录。
- 工具抛异常 → runtime 转 tool error 回给模型，不中断循环。

## 7. 与 EventBus 的桥接

- Agent 事件 → 总线事件（加 `agent_id / task_id / role`）：
  `agent_start → agent.started`，`message_update → agent.message_delta`，`turn_end → agent.turn_completed`，`agent_end → agent.completed`。
- 方向相反：
  - `user.steer` → `agent.steer(msg)`，运行中生效；
  - `user.follow_up` → `agent.followUp(msg)`；
  - `message.sent` → 目标 agent 的自定义 `agent_msg` 消息（紧急则进 steering 队列）。
- `agent_end` 作为屏障：等待关键订阅者（持久化、预算）完成后再宣告 run 结束。

## 8. 错误与重试

| 错误 | 处理 |
|---|---|
| provider 429 / 5xx / 网络 | 指数退避重试（默认 3 次），发 `agent.retry` 事件 |
| 上下文超限 | 强制压缩一次后重试；仍失败则终止 |
| 工具执行失败 | 作为 tool error 回给模型 |
| 权限拒绝 / 超时 | 作为 tool error 回给模型 |
| 用户 abort | `agent.aborted`，释放容器 |

### 8.1 Checkpoint / replay

- 每个工具调用写入 `actions` 表（started / succeeded / failed / unknown）；成功动作在 resume 时直接回放结果，不重复执行。
- 每回合结束后把 agent messages 写入 `checkpoints`；runtime checks 还会记录 spec 与 workspace manifest。
- 恢复时保留 task spec，加载对应 role 的最新 checkpoint；未完成的尾部 tool call 会被丢弃，避免 provider 收到悬空 tool call。
- 崩溃时未完成的 action 标记为 `unknown`，作为后续副作用对账入口。

## 9. Supervisor 的形态（已定）

| 组件 | 形态 | 是否用 LLM |
|---|---|---|
| decomposer | LLM agent，产出任务图 | 是 |
| monitor | 事件订阅 + 规则/指标 | **否**（不调用 LLM） |
| orchestrator | 确定性调度器 | **否**（不调用 LLM） |

- specs（spec 制作者）本身也是 **LLM worker**，但只负责把 decomposer 给的目标转成 `Spec`（requirements + checks）。
- 模型按 role 可配，用户可自定义；默认 spec / executor 可用快模型，decomposer 视任务复杂度可配更强模型。

## 10. 已确认默认值

- `max_turns` = 30；每回合 tool_calls 上限 = 10。
- 压缩阈值 = 上下文窗口 70%，保留最近 8 回合。
- spec / verdict 用 `submit_spec` / `submit_verdict` 工具强制结构化。
