# 工程实现

> 状态：v1.0（实现方定稿）｜ 更新：2026-12-08

## 1. 技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| 语言 | Python 3.11+ | 原项目语言，asyncio 成熟 |
| 异步 | asyncio | 单进程高并发、与事件总线天然契合 |
| HTTP/WS | aiohttp | 一个依赖同时做服务端与客户端 |
| 存储 | aiosqlite + raw SQL | 轻量、可控、无 ORM |
| 模型调用 | httpx（SSE 流式） | 不锁定 SDK，兼容 OpenAI 协议 |
| 校验 | pydantic v2 | 事件、Spec、工具参数 |
| TUI | Textual | 跨平台、组件化、异步 |
| 沙箱 | Docker CLI（subprocess） | 不引入 SDK，跨平台一致 |
| 测试 | pytest + pytest-asyncio | 标准 |

可选：`structlog`（结构化日志）、`ruff` / `mypy`（质量）。

## 2. 目录结构

```
agent/
├── pyproject.toml
├── config.example.toml
├── docs/
├── src/agentrt/
│   ├── __main__.py            # serve / tui / run 子命令
│   ├── config.py              # TOML + env 配置
│   ├── models.py              # Session / Task / TaskGraph / Spec / Check / Artifact
│   ├── events.py              # Event 信封、事件类型、EventBus
│   ├── storage/
│   │   ├── schema.sql
│   │   ├── db.py              # 连接、WAL、迁移
│   │   ├── repo.py            # 读写 SQL
│   │   └── writer.py          # 单写者队列
│   ├── llm/
│   │   ├── base.py            # LLMClient / StreamEvent / ToolCall
│   │   ├── openai.py          # SSE + tool calling
│   │   └── fake.py            # 脚本化，测试用
│   ├── agent/
│   │   ├── loop.py            # pi 式 Agent
│   │   ├── messages.py        # AgentMessage
│   │   ├── context.py         # transform_context / convert_to_llm / 压缩
│   │   ├── roles.py           # 各 role 的 prompt 与 toolset
│   │   └── prompts/           # 文本模板
│   ├── tools/
│   │   ├── registry.py
│   │   ├── result.py          # 结果信封
│   │   └── builtin/
│   │       ├── fs.py
│   │       ├── shell.py
│   │       ├── web.py
│   │       ├── asserts.py
│   │       ├── submit.py      # submit_spec / submit_verdict / submit_plan
│   │       └── interact.py    # ask_user / agent_msg / task_update
│   ├── sandbox/
│   │   ├── base.py            # Sandbox 协议
│   │   ├── docker.py
│   │   ├── local.py           # 无 Docker 时的开发降级
│   │   └── factory.py
│   ├── runtime/
│   │   ├── session.py
│   │   ├── scheduler.py       # 全局就绪堆
│   │   ├── orchestrator.py
│   │   ├── decomposer.py
│   │   ├── monitor.py         # 状态机 + hooks
│   │   ├── hooks.py
│   │   └── recovery.py
│   ├── server/
│   │   ├── app.py             # aiohttp WS
│   │   ├── protocol.py        # 帧定义与校验
│   │   └── auth.py
│   └── tui/
│       ├── app.py
│       └── widgets.py
└── tests/
    ├── unit/
    ├── integration/
    └── conftest.py
```

## 3. 并发模型

```
单 asyncio 事件循环
├── bus.publish：校验 → 写库（单写者队列）→ 投递订阅者
├── agent run：每个 worker 一个 asyncio.Task
├── scheduler：事件驱动 + 5s tick（仅超时/快照）
├── monitor：事件订阅协程
├── server：每连接一个协程
└── docker exec：create_subprocess_exec，流式读 stdout/stderr
```

规则：

- 所有 I/O 用 async；同步阻塞（文件哈希、大 JSON）放 `run_in_executor`。
- 每个订阅者有独立 `asyncio.Queue(maxsize)`；UI 类队列满时合并/丢弃 delta，关键事件不丢。
- 任务取消用 `asyncio.CancelledError` + 显式 kill 容器。

## 4. 核心接口

```python
# events.py
@dataclass(slots=True)
class Event:
    event_id: str
    type: str
    ts: int
    session_id: str
    task_id: str | None = None
    agent_id: str | None = None
    role: str | None = None
    source: str = ""
    target: str | None = None
    correlation_id: str | None = None
    seq: int | None = None
    payload: dict = field(default_factory=dict)

class EventBus:
    async def publish(self, event: Event) -> None: ...
    def subscribe(self, handler, *, types=None, task_id=None) -> Subscription: ...

# storage/repo.py
class Repo:
    async def append_event(self, event: Event) -> int: ...
    async def load_running_sessions(self) -> list[Session]: ...
    async def load_task_graph(self, session_id: str) -> TaskTable: ...

# sandbox/base.py
class Sandbox(Protocol):
    async def start(self, image: str, workspace: Path, task_id: str) -> None: ...
    async def exec(self, cmd: str, cwd: str | None, env: dict | None) -> ExecResult: ...
    async def put_file / get_file(...): ...
    async def stop(self) -> None: ...

# llm/base.py
class LLMClient(Protocol):
    async def stream(self, messages, tools, **opts) -> AsyncIterator[StreamEvent]: ...
```

## 5. 配置

```toml
[server]
host = "127.0.0.1"
port = 8787

[llm]
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[models]
default = "gpt-4o-mini"
decomposer = "gpt-4o"

[agent]
max_turns = 30
max_tool_calls_per_turn = 10
compact_threshold = 0.7
keep_turns = 8

[budget]
default_session_tokens = 500000

[sandbox]
backend = "docker"
default_image = "python:3.12-slim"
network_default = false

[hooks]
stall_seconds = 300
message_blocked_seconds = 30
permission_timeout_seconds = 60
```

- 密钥只从环境变量读。
- 配置可被 `config.set` 按会话覆盖（模型、预算）。

## 6. 日志与观测

- 事件是主要观测面；日志只做诊断（JSON 行）。
- 关键指标：任务数、成功率、平均 turns、token 消耗、工具失败率、恢复次数。
- 每 session 输出一份摘要（任务树、耗时、预算）。

## 7. 测试策略

| 层 | 内容 |
|---|---|
| 单元 | 事件信封、优先级堆、上下文压缩、checks 执行、权限判定 |
| 集成（无 Docker） | FakeLLM 驱动完整环形流；内存/临时 SQLite |
| 集成（Docker） | 起容器跑断言，缺 Docker 时 skip |
| 崩溃恢复 | 子进程写事件后 `kill -9`，重启校验状态与未丢事件 |
| 端到端 | 提交任务 → 产物落盘 → 报告生成 |

## 8. 里程碑

| 阶段 | 交付 | 验收 |
|---|---|---|
| M0 | 骨架、events、storage、config | 单测通过；事件先落库 |
| M1 | Agent 循环、FakeLLM、基础工具、local sandbox | 无 Docker 跑通一次对话 + 工具调用 |
| M2 | Docker sandbox、spec/executor/verifier 环形流 | 单任务闭环，checks 生效 |
| M3 | decomposer、会话内并发调度、monitor hooks + orchestrator、replan | 多任务并发、失败回退、blocked、自动纠偏 |
| M4 | WebSocket 服务、TUI | TUI 提交任务并实时观察 |
| M5 | 恢复、归档、多租户（含跨会话全局调度） | kill -9 后恢复；跨用户隔离 |
| M6 | 打磨、端到端演示、文档 | 验收场景 1–7 通过 |

## 9. 编码约定

- 全量类型标注；数据模型用 dataclass / pydantic。
- 异常分层：`AgentRTError` → `ConfigError / SandboxError / LLMError / StorageError`。
- 工具失败以结果返回，不向外抛。
- 不引入隐式全局状态；依赖显式注入（bus、repo、sandbox、llm）。
- 每个模块有最小单测，核心路径有集成测试。

## 10. 风险与对策

| 风险 | 对策 |
|---|---|
| Windows 上 Docker Desktop 未启动 | 启动检测 + 明确报错；local sandbox 仅用于开发 |
| 各厂商 tool calling 格式差异 | 统一内部 `ToolCall`，provider 层适配 |
| token 计数与账单不一致 | 以 provider usage 为准，允许漂移并在摘要中标注 |
| SQLite 单写者瓶颈 | 批量提交 + WAL；后期可换 Postgres |
| replan 成本高 | 每节点 1 次 + 相同失败直接升级 |
