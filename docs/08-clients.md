# 客户端接入（TUI / Web）

> **我给你的交付**：这是我为你实现的客户端与协议说明。
> 当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。

下面是我实现的协议帧、RPC 方法和 TUI 命令。

## 0. 实现偏差（以代码为准）

- WebSocket 服务已实现；**Web 前端未实现**，TUI 已实现（Textual 单文件）。
- 实际 RPC 额外包含：`session.archive`、`session.compact`、`run.resume`。
- `user.follow_up` 目前返回未接入。
- `auth.login` 返回 `tier / quota_tokens / used_tokens`。
- 订阅支持 `from_seq` 回放 + 按 seq 去重。

> 状态：v1.0（实现方定稿）｜ 更新：2026-12-08

## 1. 我统一的协议

我让你所有客户端都通过 **WebSocket + JSON** 连接 runtime：

```
ws://127.0.0.1:8787/ws
```

- 首帧 `auth.login`，携带 token；服务端解析出 `user_id`。
- 请求-响应 + 事件推送共用一个连接。
- 选择 WebSocket 而非 stdio：TUI、Web、远程客户端共用一套协议。

## 2. 协议帧

客户端 → 服务端：

```json
{ "id": "c1", "method": "task.submit", "params": { "...": "..." } }
```

服务端 → 客户端：

```json
{ "id": "c1", "ok": true, "result": { "...": "..." } }
{ "id": "c1", "ok": false, "error": { "code": "INVALID", "message": "..." } }
{ "type": "event", "event": { "event_id": "...", "seq": 123, "...": "..." } }
{ "type": "pong", "ts": 1765000000000 }
```

- 事件的 `seq` 来自 SQLite 自增，用于断线续传。

## 3. 方法

| 方法 | 参数 | 说明 |
|---|---|---|
| `auth.login` | `token` | 认证，返回 user 与额度 |
| `session.create` | `workspace`, `budget?` | 新建会话 |
| `session.list` | — | 当前用户的会话 |
| `session.resume` | `session_id`, `from_seq?` | 重连并回放 |
| `session.close` | `session_id` | 结束会话（触发归档） |
| `task.submit` | `goal`, `workspace?`, `budget?` | 提交目标 |
| `task.cancel` | `task_id` | 取消任务 |
| `task.list` / `task.show` | `session_id` / `task_id` | 查询 |
| `user.steer` | `task_id`, `text` | 运行中插入指令 |
| `user.follow_up` | `task_id`, `text` | 结束后追加 |
| `permission.respond` | `request_id`, `approved` | 审批 |
| `subscribe` | `session_id`, `types?`, `task_id?`, `from_seq?` | 订阅事件 |
| `unsubscribe` | `subscription_id` | 取消订阅 |
| `config.get` / `config.set` | `key`, `value?` | 模型 / 角色配置 |
| `ping` | — | 心跳 |

## 4. 事件订阅

- `subscribe` 后先回放 `from_seq` 之后的事件，再实时推送。
- 过滤维度：`types`（前缀匹配）、`task_id`、`agent_id`、`role`。
- UI 默认订阅：`task.*`、`agent.started/completed/failed`、`tool.completed`、`permission.*`、`budget.*`；`agent.message_delta` 合并后推送。
- 调试模式可订阅全量。
- 服务端每 session 保留最近 1000 条事件的内存环形缓冲，更早从 SQLite 回放。

## 5. 授权交互

```
permission.requested → 客户端弹窗 → permission.respond → permission.responded
```

- 默认超时 60s，超时按拒绝处理，并回 tool error。
- 多个客户端同时在线：任一批准生效，其余收到 `permission.responded` 同步状态。

## 6. TUI（Textual）

布局：

```
┌ 状态栏：user / session / 预算 / 连接 ────────────────┐
├ 任务树 ────────┬ 事件流 / 对话 ────────┬ Agent 状态 ┤
│ task 状态/进度  │ 按 agent 着色、工具折叠 │ role/turns │
├────────────────┴────────────────────────┴───────────┤
│ 输入框（普通输入=对话/任务，/ 开头=命令）              │
└──────────────────────────────────────────────────────┘
```

命令：

| 命令 | 作用 |
|---|---|
| `/new <goal>` | 新建任务 |
| `/task list` / `/task show <id>` / `/task cancel <id>` | 任务操作 |
| `/steer <text>` | 运行中纠偏（默认行为） |
| `/approve <id>` / `/deny <id>` | 审批 |
| `/budget <n>` | 修改会话预算 |
| `/model <role> <model>` | 切换模型 |
| `/logs [task]` | 查看事件 / 工具输出 |
| `/pause` / `/resume` | 暂停 / 恢复调度 |
| `/quit` | 退出 |

渲染规则：

- `agent.message_delta` 合并 50ms 刷新，避免逐 token 重绘。
- 工具输出默认折叠，显示"工具 / 耗时 / 退出码"，可展开全文。
- 错误与 critical 告警红色置顶。

## 7. Web 客户端

- 首版为浏览器单页应用，走同一 WebSocket 协议。
- 不做原生桌面壳；协议稳定后再考虑 Tauri。

## 8. 断线与重连

- 客户端保存 `session_id + last_seq`。
- 重连后 `session.resume` 回放缺失事件。
- 服务端检测到客户端断开：不中止任务，只停止推送。

## 9. 安全

- 默认仅监听 `127.0.0.1`；远程部署必须 TLS + token。
- 客户端只能发命令、审批、steering，不能直接调用工具。
- 服务端校验 `session.user_id == 当前 user_id`。
- 输入长度、频率限流（每连接 20 msg/s）。

## 10. 已定参数

| 项 | 值 |
|---|---|
| 端口 | 8787 |
| 编码 | JSON（不做 protobuf） |
| TUI | Textual |
| 桌面端 | 先 Web |
| 心跳 | 30s |
| 授权超时 | 60s |
