# Nox

事件驱动的多 agent 运行时：任务拆解 → spec / executor / verifier 环形流 → 沙箱执行 → 验收交付。

设计文档在 `docs/`，从 [需求规格](docs/00-requirements.md) 和 [索引](docs/README.md) 开始。
图形化架构见 [docs/12-architecture-diagrams.md](docs/12-architecture-diagrams.md)，或直接打开 [docs/architecture.html](docs/architecture.html)。

## 当前状态

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M0 | 事件总线、SQLite 持久化、配置、模型 | ✅ 完成 |
| M1 | pi 式 Agent 循环、工具系统、FakeLLM、local sandbox | ✅ 完成 |
| M2 | 环形流编排、DAG 会话、decomposer、重试路由 | ✅ 完成（Docker 已验证） |
| M3 | 会话内并发、monitor → orchestrator、replan | ✅ 完成 |
| M4 | WebSocket 服务、Textual TUI | ✅ 完成 |
| M5 | 启动恢复、归档/压缩、多租户、全局调度 | ✅ 完成 |
| M6 | 自动 resume、端到端 demo、真实 API/容器验证 | ✅ 完成 |

已实现并通过测试：

- 事件先落库再派发、DAG 校验、FairScheduler 加权公平调度、上下文裁剪
- 工具校验/执行、Agent 工具循环、user/session/task 预算预扣与速率令牌桶
- spec → executor → verifier 闭环、runtime 独立 checker 容器 + workspace 快照、失败回退、spec 重写、下游 blocked
- checkpoint / action journal / resume 回放、monitor 事件流 hook、orchestrator steer/abort、失败任务 replan
- WebSocket 服务（认证 / 会话 / 提交 / 订阅回放 / steering / 授权）
- 启动恢复、中断任务自动 resume、事件归档与压缩
- 用户 tier / 额度、跨会话全局并发槽位
- Guardrails：workspace 根目录、会话归属、镜像白名单、受保护路径、增强 shell denylist、SSRF、WS 限流、非 root / 内存 / CPU / tmpfs 容器加固
- CI（GitHub Actions：uv sync + ruff + pytest）
- DeepSeek tool calling、Docker 沙箱（文件挂载、断网、清理）

## 快速开始

需要 Python 3.11+；项目用 **uv** 管理依赖和虚拟环境（`uv.lock` 已提交）。

```powershell
uv sync
uv run pytest -q
uv run nox demo
uv run nox demo-ring
uv run nox demo-e2e
```

- `demo`：脚本化 LLM 跑“写文件 → 结束”。
- `demo-ring`：完整 spec / executor / verifier 环形流，并落库。
- `demo-e2e`：3 节点 DAG，A、B 并发，C 依赖两者。

真实运行（当前 `config.toml` 已配 DeepSeek + Docker）：

```powershell
uv run nox run "Create hello.py containing print('hello'). Run it with shell to verify." `
  --workspace .\workspace --budget 100000 --no-decompose
```

`--no-decompose` 跳过 decomposer，直接跑单任务；不加则自动拆解。多任务建议预算 200k 以上。

## 服务与 TUI

```powershell
# 终端 1
uv run nox serve

# 终端 2
uv run nox tui --workspace .\workspace
```

TUI 命令：`/new <goal>`、`/steer <text>`、`/approve <id>`、`/deny <id>`、`/tasks`、`/stop`、`/quit`。
WebSocket 默认 `ws://127.0.0.1:8787/ws`，协议见 `docs/08-clients.md`。

## 归档与压缩

```powershell
uv run nox archive <session_id>
uv run nox compact <session_id> --max-chars 4000
```

## 配置

当前仓库已生成 `config.toml`（DeepSeek 配置，已被 `.gitignore` 忽略）。

### DeepSeek

```toml
[llm]
base_url = "https://api.deepseek.com"
api_key_env = "DEEPSEEK_API_KEY"
api_key_file = "~/.nox/deepseek.key"
extra_body = { thinking = { type = "disabled" } }

[models]
default = "deepseek-flash"
```

把 key 写到仓库外的文件：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.nox" | Out-Null
notepad "$env:USERPROFILE\.nox\deepseek.key"
```

或设置环境变量（需重启终端/应用）：

```powershell
setx DEEPSEEK_API_KEY "sk-..."
```

模型可选 `deepseek-flash` / `deepseek-v4-pro`。通用模板见 `config.example.toml`，DeepSeek 模板见 `config.deepseek.example.toml`。

### 多租户 / 调度 / 恢复

- `[auth]`：`tokens`（token → user）、`tiers`（user → `vip`/`normal`）、`quota_tokens` / `vip_quota_tokens`。
- `[scheduler]`：`max_concurrent`、`reserved_normal`（普通用户保底槽位）。
- `[recovery]`：`resume_on_start` 自动续跑 `interrupted` 任务；`archive_on_close` 关闭 session 时自动归档。

### 沙箱

- 默认 `backend = "docker"`，镜像 `python:3.12-slim`，每个 task 一个容器，workspace 以 volume 挂载。
- 容器默认断网；需要 `pip install` 或联网命令时要单独调整网络策略。
- `local` 后端仅用于开发，无隔离。

## 结构

```
src/nox/
├── events.py           事件信封 + 进程内 pub/sub
├── models.py           Session / Task / TaskGraph / Spec / Check
├── config.py           TOML + 环境变量 + key 文件
├── storage/            SQLite、repository、归档/压缩
├── llm/                provider 抽象、DeepSeek/OpenAI 兼容 SSE 客户端、FakeLLM
├── agent/              Agent 循环、消息模型、上下文、角色 prompt
├── tools/              注册表 + 内置工具（fs / shell / web / assert / submit / interact）
├── sandbox/            Sandbox 协议、Docker、local 降级
├── runtime/            调度器、monitor hooks、orchestrator、环形流、会话
├── server/             WebSocket 服务、订阅回放、授权 broker
└── tui/                Textual 客户端
```

## 已知限制

- TUI 只做了构造与导入验证，没有做交互式端到端测试。
- 沙箱默认断网；spec 可声明 `network=true`，运行时通过 permission broker 请求批准。
- guardrails 已覆盖 workspace / 会话归属 / 镜像白名单 / 受保护路径 / SSRF / 容器加固；secret 脱敏、提示注入、非 root 容器仍是 P1。
- Docker 只在 Windows + WSL2（Docker Desktop）环境验证过。
- 全局调度是“槽位限流 + VIP/普通保底”，不是严格抢占式优先级调度。

## 实测记录

- **单任务闭环**：DeepSeek `deepseek-flash` + Docker `python:3.12-slim`，spec / executor / verifier 通过，12,697 tokens。
- **多任务 DAG**：todo CLI（实现 + 单测 + README），3 个任务全部 `done`，165,380 tokens；workspace 内 `python -m unittest -v` 16 个测试通过。
- Docker 容器内 `python hello.py`、workspace volume 挂载、断网均正常。
- DeepSeek 工具名兼容处理：`fs.read` → `fs_read` 发送，响应映射回内部名。
- 测试：78 passed（Docker 引擎不可用时 1 个 Docker 测试 skip）；`ruff` 全绿。

调优过程中修掉的问题：

- spec 提交缺少 `check.id` / 缺少 `cmd` 时直接在 spec 阶段拒绝，避免 verifier 才发现。
- 任务级 token 预算（默认 90k），防止单个 executor 循环吃光 session 预算。
- verifier 判定为“spec 缺陷”时直接回 spec，不再浪费 executor 重试。
- 节点 id 加 graph 前缀，避免不同 session 的 `readme`、`tests` 互相覆盖。
- 对文档类任务限制 checks 数量，并禁止 `judge`（未配置 judge 模型）。

## 测试

```powershell
uv run pytest -q
uv run ruff check src tests
```
