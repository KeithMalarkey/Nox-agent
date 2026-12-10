# 平台与多租户（外围）

> **我给你的交付**：这是我为你实现的多租户/平台能力说明。
> 当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

下面是我实现的账号、额度、保底槽位和未完成项。

## 0. 实现状态

- 账号 / tier / 额度 / 保底槽位已实现（`users` 表 + `[auth]` + `[scheduler]`）。
- 计费、管理 API、多机调度未实现。
- 仓库当前为 GitHub 公共仓库，是否私有由部署方决定。

> 状态：v0.1（实现方定稿）｜ 更新：2026-12-08
> 定位：不属于 agent 核心；首版只保留字段与接口，逻辑可后置。

## 1. 我实现的用户与权限

我按“账号 → session → 任务”给你做了隔离：

| 概念 | 说明 |
|---|---|
| user | 账号，含 `tier`（vip / normal）、额度、状态 |
| session | 归属于 user，所有任务、事件、产物按 session 隔离 |
| admin | 可配置模型、镜像白名单、额度策略，查看全局 |

- 认证：token（首版为静态 token 表；后续可接 OAuth）。
- 服务端每个请求校验 `session.user_id == token.user_id`。

## 2. 额度与优先级

- **优先级**：`pinned → tier → 显式优先级 → 关键路径 → 老化`。
- **保底**：为非 VIP 预留并发位（默认 1），避免 VIP 满载时饿死。
- **额度**：按 session 预设 token 预算；VIP 额度更高；超限中断并告警。
- 额度的扣减以 provider usage 为准。

## 3. 调度器拓扑

- **全局就绪堆**：跨 session 聚合，条目带 `user_id / tier / session_id`。
- agent 池与 `max_concurrent` 全局共享。
- 每个 session 的内存视图仍是 `TaskTable`。

## 4. 管理面

| 能力 | 首版 |
|---|---|
| 模型配置 | config 文件 + `config.set` |
| 镜像白名单 | config 列表，spec 指定镜像时校验 |
| 额度策略 | 按 tier 的默认值 |
| 全局状态 | `monitor.snapshot` 汇总 |
| 审计 | events 表查询 |

## 5. 部署形态

- 单机单进程（uvicorn/aiohttp + SQLite）。
- 反向代理负责 TLS。
- 后续扩展：Postgres、Redis（总线）、多 worker（按 session 分片）。

## 6. 演进路线

1. 静态 token + config 额度。
2. 数据库 user 表 + 管理 API。
3. 计费与用量报表。
4. 多机调度与租户级限流。
