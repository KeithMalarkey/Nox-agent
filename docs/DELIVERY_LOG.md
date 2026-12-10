# Nox 交付日志

> 记录我（AI agent）向你交付了什么、如何验证、对应哪个提交。
> 设计说明见 [AGENT_DESIGN](AGENT_DESIGN.md)；实现细节见 [09](09-engineering.md)，差异见 [11](11-implementation-status.md)，安全见 [13](13-guardrails.md)。

## 总览

| # | 日期 | 交付批次 | 验证 | 提交 |
|---|---|---|---|---|
| 1 | 2026-12-08 | 设计定稿 + 骨架（M0/M1） | 单元测试通过 | 尚未入 Git |
| 2 | 2026-12-09 11:09 | 完整运行时（M0–M6）+ 文档 | 63 passed | `96c2127` |
| 3 | 2026-12-09 11:19 | 重命名 Nox | 测试通过 | `907f2ee` |
| 4 | 2026-12-09 13:29 | 真实多任务 + prompt 调优 | 67 passed；真实 3 任务 3/3 | `b7d4866` |
| 5 | 2026-12-09 13:55 | 文档同步 + 移除未用 pydantic | 66 passed，1 skip | `2bbb457` |
| 6 | 2026-12-09 14:08 | 图形化架构（8 张图 + HTML） | 8 张 SVG 渲染通过 | `b20e3a8` |
| 7 | 2026-12-09 16:15 | P0 Guardrails + artifacts + CI | 78 passed；真实单任务通过 | `26d96de` |
| 8 | 2026-12-10 | 交付日志 + Agent 设计摘要 + 文档口径调整 | 本次提交 | 见文末 |

## 详细记录

### 1. 2026-12-08：设计定稿 + 骨架

**你的需求**

- 原 Arch Linux 上的 agent 项目因崩溃丢失，需要重新实现。
- 逐步口述设计，先整理需求/架构，再实现。

**我交付了**

- `docs/00`–`docs/10`：需求、任务模型、Agent 循环、Supervisor、持久化、客户端、工程实现等设计文档。
- Python 3.12.10（用户级安装）+ 虚拟环境。
- 事件总线、SQLite、Agent 循环、工具注册表、FakeLLM、local sandbox。
- 第一版单测与离线 demo。

**验证**

- 26 个单测通过。
- `nox demo` 可写文件并结束。

**说明**

- 此时还没有 Git 仓库，交付只存在于本地文件。

### 2. 2026-12-09 11:09：完整运行时 `96c2127`

**你的需求**

- 继续实现 M2–M6，并能够真实运行。

**我交付了**

- M2：spec → executor → verifier 环形流、DAG、decomposer、重试路由、Docker sandbox。
- M3：会话内并发、monitor hooks、orchestrator steer/abort、replan。
- M4：WebSocket 服务（认证/会话/提交/订阅回放/授权）、Textual TUI。
- M5：启动恢复、归档/压缩、tier/额度、跨会话全局调度。
- M6：自动 resume、离线 demo、文档。
- uv 迁移：`pyproject.toml`、`uv.lock`、`.python-version`、README 命令。
- 首次 Git 提交与 `.gitignore`。

**验证**

- 63 passed；`ruff` 全绿。
- `demo` / `demo-ring` / `demo-e2e` 可离线运行。

### 3. 2026-12-09 11:19：Nox 重命名 `907f2ee`

**你的需求**

- Agent 命名为 **Nox**，仓库 `Nox-agent`。

**我交付了**

- 包路径 `src/nox`，CLI `nox`，发行名 `nox-agent`。
- 配置/key 路径统一到 `~/.nox/`。
- 测试与文档引用同步。

**验证**

- `uv run nox --help` 正常；测试通过。

### 4. 2026-12-09 13:29：真实多任务 + prompt 调优 `b7d4866`

**你的需求**

- 用真实 DeepSeek + Docker 跑一次多任务 case，并调 prompt。

**我交付了**

- 真实 case：todo CLI（实现 + 单测 + README）。
- 修复任务 ID 跨 session 冲突（节点 id 加 graph 前缀）。
- spec 阶段 Check 必填字段/相对路径校验。
- 任务级 token 预算（默认 90k）。
- verifier 判定 spec 缺陷时直接回 spec。
- steering 超限后 abort。
- prompt 规则：只返回 leaf、文档 checks 精简、禁止 judge、`/workspace` 相对路径、禁止死循环。

**验证**

- 最终 3 个任务全部 `done`，165,380 tokens。
- workspace 内 `python -m unittest -v`：16 个测试通过。
- 67 passed；`ruff` 全绿。
- 此前失败轮次（v2/v3/v4）暴露的问题已逐项修复。

**交付物路径**

- `C:\Users\24956\nox-cases\todo-cli-v5`

### 5. 2026-12-09 13:55：文档同步 `2bbb457`

**你的需求**

- docs 架构描述与实际代码同步。

**我交付了**

- 重写 `docs/09-engineering.md`（实际目录、模块、生命周期、配置）。
- 新增 `docs/11-implementation-status.md`（设计 → 代码 → 偏差）。
- 更新索引、需求、任务模型、Agent 循环、Supervisor、持久化、客户端、平台状态。
- 01–08/10 加“设计记录”标记。
- 移除未使用的 pydantic 依赖，刷新 `uv.lock`。

**验证**

- 66 passed，1 个 Docker 测试 skip；`ruff` 全绿。

### 6. 2026-12-09 14:08：图形化架构 `b20e3a8`

**你的需求**

- 需要一份图形化架构描述。

**我交付了**

- `docs/12-architecture-diagrams.md`：8 张 Mermaid 图。
- `docs/diagrams/*.svg`：渲染好的 SVG。
- `docs/architecture.html`：离线 HTML 预览。
- GitHub/根 README 入口。

**验证**

- 8 张图经 mermaid.ink 实际渲染通过（HTTP 200）。

### 7. 2026-12-09 16:15：Guardrails + artifacts + CI `26d96de`

**你的需求**

- 补齐待完成项与 guardrails 设计。

**我交付了**

- `docs/13-guardrails.md`：威胁模型、控制项、配置、剩余缺口。
- P0 guardrails：
  - workspace root、session 归属校验、镜像白名单。
  - 受保护路径（`.env`/`.git`/密钥）、shell denylist、SSRF 防护。
  - spec `network=true` + permission broker 授权。
  - Docker `cap-drop ALL` / `no-new-privileges` / `pids-limit` / `--init`。
  - WebSocket 限流。
- 额度原子预留（运行中 session 预留 budget）。
- executor artifact 登记（path + sha256 + size）。
- GitHub Actions（`uv sync --frozen` + ruff + pytest）。
- 架构图新增第 9 张：Guardrails 执行点。

**验证**

- 78 passed（Docker 引擎可用时）；`ruff` 全绿。
- 真实单任务回归：10,397 tokens，1/1 done，`artifact.created hello.py`。

### 8. 2026-12-10：交付日志 + 设计摘要

**你的需求**

- docs 口吻不对：需要“你对我的交付”的日志，并同步 agent 设计信息。

**我交付了**

- 本文件 `docs/DELIVERY_LOG.md`：按时间记录交付内容、验证、提交。
- `docs/AGENT_DESIGN.md`：当前 Agent 设计摘要（角色、循环、任务、事件、guardrails、配置）。
- 调整 `docs/README.md` 阅读顺序：交付日志 → Agent 设计 → 架构图 → 实现/安全。
- 根 README 增加交付日志入口。

**待提交**

- 本次变更见 `git log` 最新提交。

## 当前状态

| 项 | 状态 |
|---|---|
| 仓库 | https://github.com/KeithMalarkey/Nox-agent |
| 分支 | `main` |
| 测试 | 78 passed（Docker 可用） |
| 真实链路 | DeepSeek `deepseek-flash` + Docker 已验证 |
| 架构图 | 9 张 Mermaid + SVG + HTML |
| Guardrails | P0 已实现；P1/P2 见 13 |

## 后续交付计划

1. `output_ref`：大输出落文件/落库，可追溯。
2. secret 脱敏：事件/日志中的 key/token。
3. 提示注入防护、容器非 root、内存/磁盘配额。
4. TUI 交互测试 / Web UI。
5. `guardrail.decision` 审计事件、全局 kill switch。
