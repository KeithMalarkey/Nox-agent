# 工程实现（当前代码快照）

> **我给你的交付**：这是我为你落地的工程实现说明，按当前 `src/nox` 快照。
> 状态：v2.0（与 `src/nox` 同步）｜ 更新：2026-12-09
> 01–08 是我保留的设计记录，差异见 [实现状态映射](11-implementation-status.md)。

下面是我交给你的目录、模块、配置和测试说明。

## 1. 我选用的技术栈

| 层 | 实际选型 | 说明 |
|---|---|---|
| 语言 | Python 3.12（`requires-python >=3.11`） | `.python-version` 固定 3.12 |
| 构建 / 虚拟环境 | **uv** | `uv sync`、`uv run`、`uv.lock` 已提交 |
| 异步 | asyncio | 单进程事件循环 |
| HTTP / WebSocket | aiohttp | 服务端 + TUI 客户端 |
| 存储 | aiosqlite + raw SQL | 无 ORM；WAL + `synchronous=FULL` |
| 模型调用 | httpx（SSE） | OpenAI 兼容；当前使用 DeepSeek |
| 数据模型 | dataclass | 工具参数用 JSON Schema 子集手写校验；**不再使用 pydantic** |
| TUI | Textual | 单文件实现 |
| 沙箱 | Docker CLI（subprocess） | 每 task 一个容器；`local` 仅开发 |
| 测试 / 质量 | pytest + pytest-asyncio + ruff | 78 passed（Docker 引擎不可用时 1 个 Docker 测试 skip） |

## 2. 实际目录结构

```
agent/
├── pyproject.toml / uv.lock / .python-version
├── config.example.toml
├── config.deepseek.example.toml
├── README.md
├── docs/
├── src/nox/
│   ├── __main__.py            # demo / demo-ring / demo-e2e / run / initdb / archive / compact / serve / tui
│   ├── config.py              # TOML + env + api_key_file
│   ├── models.py              # Session / TaskNode / TaskGraph / Spec / Check / Artifact
│   ├── events.py              # Event 信封 + 进程内 EventBus
│   ├── guardrails/
│   │   └── policy.py          # workspace / image / protected path / shell / URL 策略
│   ├── storage/
│   │   ├── schema.sql         # 表结构
│   │   ├── db.py              # 连接、WAL、迁移
│   │   ├── repo.py            # 所有 SQL + asyncio.Lock 单写者
│   │   └── archive.py         # 归档 / 压缩
│   ├── llm/
│   │   ├── base.py            # LLMClient / StreamEvent / ToolCall / Usage
│   │   ├── openai.py          # OpenAI 兼容 SSE + tool calling + extra_body
│   │   └── fake.py            # 脚本化 LLM，测试/离线 demo
│   ├── agent/
│   │   ├── loop.py            # pi 式 Agent：turn、tool、steering、budget
│   │   ├── messages.py        # AgentMessage → LLM 消息（工具名规范化）
│   │   ├── context.py         # brief 注入、裁剪、工具输出截断
│   │   └── roles.py           # decomposer / specs / executor / verifier prompt
│   ├── tools/
│   │   ├── base.py            # ToolContext / ToolResult / PermissionBroker
│   │   ├── registry.py        # 注册、参数校验、provider 安全工具名
│   │   └── builtin/
│   │       ├── fs.py          # read/write/edit/list/glob/grep
│   │       ├── shell.py       # 沙箱内命令
│   │       ├── web.py         # 联网抓取（需授权）
│   │       ├── asserts.py     # assert.run
│   │       ├── submit.py      # submit_spec / submit_verdict / submit_plan
│   │       ├── interact.py    # ask_user / agent.message / task.update
│   │       └── _exec.py       # 命令执行与输出截断
│   ├── sandbox/
│   │   ├── base.py            # Sandbox 协议 + ExecResult
│   │   ├── docker.py          # 容器生命周期、exec、清理
│   │   ├── local.py           # 宿主开发降级
│   │   └── factory.py         # 按配置创建，容器名含 session/task
│   ├── runtime/
│   │   ├── deps.py            # RuntimeDeps（bus/repo/llm/sandbox/预算/active_agents）
│   │   ├── agent_runner.py    # 运行单个 role + 事件 + 预算 + 注册
│   │   ├── ring.py            # spec → executor → verifier 与重试路由
│   │   ├── session.py         # 会话：建图、并发 wave、replan、monitor 生命周期
│   │   ├── decomposer.py      # goal → TaskGraph
│   │   ├── scheduler.py       # 优先级元组 / 就绪堆
│   │   ├── global_scheduler.py# 跨会话槽位 + 普通用户保底
│   │   ├── monitor.py         # 事件状态机 + hooks
│   │   ├── orchestrator.py    # alert → steer / abort / escalate
│   │   └── recovery.py        # 启动恢复 / interrupted 标记
│   ├── server/
│   │   ├── app.py             # AgentServer + aiohttp 路由 + RPC 分发
│   │   ├── connection.py      # 单 WS 连接、订阅回放
│   │   ├── protocol.py        # JSON 帧
│   │   └── permissions.py     # BusPermissionBroker
│   └── tui/
│       └── app.py             # Textual 客户端
└── tests/                     # 扁平测试文件（67 个）
```

## 3. 运行时生命周期

```
nox run <goal>
  → SessionRunner.start
      → Decomposer (LLM) → submit_plan → TaskGraph（节点 id 加 graph 前缀）
      → TaskTable + wave 调度（SessionRunner.max_concurrent）
          → GlobalScheduler.slot(tier)（全局并发 / 保留槽位）
          → RingRunner
              → specs agent → submit_spec（Check 校验）
              → DockerSandbox.start(image)
              → executor agent → 工具执行
              → verifier agent → assert.run → submit_verdict
              → 失败：executor 重试 / spec 重写 / 单叶子 replan
          → 任务 DONE / FAILED / BLOCKED
      → session.close / archive（可选）
```

关键实现点：

- **事件先落库**：`EventBus` 的 sink 是 `Repo.append_event`，成功后才投递订阅者。
- **单写者**：`Repo` 内部 `asyncio.Lock` 串行化写事务；没有独立 writer 进程/队列。
- **任务 id**：`TaskGraph.prefix_node_ids()` 把节点 id 改为 `<graph_id>:<old>`，避免不同 session 的主键冲突。
- **任务预算**：`RuntimeDeps.task_token_budget`（默认 90k）在 spec/executor/verifier 每次调用前检查，超限直接失败。
- **spec 缺陷回退**：verifier 的失败详情含 `Malformed check` / `missing cmd` 等标记时，跳过 executor 重试，直接重写 spec。
- **steering 上限**：orchestrator 对同一 agent steering 超过 2 次后 `abort()`，防止死循环。
- **工具名**：发送给 DeepSeek/OpenAI 前把 `fs.read` 规范化为 `fs_read`，响应再映射回内部名。

## 4. 并发模型

```
单 asyncio 事件循环
├── EventBus：publish → SQLite → 每个 Subscription 的 Queue
├── SessionRunner：wave + Semaphore(max_concurrent)
├── GlobalScheduler：跨 session 的 slot / 普通用户保留位
├── Agent：每个 role 运行一个 asyncio.Task
├── Monitor：订阅全部事件 + 5s tick
├── Server：每连接一个协程
└── Docker：create_subprocess_exec + 超时
```

- 订阅队列满时优先丢 `*.delta`，关键事件保留。
- agent 可被 `steer()` 注入指令、`abort()` 中止。
- 容器命令默认 120s 超时（工具参数可调，最大 600s）。

## 5. 配置（实际字段）

```toml
data_dir = "data"

[llm]
base_url = "https://api.deepseek.com"
api_key_env = "DEEPSEEK_API_KEY"
api_key_file = "~/.nox/deepseek.key"
timeout_seconds = 180
extra_body = { thinking = { type = "disabled" } }

[models]
default = "deepseek-flash"
decomposer = "deepseek-flash"
specs = "deepseek-flash"
executor = "deepseek-flash"
verifier = "deepseek-flash"

[agent]
max_turns = 30
max_tool_calls_per_turn = 10
compact_threshold = 0.7
keep_turns = 8
max_tool_output_chars = 4000

[budget]
default_session_tokens = 500000
task_tokens = 90000

[sandbox]
backend = "docker"
default_image = "python:3.12-slim"
network_default = false
pids_limit = 512
cap_drop = true
no_new_privileges = true

[guardrails]
workspace_root = ""
allowed_images = ["python:3.12-slim"]
max_ws_messages_per_sec = 20
allow_private_urls = false

[auth]
required = false
tokens = { "dev-token" = "local" }
tiers = { "alice" = "vip" }
quota_tokens = 500000
vip_quota_tokens = 2000000

[scheduler]
max_concurrent = 4
reserved_normal = 1

[recovery]
resume_on_start = false
archive_on_close = false

[hooks]
stall_seconds = 300
message_blocked_seconds = 30
permission_timeout_seconds = 60
no_progress_turns = 6
repeated_call_count = 3
error_streak_count = 3
```

- 密钥优先环境变量，其次 `api_key_file`（仓库外）。
- `[sandbox].network_default` 当前只作为配置保留；RingRunner 启动容器时固定断网，尚未接入按请求授权。

## 6. 测试

| 层 | 内容 |
|---|---|
| 单元 | 事件总线、模型/DAG 校验、优先级、上下文裁剪、工具校验、check 校验 |
| 集成（FakeLLM） | 环形流、重试、replan、并发、server RPC、多租户额度 |
| 集成（Docker） | 容器启停、exec、volume、断网、清理；无 Docker 时 skip |
| 崩溃恢复 | 子进程提交事件后 kill，再打开 DB 校验事件与 `interrupted` 状态 |
| 真实 LLM | DeepSeek `deepseek-flash` + Docker 实测（单任务 / 3 任务 todo CLI） |

当前结果：**78 passed**（Docker 引擎不可用时 1 个 Docker 测试 skip）；`ruff check` 全绿。

## 7. 里程碑

| 阶段 | 内容 | 状态 |
|---|---|---|
| M0 | 事件总线、SQLite、配置 | ✅ |
| M1 | Agent 循环、工具、FakeLLM、local sandbox | ✅ |
| M2 | 环形流、DAG、decomposer、Docker | ✅（Docker 实测） |
| M3 | 并发、monitor → orchestrator、replan | ✅ |
| M4 | WebSocket 服务、Textual TUI | ✅ |
| M5 | 恢复、归档、多租户、全局调度 | ✅ |
| M6 | 自动 resume、端到端 demo、真实 API/容器验证 | ✅ |

## 8. 已知限制

- TUI 只做构造验证，没有交互式端到端测试。
- 容器默认断网；`web.fetch` 有授权，但容器内联网需要 spec 声明 `network=true` 并由用户批准。
- `judge` 检查在运行时没有配置 judge 模型，spec prompt 已禁止使用。
- Docker 只在 Windows + WSL2（Docker Desktop）验证。
- 全局调度是槽位限流 + 普通用户保底，不是抢占式优先级。
- `local` 沙箱无隔离，只能用于开发。
- guardrails 已覆盖 workspace/镜像/路径/URL/容器加固，但 secret 脱敏、提示注入、非 root 容器、资源配额仍在 P1/P2（见 13）。
