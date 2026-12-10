# Agent 项目设计记录

> **我给你的交付**：这份记录是我对你口述设计的整理，以及我落地时的取舍。
> 当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。
> 状态：v0.2 ｜ 更新：2026-12-08

下面是我记录的你口述设计，以及我落地时的取舍。

## 1. 我接手的背景与目标

- 你原来的项目在 Arch Linux 上，系统崩溃且没有备份。我按你的口述重新落地。
- 我给你的目标：把这套设计重新做成一个可运行的 agent 项目。

## 2. 技术选型

| 项 | 结论 | 备注 |
|---|---|---|
| 语言 | Python | 已确认 |
| 框架 | 无（自研 runtime） | 参考 pi agent 的 runtime 设计 |
| 模型接入 | LLM API | 具体供应商 [待确认] |
| 持久化 | SQLite | 本次改动：原设计为本地文件落盘 |

## 3. 运行形态 / 客户端

- **TUI**：终端界面。
- **本地客户端**：第二种前端。
- 两者的接入方式：原作者已忘记，需重新设计 [待确认]。

## 4. 核心架构

- **事件驱动**（event-driven agent）。
- **Event Bus**：进程内对象，采用 **pub/sub** 模型。
  - “双向事件流”指 pub/sub 行为是双向的：任一参与者既可发布也可订阅。
- **Multi-agent 协作**，agent 之间存在层次（hierarchy）。
- Worker 与 Supervisor 均为**同进程内的对象**（非独立进程/服务）。

## 5. Agent 分层

### 5.1 Worker（轻量级 agent）

- Worker 是**独立 agent**，每个任务可由不同的 sub agent 承担。
- 默认设计使用**不同的 agent** 协作（业界研究表明不同 agent 协作效率更高）；用户也可指定使用相同 agent。
- 按 role 区分，三种 role 形成**环形协作流**：

1. **Spec 制作者**：产出规格 / 任务定义。
2. **Executor**：按规格执行。
3. **Verifier（验收者）**：验收执行结果。

环形关系：`spec → executor → verifier →（未通过）→ spec …`

**验收机制（混合 spec + 可校验断言）**

- spec 产出 = `requirements`（文本描述）+ `checks`（结构化检查项）。
- 检查项 `kind` 至少包括：`shell`（命令/退出码/输出）、`file_exists`、`file_contains`、`json_schema`、`regex`、`judge`（LLM 兜底）。
- verifier 先执行 auto 断言，全过后再跑 `judge` 语义检查。
- 失败路由：断言失败 → 回 executor；断言本身不可执行/规格错误 → 回 spec。
- 断言必须在**独立沙箱**中执行（不能直接跑在 runtime 宿主环境）。

- **role label / description 由用户在 TUI 或 client 端指定**。
- 同一任务内三个 role 协作完成时，需要 **agent 间通信**（经 EventBus 传递消息）。

### 5.2 Supervisor（能力更强的 agent）

| 组件 | 职责 |
|---|---|
| Decomposer | 任务解构（唯一负责拆解的组件，可递归拆出子图） |
| Monitor | 任务状态观测者（订阅全量事件） |
| Orchestrator | 任务编排：维护任务表、动态优先级与调度；发布任务事件，由对应 role 的 agent 订阅并消费（如 `role=specs` 订阅 spec 任务） |

### 5.3 任务组织

- 会话持有一张**任务表**，表中每个元素是一张**任务图（DAG）**。
- 图内节点存在依赖；跨图无依赖且资源（agent / token / CPU / 内存）允许时可并发。
- 拆解由 **decomposer** 负责，可递归拆出子图（深度有默认上限）。
- **orchestrator** 维护任务表、动态计算优先级并调整执行顺序。

## 6. 终止约束（环形流）

- **Spec 规则**：spec 自身定义的完成/合格条件。
- **Token 计费预算**：按 **session** 预设（全局额度，非按任务）。
- **预设 max turns**。

（三者关系与优先级 [待确认]）

## 7. 待确认 / 待补充

### 7.1 Event Bus
- 事件类型、topic 命名、订阅过滤方式 [待确认]
- 是否支持 request/response（correlation id）或仅单向事件 + 结果事件 [待确认]
- 同步 / 异步派发，是否需要队列与背压 [待确认]
- 崩溃恢复：事件是否先写 SQLite 再派发（write-ahead）[待确认]

### 7.2 SQLite 持久化
- 表结构：session / task / event / message / token 用量 [待确认]
- 是否需要事件 replay 恢复执行 [待确认]
- 会话与任务的粒度 [待确认]

### 7.3 客户端接入
- TUI 与 runtime 是否同进程（直接拿 EventBus 引用）[待确认]
- 本地客户端通过什么协议接入（WebSocket / stdio JSON-RPC / HTTP+SSE）[待确认]

### 7.4 Agent 生命周期
- Worker 池在会话开始时固定，还是按任务动态创建 [待确认]
- supervisor 之间是否再分层 [待确认]
- 三种 role 是三个独立 agent 实例还是一个 agent 轮流扮演 [待确认]

### 7.5 运行时能力
- 工具（tool）注册与调用协议、权限模型
- 上下文 / 记忆管理
- LLM API 流式输出、重试、错误处理
- 配置与密钥管理

### 7.6 沙箱（已定）

| 项 | 结论 |
|---|---|
| 目标平台 | 跨平台（Windows / Linux / macOS） |
| 实现方式 | **Docker 容器** |
| 执行范围 | executor 的 **function calling / 工具执行** 也在容器内运行 |
| 工作目录 | workspace 以 **volume 挂载**进容器；默认当前 workspace，可指定其他路径 |
| 镜像 | 由 **spec 指定** |
| 依赖 | 允许容器内 `pip install`（不持久，随容器销毁） |
| 网络 | 允许联网，但**需要授权**；授权请求经 EventBus 发到 TUI/client，超时默认拒绝 |
| 资源限制 | 暂不设置（保留扩展点） |
| 容器生命周期 | **每个 task 一个容器** |
| 持久化 | 仅**日志与交付结果**本地持久化（容器内环境不保留） |

- 注意：Windows 上依赖 Docker Desktop（WSL2 后端），启动时需做可用性检测；镜像缺失时需先 pull。
- 待确认：日志与交付物具体存哪（SQLite / workspace 文件）、容器内工具的执行方式（`docker exec` 逐条 vs 常驻 runner）。

### 7.6 客户端界面
- TUI 技术选型（Textual / prompt_toolkit / rich）
- 本地客户端形态（GUI？桌面应用？）
