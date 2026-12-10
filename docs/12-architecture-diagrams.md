# Nox 架构图

> **我给你的交付**：这是我为你画的 Nox 架构图。
> 更新：2026-12-09 ｜ 图形使用 Mermaid，GitHub 会直接渲染。
> 本地图形预览：[architecture.html](architecture.html)（SVG 在 `docs/diagrams/`）。
> 本地查看：VS Code 安装 Mermaid 预览插件，或把代码块粘贴到 <https://mermaid.live>。
> 文字版实现说明见 [09-工程实现](09-engineering.md) 和 [11-实现状态映射](11-implementation-status.md)。

下面是 9 张图和它们对应的实现位置。

## 1. 系统上下文

```mermaid
flowchart LR
    User["用户"] --> TUI["Textual TUI"]
    User --> Web["Web 客户端<br/>（未实现，协议已就绪）"]
    TUI <-->|"WebSocket JSON"| Server["Nox Server<br/>aiohttp :8787"]
    Web -.->|"WebSocket JSON"| Server
    Server --> Runtime["Runtime<br/>SessionRunner / Scheduler / Ring"]
    Runtime --> LLM["DeepSeek API<br/>OpenAI 兼容"]
    Runtime --> Docker["Docker Engine"]
    Docker --> C1["Task Container 1<br/>python:3.12-slim"]
    Docker --> C2["Task Container N"]
    Runtime <-->|"fs tools"| Workspace[("Workspace")]
    C1 <-->|"volume mount"| Workspace
    C2 <-->|"volume mount"| Workspace
    Runtime <--> DB[("SQLite<br/>data/nox.sqlite3")]
```

关键点：

- 所有客户端走同一个 WebSocket 协议。
- agent 的 LLM 调用在宿主进程；工具/命令在容器内执行。
- workspace 以 volume 挂载给容器，宿主侧 fs 工具也操作同一目录。

## 2. 运行时组件

```mermaid
flowchart TB
    subgraph Entry["入口层"]
        CLI["CLI<br/>__main__.py"]
        SRV["AgentServer<br/>server/app.py"]
        TUI["TUI<br/>tui/app.py"]
    end

    subgraph Orchestration["编排层"]
        SESS["SessionRunner<br/>runtime/session.py"]
        DEC["Decomposer<br/>runtime/decomposer.py"]
        GS["GlobalScheduler<br/>runtime/global_scheduler.py"]
        RING["RingRunner<br/>runtime/ring.py"]
        MON["Monitor<br/>runtime/monitor.py"]
        ORCH["Orchestrator<br/>runtime/orchestrator.py"]
        SCHED["Scheduler<br/>runtime/scheduler.py"]
    end

    subgraph AgentLayer["Agent 层"]
        AG["Agent loop<br/>agent/loop.py"]
        CTX["Context<br/>agent/context.py"]
        ROLES["Role prompts<br/>agent/roles.py"]
    end

    subgraph Support["支撑层"]
        BUS["EventBus<br/>events.py"]
        REPO["Repo<br/>storage/repo.py"]
        DB[("SQLite")]
        TOOLS["ToolRegistry<br/>tools/"]
        SB["Sandbox<br/>sandbox/"]
        LLM["LLM Client<br/>llm/openai.py"]
    end

    CLI --> SESS
    SRV --> SESS
    TUI <-->|"WS"| SRV
    SESS --> DEC
    SESS --> GS
    SESS --> SCHED
    SESS --> RING
    RING --> AG
    AG --> CTX
    AG --> ROLES
    AG --> TOOLS
    AG --> LLM
    RING --> SB
    SESS --> MON
    MON -->|"alerts"| ORCH
    ORCH -->|"steer / abort"| AG
    AG --> BUS
    RING --> BUS
    SESS --> BUS
    BUS --> REPO
    REPO --> DB
```

关键点：

- `SessionRunner` 只做会话级编排；单个任务的 spec/executor/verifier 在 `RingRunner`。
- `GlobalScheduler` 负责跨会话槽位与普通用户保留位；`Scheduler` 是就绪堆。
- Monitor / Orchestrator 通过事件总线联动，不直接持有任务状态。

## 3. 一次多任务执行的时序

```mermaid
sequenceDiagram
    autonumber
    participant C as Client / TUI
    participant S as AgentServer
    participant SR as SessionRunner
    participant D as Decomposer
    participant G as GlobalScheduler
    participant R as RingRunner
    participant SP as Specs Agent
    participant EX as Executor Agent
    participant DK as Docker Sandbox
    participant V as Verifier Agent
    participant B as EventBus
    participant DB as SQLite

    C->>S: task.submit(goal, budget)
    S->>SR: start(goal)
    SR->>B: session.created
    SR->>D: decompose(goal)
    D-->>SR: TaskGraph（节点 id 加 graph 前缀）
    SR->>B: task.decomposed

    loop wave：每个就绪叶子任务
        SR->>G: acquire slot(tier)
        SR->>R: run(task)
        R->>B: task.started
        R->>B: publish(...) -> DB write -> fan-out

        R->>SP: spec prompt
        SP-->>R: submit_spec(requirements, checks)
        R->>R: 校验 checks / 相对路径

        R->>DK: start(image, workspace, network=false)
        R->>EX: execute(spec)
        EX->>DK: shell / python / fs tools
        EX-->>R: summary

        R->>V: verify(checks)
        V->>DK: assert.run
        V-->>R: submit_verdict

        alt 通过
            R->>B: task.completed
        else 失败
            R->>B: task.retried
            R->>R: executor 重试 / spec 重写 / 单叶子 replan
        end

        R->>DK: stop()
        SR->>G: release slot
    end

    SR->>B: session.closed
```

关键点：

- 每个任务独立一个容器；容器在 verifier 结束后销毁。
- 事件先写 SQLite，再 fan-out（图中简化为 `publish -> DB -> fan-out`）。
- 失败路由：断言失败回 executor；spec 缺陷回 spec；单任务预算耗尽直接失败。

## 4. Supervisor 与 Worker 角色

```mermaid
flowchart TB
    subgraph Supervisor["Supervisor"]
        DEC["Decomposer<br/>LLM"]
        MON["Monitor<br/>rules + hooks"]
        ORCH["Orchestrator<br/>deterministic"]
    end

    DEC -->|"submit_plan"| TABLE["TaskTable<br/>DAG + 优先级"]
    MON -->|"monitor.alert"| ORCH
    ORCH -->|"dispatch / steer / abort"| RING

    subgraph Worker["Worker Ring（每个叶子任务）"]
        SPEC["Specs<br/>LLM"]
        EXEC["Executor<br/>LLM + tools"]
        VER["Verifier<br/>LLM + assert.run"]
        SPEC --> EXEC
        EXEC --> VER
        VER -->|"checks 失败"| EXEC
        VER -->|"spec 缺陷"| SPEC
    end

    TABLE --> RING
    RING --> SPEC
```

关键点：

- Decomposer 是唯一能改变任务结构的 LLM；当前只接受 leaf 节点。
- Monitor 不调用 LLM；它把事件流状态转成 alert。
- Orchestrator 是确定性动作层；同一 agent steering 超过 2 次会直接 abort。

## 5. 任务状态机

```mermaid
stateDiagram-v2
    [*] --> created
    created --> assigned: 调度器选中
    assigned --> spec_writing
    spec_writing --> spec_ready: submit_spec 合法
    spec_ready --> executing: 容器就绪
    executing --> verifying: executor 完成
    verifying --> passed: checks 全部通过
    passed --> done: 登记产物

    verifying --> executing: 断言失败
    verifying --> spec_writing: spec 缺陷
    executing --> spec_writing: 规格不可行

    verifying --> failed: 重试耗尽
    executing --> failed: 预算 / abort
    assigned --> failed: 预算 / abort
    assigned --> blocked: 依赖失败
    blocked --> assigned: 依赖恢复

    spec_writing --> interrupted: 崩溃
    executing --> interrupted: 崩溃
    verifying --> interrupted: 崩溃
    interrupted --> created: resume

    done --> [*]
    failed --> [*]
    cancelled --> [*]
```

说明：

- `decomposed` 状态仍保留在模型中，当前 decomposer prompt 只产生 leaf，因此实际很少出现。
- 每个任务有独立 token 预算（默认 90k）；预算耗尽不会 replan。

## 6. 事件总线与持久化

```mermaid
flowchart LR
    P["Publisher<br/>agent / server / tool"] -->|"Event"| BUS["EventBus.publish"]
    BUS --> SINK["Repo.append_event"]
    SINK --> DB[("SQLite events")]
    SINK -->|"seq"| FAN["Fan-out"]
    FAN --> Q1["Subscription queue<br/>monitor / orchestrator"]
    FAN --> Q2["Subscription queue<br/>TUI / WebSocket"]
    DB -->|"replay from_seq"| REPLAY["subscribe replay"]
    REPLAY --> Q2
```

关键点：

- 写库失败则事件不派发；保证"动作未记录不会发生"。
- 每个订阅者独立队列；满队列优先丢 `*.delta`。
- WebSocket `subscribe` 先回放 `from_seq`，再实时推送，按 seq 去重。

## 7. 部署与沙箱

```mermaid
flowchart TB
    DS["DeepSeek API"]

    subgraph Host["Host（Windows / Linux）"]
        subgraph Proc["Nox process（单 asyncio 循环）"]
            WSS["aiohttp WebSocket :8787"]
            RUN["SessionRunner + Agents"]
            MON["Monitor tick 5s"]
        end

        DB[("data/nox.sqlite3")]
        WS[("workspace")]
        DE["Docker Engine / WSL2"]

        subgraph Container["Task Container（每 task 一个）"]
            PY["python:3.12-slim<br/>shell / python / tests"]
        end
    end

    TUI["Textual TUI"] <-->|"WebSocket JSON"| WSS
    RUN --> DB
    RUN --> DE
    DE --> Container
    WS <-->|"bind mount /workspace"| PY
    RUN <-->|"fs tools"| WS
    RUN -->|"HTTPS"| DS
    MON --> RUN
```

限制：

- 容器默认 `--network none`；`web.fetch` 走宿主网络并经过权限 broker。
- 容器内 `pip install` 需要后续接入细粒度网络授权。

## 8. 数据模型（核心表）

```mermaid
erDiagram
    users ||--o{ sessions : owns
    sessions ||--o{ task_graphs : has
    task_graphs ||--o{ tasks : contains
    task_graphs ||--o{ task_edges : defines
    sessions ||--o{ agents : runs
    sessions ||--o{ events : emits
    sessions ||--o{ messages : stores
    tasks ||--o{ artifacts : produces
    sessions ||--o{ permissions : asks
    sessions ||--o{ alerts : raises

    users {
        text id PK
        text tier
        int quota_tokens
    }
    sessions {
        text id PK
        text user_id
        text status
        text tier
        int budget_total
        int budget_used
        int archived
    }
    tasks {
        text id PK
        text session_id
        text graph_id
        text status
        text kind
    }
    events {
        int seq PK
        text event_id
        text session_id
        text type
        text payload_json
    }
    agents {
        text id **PK**
        text session_id
        text role
        text status
    }**
```

- `tasks.id` 是全局主键，所以实际持久化时带 graph 前缀：`<graph_id>:<node_id>`。
- `events` 是事实来源；`messages` 用于上下文恢复。
- `archived/archive_path` 支持 session 归档。**

## 9. Guardrails 执行点

```mermaid
flowchart LR
    C["Client / TUI"] --> RPC["Server RPC"]
    RPC --> P1["PolicyEngine<br/>session owner / workspace root"]
    P1 --> S["SessionRunner"]
    S --> P2["PolicyEngine<br/>image allowlist / network"]
    S --> R["RingRunner"]
    R --> T["Tools"]
    T --> P3["PolicyEngine<br/>protected paths / shell / URL"]
    T --> D["DockerSandbox<br/>cap-drop / no-new-privileges / pids / network"]
    R --> B["EventBus"]
    B --> DB[("SQLite")]
    B --> M["Monitor / Orchestrator"]
    M -->|"steer / abort"| R
```

关键点：

- 入口先校验 session 归属与 workspace 根目录。
- spec 阶段校验镜像白名单；`network=true` 时请求用户批准。
- 工具层再做受保护路径、shell 命令、URL 检查；容器层做 capability / pids / 网络隔离。

## 10. 关键路径速查

| 想看什么 | 文件 |
|---|---|
| 会话编排 / 并发 / replan | `src/nox/runtime/session.py` |
| spec → executor → verifier | `src/nox/runtime/ring.py` |
| Agent 循环 / steering / 预算 | `src/nox/agent/loop.py` |
| 事件总线 | `src/nox/events.py` |
| 任务 / 图 / check 校验 | `src/nox/models.py` |
| SQLite / 归档 | `src/nox/storage/` |
| WebSocket 协议 | `src/nox/server/` |
| TUI | `src/nox/tui/app.py` |
| 沙箱 | `src/nox/sandbox/docker.py` |
