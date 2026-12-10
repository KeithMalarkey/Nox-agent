# Supervisor 逻辑

> 设计记录：当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

## 0. 实现偏差（以代码为准）

- decomposer prompt 要求只返回 leaf（当前不递归展开 composite）。
- monitor 阈值与 hook 已实现；orchestrator 对同一 agent steering 超过 2 次后直接 `abort()`。
- replan 只接受单叶子计划；失败原因含 `budget` 时不 replan。
- 全局并发由 `GlobalScheduler` 控制（`max_concurrent` + `reserved_normal`），不是严格的抢占式优先级。
- 会话内就绪任务由 `FairScheduler` 加权公平队列调度：tier、显式 priority、critical path 共同决定权重，waiting task 通过 virtual time 老化；暂不做运行中抢占。

> 状态：v0.1（提案）
> 前提：decomposer 是 LLM agent；monitor 与 orchestrator 不调用 LLM（见 05 §9）。

## 1. 职责边界

| 组件 | 输入 | 输出 | 不做什么 |
|---|---|---|---|
| decomposer | 用户目标、约束、已有产物、深度限制 | 任务图（DAG） | 不调度、不执行、不验收 |
| monitor | 全量事件 | 指标快照 + 告警 | 不改状态、不调度 |
| orchestrator | task / budget / monitor / user 事件 | 调度动作 | 不拆任务、不写代码 |

原则：**只有 decomposer 能改变"任务结构"，只有 orchestrator 能改变"执行顺序"，monitor 只观测。**

## 2. Decomposer

### 2.1 输入

- 用户目标与约束（预算、workspace 路径、镜像限制、深度上限）。
- 已有任务图（重新拆解时）与已完成产物摘要。
- 只读工具：`fs.read` / `fs.glob` / `fs.grep` / `ask_user`，用于了解现有代码。

### 2.2 输出

通过 `submit_plan` 工具提交结构化任务图：

```json
{
  "nodes": [
    {
      "id": "n1",
      "title": "实现 CLI 入口",
      "goal": "支持 --help 与参数校验",
      "kind": "leaf",
      "deps": [],
      "priority": 0,
      "image": "python:3.12-slim"
    },
    {
      "id": "n2",
      "title": "实现配置加载",
      "goal": "...",
      "kind": "leaf",
      "deps": ["n1"],
      "priority": 0,
      "image": "python:3.12-slim"
    }
  ]
}
```

- runtime 校验：DAG 无环、id 唯一、依赖存在、深度未超限、每个叶子有可验收目标。
- 校验失败 → 作为 tool error 返回，decomposer 重试（计入 max_turns）。

### 2.3 原子性判定

一个节点可标为 `leaf` 需同时满足：

1. 单一可交付物（一个文件/一个接口/一个修复）；
2. 预计可在 `max_turns` 内完成；
3. 验收条件能用 checks 表达；
4. 不需要跨越多个独立子系统。

不满足 → `kind: "composite"`，等待进一步拆解。

### 2.4 拆解时机（混合模式，已定）

- **第 0–1 层前置拆解**：根任务和第一层子任务入场即拆，给出整体骨架（如 后端 / 前端 / 测试）。
- **第 2 层起惰性拆解**：复合节点轮到执行时再拆，利用已完成的真实产物，减少无效规划。
- 拆解深度默认 3；超限的复合节点强制当叶子处理，并发出提示。
- 惰性拆解产生的子图替换原节点子树，orchestrator 负责并入任务表并重排。

### 2.5 重新拆解（已定）

触发：任务失败且重试超限、用户 steering 改变目标、monitor 报 critical。

- 只能由 orchestrator 发 `replan.requested` 请求；
- decomposer 产出新的子图，替换原节点的子树；
- **每个节点最多重新拆解 1 次**，超限 `escalate`；
- 若失败原因与上次完全相同，直接 `escalate`，不消耗 replan 次数。

## 3. Monitor（事件流 hook，已定）

定位：**不调用 LLM**。订阅全量事件，为每个 task / agent 维护一个事件流状态机；当状态出现异常或事件停滞时触发 **hook**，向 orchestrator 发 `monitor.alert`。

### 3.1 事件流状态机

每个 agent 维护：

```
idle → running → waiting_tool → running
                 waiting_permission → running
                 waiting_message   → running
                 aborted | stalled | completed | failed
```

状态迁移只由事件驱动（`agent.started`、`tool.requested`、`permission.requested`、`message.sent/delivered`、`agent.completed/aborted` 等）。

### 3.2 Hook 定义

Hook = 事件模式 + 状态条件 + 冷却时间 + 级别 + 建议动作：

```yaml
- name: agent_aborted
  when: "agent.aborted or session.aborted"
  level: critical
  suggest: reassign
  cooldown: 0

- name: message_blocked
  when: "message.sent and not message.delivered for 30s"
  level: warn
  suggest: inspect_target_agent
  cooldown: 60s

- name: permission_pending
  when: "permission.requested and no response for 60s"
  level: warn
  suggest: remind_client
  cooldown: 30s
```

- hook 由配置声明，内置一批默认 hook（下表），可增删。
- 触发时发 `monitor.alert`，payload 带**证据链**（相关 event_id 列表），orchestrator 可据此判断。

### 3.3 内置 hook

| hook | 触发条件 | 级别 | 建议动作 |
|---|---|---|---|
| `agent_aborted` | `agent.aborted` / run 中止 | critical | cancel + reassign |
| `message_blocked` | `message.sent` 后 30s 未 `delivered` | warn/critical | 检查目标 agent，必要时重启投递 |
| `permission_pending` | 授权请求 60s 未响应 | warn | 提醒客户端，超时拒绝 |
| `no_progress` | 连续 6 回合无新信息 | warn | steer 提示 |
| `repeated_call` | 相同工具+参数成功调用 3 次 | critical | steer 换方案 |
| `error_streak` | 连续 3 次真实工具错误（不含权限拒绝） | warn | steer / 回 spec |
| `stall` | running 状态 300s 无事件且无工具心跳 | warn | 检查容器，必要时 kill |
| `budget_burn` | 消耗满 10% 后推算成本 > 剩余 1.2 倍 | warn | 降优先级 / 暂停低优任务 |
| `retry_exhausted` | `attempts.executor > 3` / `spec > 2` | critical | request_replan / escalate |

### 3.4 输出与去重

- `monitor.alert`：`{hook, level, task_id, agent_id, evidence, suggest}`。
- 同一 `hook + task + agent` 在 cooldown 内只发一次，避免告警风暴。
- `monitor.snapshot`：每 5s 或每 N 条事件输出一次指标快照，供 UI 与 orchestrator 参考。
- **monitor 不直接改状态**，只发事件。

## 4. Orchestrator（确定性调度）

### 4.1 消费

`task.*`、`budget.*`、`monitor.alert`、`monitor.snapshot`、`user.steer`、`permission.*`、`replan.*`。

### 4.2 动作

| 动作 | 说明 |
|---|---|
| dispatch | 从就绪堆取节点，绑定 agents，创建容器，发 `task.assigned` |
| hold | 资源不足或依赖未满足，暂不派发 |
| reprioritize | 按优先级公式重排 |
| steer | 向运行中的 agent 注入纠偏指令 |
| pause / resume | 暂停低优先级任务，释放资源 |
| cancel | 取消任务，释放容器与 agent |
| reassign | 换 agent 重跑当前阶段 |
| request_replan | 请求 decomposer 重新拆解 |
| escalate | 升级给用户（预算、权限、无法自动决策） |

### 4.3 决策矩阵

| 条件 | 动作 |
|---|---|
| `agent_aborted` | `cancel` 当前任务 → `reassign`（换 agent） |
| `message_blocked` | 检查目标 agent 状态；必要时重置消息投递或重启目标 agent |
| `permission_pending` | 提醒客户端；超时按拒绝处理，回 tool error |
| monitor: 无进展 / 重复调用 | 先 `steer` 提示；无改善则 `cancel` + `reassign` |
| monitor: 连续工具错误 | `steer` 换方案；仍失败则回 spec 或 `request_replan` |
| monitor: 预算 warn | 降优先级、暂停低优任务；critical 则 `escalate` |
| 任务失败且重试超限 | `request_replan`（每节点 1 次）→ 仍失败 `escalate` |
| 失败原因与上次相同 | 直接 `escalate`，不 replan |
| 依赖失败 | 下游 `blocked` |
| 用户 steering | 重排 / 插入 / 取消，发 `task.table_updated` |
| 新镜像 / 联网 / 提高预算 | 走用户授权，未批准则拒绝 |

### 4.4 调度循环

```
事件到达 → 更新任务表 → 重算优先级 → 取就绪节点
  → 资源检查 → dispatch / hold
  → 等待下一事件（事件驱动，不轮询）
```

- 周期性 tick（如 5s）仅用于超时检测与快照，不用于轮询调度。

## 5. 端到端时序

```
user goal
 → decomposer.submit_plan
 → orchestrator 校验并入库（task.created / task.decomposed）
 → dispatch spec（task.assigned → task.spec_ready）
 → dispatch executor（task.executed）
 → dispatch verifier（task.verified）
 → pass: task.completed；fail: task.retried → 回 executor / spec
 → monitor 全程观测，异常时告警
 → orchestrator 据告警重排 / 重拆 / 升级
```

## 6. 人工介入

| 场景 | 方式 |
|---|---|
| 高风险操作（新镜像、联网、扩预算） | `permission.requested` → 用户批准 |
| decomposer 目标不清 | `ask_user` |
| 多次重规划仍失败 | `escalate`，任务挂起等用户决定 |
| 用户主动 steering | `user.steer`，立即重排 |

## 7. 事件

`supervisor.plan_proposed` `supervisor.plan_rejected`
`monitor.snapshot` `monitor.alert`
`orchestrator.dispatched` `orchestrator.held` `orchestrator.reprioritized`
`orchestrator.escalated` `replan.requested` `replan.completed`

## 8. 已定结论

1. 拆解模式：**混合**——根 + 第 1 层前置，第 2 层起惰性。
2. 重新拆解：**每节点 1 次**；失败原因相同则直接升级。
3. monitor：**事件流 hook 化**；`agent_aborted`、`message_blocked` 等异常必须通知 orchestrator；阈值按 §3.3 默认值，可配。
4. decomposer：**允许只读浏览 workspace**，加黑名单（`.env`、密钥、`.ssh`）+ 配额（20 文件 / 50KB）。
5. 失败路由：按类型分类，默认链路 `retry → reassign → replan(1) → escalate`。
