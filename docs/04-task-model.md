# 任务模型与状态机

> **我给你的交付**：这是我为你实现的任务模型与状态机说明。
> 当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

下面是我实现的任务树、状态流转和调度约束。

## 0. 实现偏差（以代码为准）

- 节点 id 在持久化前加 graph 前缀：`<graph_id>:<node_id>`，避免不同 session 的主键冲突。
- 每个任务有独立 token 预算：`[budget].task_tokens`（默认 90,000）。
- replan 只接受 decomposer 返回的**单叶子**计划；失败原因含 `budget` 时不 replan。
- `Check` 在 spec 阶段校验必填字段与 workspace 相对路径。
- 崩溃恢复把中间态任务标记 `interrupted`；`[recovery].resume_on_start` 可自动重跑。
- 全局调度是槽位限流 + 普通用户保留位，不是抢占式优先级。

> 状态：v0.2（已确认主体，调度细节待确认）｜ 更新：2026-12-08

## 1. 层级结构

```
Session
└── TaskTable                     任务表：会话级调度视图
    ├── TaskGraph #1              一张任务图（DAG）
    │   ├── Node A                叶子 → 进入 spec/exec/verify 环形流
    │   ├── Node B (composite)    复合节点 → decomposer 递归拆出子图
    │   │   └── SubGraph B'
    │   └── Node C                叶子
    └── TaskGraph #2
```

- **TaskTable**：会话内所有任务图的集合，是 orchestrator 的调度视图。
- **TaskGraph**：一张 DAG，节点是任务，边是依赖。
- **TaskNode**：可以是叶子（直接进环形流），也可以是复合节点（由 decomposer 继续拆解，递归深度有默认上限）。
- 拆解**只由 decomposer 负责**；orchestrator 不拆任务，只维护任务表、决定执行顺序。

## 2. 数据结构

```python
@dataclass
class TaskTable:
    session_id: str
    graphs: list[TaskGraph]
    ready_heap: list[tuple[Priority, str]]   # 就绪节点优先队列（派生，可重建）
    limits: ResourceLimits                   # max_concurrent、每 role 可用 agent 数

@dataclass
class TaskGraph:
    id: str
    root: str                 # 根节点 id
    nodes: dict[str, TaskNode]
    edges: dict[str, list[str]]   # node_id -> 依赖的 node_id 列表

@dataclass
class TaskNode:
    id: str
    graph_id: str
    parent_id: str | None
    title: str
    goal: str
    kind: Literal["leaf", "composite"]
    status: TaskStatus
    priority: int                 # 显式优先级（用户 / decomposer 设定）
    image: str | None
    spec: Spec | None
    role_agents: dict[str, str]   # specs / executor / verifier -> agent_id
    container_id: str | None
    attempts: dict[str, int]      # spec / executor / verifier
    budget_used: int
    created_at / updated_at
```

- `ready_heap` 是**派生状态**，重启时可由 `nodes` + `edges` 重建，不必持久化。
- 多用户模式下，**全局调度器**聚合各 session 的就绪节点；`TaskTable` 仍是会话内视图。
- 依赖关系持久化为 `task_edges(graph_id, node_id, dep_id)`。

## 3. 调度（orchestrator）

### 3.1 就绪判定

节点进入就绪队列需同时满足：

1. 状态为 `assigned`；
2. 所有依赖节点 `done`；
3. 有可用资源：对应 role 的 agent 空闲、`max_concurrent` 未满、session 预算未耗尽、monitor 报告的 CPU/内存未超阈值。

### 3.2 优先级

优先级采用元组，数值小者先执行（堆）：

```
priority = (
    0 if pinned else 1,          # 用户 steering 置顶
    -critical_path_len(node),     # 到图终点的最长路径，先做关键路径
    -age_turns,                   # 老化，防饿死
    explicit_priority,            # 用户 / decomposer 设定
)
```

- 依赖完成、steering、预算变化、资源释放时**重算并重排**。
- 动态调整顺序 = orchestrator 维护任务表的核心动作。

### 3.2.1 用户层级与多租户（外围能力，首版可延后）

- 系统定位：**多用户服务**；VIP 按**账号**判定；普通用户有**保底并发配额与额度**。
- 调度器拓扑：**全局就绪堆**（跨 session 聚合），条目带 `user_id / tier / session_id`；agent 池与 `max_concurrent` 全局共享；token 预算按 session / 账号计。
- 优先级顺序：`pinned → user_tier → 显式优先级 → 关键路径 → 老化`。
- 保底：为非 VIP 预留并发位（如 1 个），避免严格 tier 导致饿死。
- 归属：不属于 agent 核心逻辑，单列"平台 / 多租户"文档（10），首版只保留字段与接口。

### 3.3 并发

- 跨任务图无依赖且资源允许 → 可并发。
- 图内节点按 DAG 依赖，只有依赖满足才可运行。
- 并发上限：`max_concurrent` + 每 role 的 agent 数量。

### 3.4 任务表维护

| 触发 | orchestrator 动作 |
|---|---|
| 节点完成 / 失败 | 更新状态，解锁下游节点，重算优先级 |
| 用户 steering | 插入 / 取消 / 提升优先级，重排 |
| 预算或资源变化 | 暂停低优先级节点，重排 |
| 新任务图（decomposer 产出） | 加入任务表，注册节点与边 |
| 重启恢复 | 从 SQLite 重建图和状态，重新生成就绪队列 |

## 4. 状态机

```
created
  → decomposed          复合节点已拆出子图，等待子图完成
  → assigned            orchestrator 已绑定 role agents
  → spec_writing        spec agent 工作中
  → spec_ready          requirements + checks 就绪
  → executing           executor 工作中
  → verifying           verifier 执行 checks
  → passed → done       交付物登记，任务结束
```

异常与回退：

```
blocked                  依赖失败 / 被取消，下游无法执行
verifying --断言失败--> executing         attempts.executor += 1
verifying --规格问题--> spec_writing       attempts.spec += 1
executing --规格不可行--> spec_writing
任一阶段 --超限/异常--> failed             升级 supervisor
任一阶段 --用户取消--> cancelled
依赖恢复 --> blocked 节点回到 assigned     （上游重试成功后解锁）
```

终止约束（每次 LLM 调用 / 每次 checks 后检查）：

- spec 规则：checks 全过或 judge 通过；
- session 级 token 预算：超限发 `budget.exceeded`，相关任务 `failed`；
- max turns：单 agent 循环上限。

## 5. 环形流映射

| 阶段 | 执行者 | 状态 | 产出 |
|---|---|---|---|
| 规格 | specs agent | `spec_writing → spec_ready` | `Spec`（requirements + checks + image） |
| 执行 | executor agent | `executing` | workspace 变更 |
| 验收 | verifier agent | `verifying` | 每条 check 结果 + 总结 |
| 收口 | orchestrator | `passed → done` | 登记产物、发 `task.completed` |
| 失败 | orchestrator | 回退 / `failed` | 失败原因、`task.retried` / `task.failed` |

- 叶子任务在 `assigned` 时为三个 role 各绑定一个独立 agent 实例。
- 同一 agent 可服务多个任务，但同一时刻只处理一个。

## 6. 重试与升级

- 上限：executor 3 次、spec 2 次（默认值，可配）。
- 回退必须携带原因（哪条 check、报错摘要），避免空转。
- 超限后：任务 `failed`，上报 supervisor。
  - **重新拆解由 decomposer 决定**（不是 orchestrator）；
  - orchestrator 只负责把新拆出的图/节点并入任务表并重排。
- 升级路径：worker → monitor 观测 → orchestrator 决策（重排/终止）→ decomposer 重新拆解（如需）。

## 7. Steering 与任务表

- `user.steer` 可：插入新任务、取消任务、调整优先级、替换目标。
- 每次 steering 都写 `task.table_updated`，并触发重排。
- steering 的指令也进入目标 agent 的 steering 队列，用于运行中纠偏。

## 8. 交付物

- 采用**简单规则**：workspace 的变更即产物。
- 记录方式：汇总 executor 的 `fs.write` / `fs.edit` 事件中涉及的路径 + `sha256`，登记为 `Artifact`。
- 后续可扩展 spec 显式声明产物路径，但首版不做。

## 9. 事件

| 时机 | 事件 |
|---|---|
| 节点创建 | `task.created` |
| 拆解完成 | `task.decomposed` |
| 绑定 agent | `task.assigned` |
| 规格就绪 | `task.spec_ready` |
| 执行完成 | `task.executed` |
| 验收完成 | `task.verified` |
| 回退 | `task.retried` |
| 依赖失败 | `task.blocked` |
| 依赖恢复 | `task.unblocked` |
| 重排 | `task.table_updated` |
| 失败 / 完成 / 取消 | `task.failed` / `task.completed` / `task.cancelled` |

## 10. 实现结论

1. 优先级：`pinned → tier → 显式 priority → 关键路径 → 老化`，实现见 `runtime/scheduler.py`。
2. 默认 `max_concurrent = 4`，`reserved_normal = 1`（`[scheduler]`）。
3. 递归拆解深度默认 3；当前 decomposer prompt 要求只返回 leaf。
4. 资源阈值仅保留为调度参考，尚未强制 CPU/内存限制。
5. 任务级预算默认 90k；session 预算默认 500k。
