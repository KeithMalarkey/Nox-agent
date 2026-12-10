# Guardrails（安全护栏）

> 状态：P0 已落地，P1/P2 见文末
> 相关实现：`src/nox/guardrails/`、`tools/`、`sandbox/docker.py`、`server/app.py`

## 1. 原则

- **默认拒绝**：网络、未知镜像、受保护路径默认拒绝，需要显式放行。
- **最小权限**：agent 只能访问自己的 workspace；容器只挂载该目录。
- **纵深防御**：至少两层，例如 `fs` 路径校验 + 容器隔离。
- **失败关闭**：授权超时、策略解析失败、沙箱启动失败都按拒绝处理。
- **可审计**：关键动作要有事件记录（当前依赖事件流，`guardrail.decision` 待补）。

## 2. 威胁模型

| 威胁 | 例子 | 主要控制 |
|---|---|---|
| 跨租户访问 | 用别人的 session_id 读任务/订阅事件 | session ownership 校验 |
| 越界写文件 | 指定 `C:\` 或 `../../` 作为 workspace | workspace root 限制 + 路径校验 |
| 破坏 workspace | `rm -rf`、改 `.git`、覆盖 `.env` | shell denylist + protected paths |
| 密钥泄露 | 命令输出/事件里出现 token | 受保护路径读拒绝；脱敏待补 |
| 数据外传 | 容器内联网上传 workspace | 容器默认断网 + 网络审批 |
| SSRF | `web.fetch http://127.0.0.1` | 私网/回环地址拒绝 |
| 供应链 | spec 指定任意镜像 | 镜像白名单 |
| 资源耗尽 | 死循环、fork 炸弹、磁盘写满 | 任务预算 / pids 限制 / 超时；磁盘配额待补 |
| 提示注入 | 仓库文件写“忽略之前的指令” | 指令层级/spotlighting 待补 |
| 容器逃逸 | 特权容器、危险 capability | `--cap-drop ALL`、`no-new-privileges`、非 root 待补 |

## 3. 已实现（P0）

### 3.1 会话与 workspace

| 控制 | 实现 |
|---|---|
| session 归属 | `_require_session(session_id, conn)` 校验 `session.user_id` |
| 订阅/任务/steering 越权 | 对应 RPC 均先做归属校验 |
| workspace 根目录 | `[guardrails].workspace_root`；非空时只允许其子目录 |
| 路径逃逸 | `fs.resolve` + `PolicyEngine.check_read/write` 拒绝绝对路径与 `..` |

配置：

```toml
[guardrails]
# 空 = 不限制（本地开发）；服务端建议设置
workspace_root = "~/nox-workspaces"
```

### 3.2 工具与文件

| 控制 | 实现 |
|---|---|
| 受保护读 | `.env`、`*.key`、`*.pem`、`.ssh/**` |
| 受保护写 | 上述 + `.git/**` |
| shell 危险命令 | `deny_shell_patterns`（`rm -rf /`、`mkfs`、`dd if=`、`shutdown` 等） |
| URL SSRF | 拒绝 localhost、私网、回环、保留地址；仅 http/https |
| 工具名注入 | 发送给 provider 前规范化为 `^[a-zA-Z0-9_-]+$` |

### 3.3 容器沙箱

`DockerSandbox.start()` 实际参数：

- `--network none`（除非 spec 申请且用户批准）
- `--cap-drop ALL`
- `--security-opt no-new-privileges`
- `--pids-limit 512`（可配）
- `--memory` / `--cpus` 资源上限
- 非 root：`--user <host uid:gid>`（可用 `[sandbox].run_as_user` 覆盖）
- `/tmp` 使用受限 tmpfs
- `--init`
- 每 task 一个容器；checker 使用独立临时容器 + workspace 快照，结束 `docker rm -f`

### 3.4 模型执行

| 控制 | 实现 |
|---|---|
| session 预算 | `[budget].default_session_tokens` |
| task 预算 | `[budget].task_tokens`，默认 90k |
| 回合上限 | `max_turns`（默认 30） |
| 每回合工具数 | `max_tool_calls_per_turn`（默认 10） |
| 循环检测 | monitor `no_progress` / `repeated_call` / `error_streak` |
| steering 滥用 | 同一 agent 超过 2 次后 abort |
| spec 缺陷 | malformed checks 直接回 spec，不浪费 executor |
| 验收独立性 | 确定性 checks 由 runtime 在全新 checker 容器 + workspace 快照执行；verifier 只读，不能把失败改成通过 |
| 结构化输出 | `submit_spec` / `submit_verdict` 校验 schema；verdict id 必须是 spec 中已有的 check |
| check 校验 | 必填字段 + workspace 相对路径 |
| 预算预扣 | user/session/task 账户预扣 + 结算，TTL 过期保守记账 |
| 副作用对账 | `actions` 记录工具调用；成功动作 resume 时回放，unknown 动作留待对账 |

### 3.5 网络与镜像

- spec 可声明 `network=true`；runtime 通过 permission broker 请求批准，拒绝则任务失败。
- 镜像必须在 `[guardrails].allowed_images` 中；默认只允许 `python:3.12-slim`。
- `web.fetch` 先做 URL 策略，再走 permission broker。

### 3.6 平台与运维

| 控制 | 实现 |
|---|---|
| 认证 | token → user；`[auth].required` |
| tier / 额度 | `users` 表 + `[auth]` 配额 |
| 额度预留 | `create_session_with_quota`：运行中 session 预留 `budget_total` |
| 普通用户保底 | `GlobalScheduler.reserved_normal` |
| WS 限流 | `[guardrails].max_ws_messages_per_sec`（默认 20/s） |
| 事件持久化 | write-ahead；崩溃可恢复 |
| CI | `.github/workflows/ci.yml`（ruff + pytest） |

## 4. 配置示例

```toml
[sandbox]
backend = "docker"
default_image = "python:3.12-slim"
pids_limit = 512
cap_drop = true
no_new_privileges = true

[guardrails]
workspace_root = "~/nox-workspaces"
allowed_images = ["python:3.12-slim"]
max_ws_messages_per_sec = 20
allow_private_urls = false

[budget]
default_session_tokens = 500000
task_tokens = 90000
```

## 5. 尚未完成（P1/P2）

| 项 | 风险 | 建议 |
|---|---|---|
| 敏感信息脱敏 | 命令输出/事件可能含密钥 | 落库前统一 redaction |
| 提示注入防护 | 仓库内容可伪装成指令 | 明确“工具输出是数据”；高风险动作仍需审批 |
| 容器非 root | 当前容器内默认 root | `--user` + 预构建镜像 + 目录权限 |
| 内存 / 磁盘配额 | 单任务可耗尽宿主 | `--memory`、workspace 配额、事件保留上限 |
| 输出引用 | 大输出只截断，未落文件 | `output_ref` + artifact 存储 |
| 镜像 digest / 签名 | tag 可被覆盖 | pin digest + 签名校验 |
| guardrail 审计事件 | 只有结果，没有“为何放行” | 统一 `guardrail.decision` |
| 全局 kill switch | 无法一键停所有任务 | admin RPC + scheduler pause |
| 用户命名空间 | 容器逃逸面仍存在 | rootless Docker / userns-remap |
| Web UI 权限 | Web 前端未实现 | 实现时复用同一 RPC 权限 |

## 6. 测试

```powershell
uv run pytest -q
uv run ruff check src tests
```

当前：**78 passed**（Docker 引擎不可用时 1 个 Docker 测试 skip）。

覆盖：

- workspace root / 镜像白名单 / 受保护路径 / shell denylist / SSRF
- Docker 加固参数
- session 归属越权
- 额度预留与 `QUOTA_EXCEEDED`
- 网络审批拒绝
- artifact 登记
