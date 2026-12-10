# 工具系统设计

> **我给你的交付**：这是我为你实现的工具系统说明。
> 当前实现见 [09-工程实现](09-engineering.md) 与 [11-实现状态映射](11-implementation-status.md)。
> 状态：v1.0 ｜ 更新：2026-12-08

下面是我实现的工具抽象、执行管线和按 role 划分的工具集。

## 1. 我实现的目标

我为你做的是统一工具描述、执行、权限与观测：宿主侧只做“描述 + 决策 + 记录”，实际执行放在你指定的 Docker 沙箱里。

## 2. 核心抽象

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str                    # 唯一名，带命名空间，如 fs.read
    description: str             # 给模型看的用途说明（最影响效果）
    parameters: dict             # JSON Schema，additionalProperties=False
    category: str                # fs / shell / web / agent / interaction / memory
    dangerous: bool = False      # 是否需用户授权
    parallel_safe: bool = True   # 是否可与其他调用并行
```

- `handler` 不放在 spec 里：宿主侧只持有描述与路由信息，执行入口由沙箱层提供。
- 模型侧只看到 `name / description / parameters`。

## 3. 调用循环

```
LLM 返回 tool_calls
  → 参数校验（JSON Schema 子集，手写校验）
  → 权限判定（allow / ask / deny）
  → 在容器内执行
  → 输出裁剪
  → 封装结果并落库
  → 追加进上下文，再次调用 LLM
  → 无 tool_calls 或达到 max_steps 时结束
```

约定：

- **失败即结果**：handler 内部抛异常，由 runtime 捕获并序列化为 `{ok: false, error}` 回给模型（pi agent 语义），让模型自行纠错；runtime 只硬处理参数非法、权限拒绝、超时。
- **只读并行、写操作串行**：`parallel_safe=True` 的调用可并发，其余排队。
- **必有硬上限**：每次 LLM 回合的 tool_calls 数与总工具调用次数都设上限，防止死循环。

## 4. 注册与发现

| 方式 | 用途 |
|---|---|
| 装饰器注册 | 内置工具的默认方式，启动时收集进 registry |
| 配置式 | 用户自定义工具（name / schema / 执行命令模板） |
| MCP | 外部 server 动态提供工具（后续扩展） |

- 工具名全局唯一，MCP 工具加前缀避免冲突。
- 按 **toolset** 授予不同 role，而不是所有 agent 拿全量工具。
- **provider 工具名规范化**：DeepSeek/OpenAI 要求 `^[a-zA-Z0-9_-]+$`，发送前把 `fs.read` 映射为 `fs_read`，收到 tool_call 后再映射回内部名。

## 5. 按 role 的工具集

| Role | 工具 | 说明 |
|---|---|---|
| spec | `fs.read` `fs.glob` `fs.grep` `ask_user` | 只读；产出 requirements + checks |
| executor | `fs.read` `fs.write` `fs.edit` `shell` `web.fetch` | 唯一可写；联网需授权 |
| verifier | `assert.run` `fs.read` | 执行 checks，只读文件 |
| supervisor | `task.*` `agent.message` `ask_user` | 编排与状态观测，不直接改代码 |

实际 toolset 以 `src/nox/tools/builtin/__init__.py` 的 `ROLE_TOOLS` 为准：specs 额外有 `submit_spec`，verifier 有 `submit_verdict`；`ask_user` 需要运行时注入回调，CLI 默认不可用；`judge` 检查暂未配置 judge 模型。

## 6. 执行管线（宿主 / 容器分工）

| 阶段 | 位置 | 说明 |
|---|---|---|
| 参数校验 | 宿主 | 不合法直接返回错误结果 |
| 权限判定 | 宿主 | 查策略，必要时发授权事件等待用户 |
| 执行 | 容器 | `docker exec` 调用沙箱内 runner；文件经 volume 读写 |
| 输出裁剪 | 宿主 | 头尾各 N 行，完整输出落库，结果中给 `output_ref` |
| 事件落库 | 宿主 | 先写 SQLite 再派发 |

## 7. 工具清单（首版）

| 工具 | 参数 | 行为 |
|---|---|---|
| `fs.read` | `path`, `offset?`, `limit?` | 读文本，带行号 |
| `fs.write` | `path`, `content` | 覆盖写（新建） |
| `fs.edit` | `path`, `old`, `new`, `replace_all?` | 精确替换，唯一匹配才改 |
| `fs.list` | `path` | 列目录 |
| `fs.glob` | `pattern`, `path?` | 文件匹配 |
| `fs.grep` | `pattern`, `path?`, `include?` | 内容搜索 |
| `shell` | `cmd`, `cwd?`, `timeout?` | 容器内执行，返回退出码与裁剪输出 |
| `web.fetch` | `url`, `format?` | 抓取网页，需网络授权 |
| `assert.run` | `checks` | 执行 spec 中的检查项（见 01 文档 5.1） |
| `ask_user` | `question`, `options?` | 经 EventBus 向 TUI/client 提问 |
| `agent.message` | `to`, `type`, `payload` | agent 间通信 |
| `task.update` | `task_id`, `status`, `note?` | 更新任务状态 |

## 8. 结果信封

```json
{
  "ok": true,
  "data": "…",
  "output_ref": "file:artifacts/xxx.log",
  "exit_code": 0,
  "duration_ms": 1234,
  "truncated": false
}
```

- 大输出一律"摘要 + 引用"，原文落 SQLite / 文件。
- `output_ref` 供 verifier 与日志链路追溯。

## 9. 事件

| 事件 | 时机 |
|---|---|
| `tool.requested` | 参数校验通过后 |
| `permission.requested` / `permission.responded` | 需要授权时 |
| `tool.completed` | 执行结束（含失败、耗时、退出码） |

## 10. 权限策略

- 三级：`allow`（直接执行）/ `ask`（发授权事件）/ `deny`（直接拒绝）。
- 按 role + 工具 + 参数特征配置，例如：`shell` 允许、`web.fetch` 需 ask、写 workspace 外路径 deny。
- 授权超时默认拒绝。

## 11. 工程约定

- schema 严格校验，`additionalProperties: false`。
- 工具数量按 role 控制在 5–10 个。
- 交互式命令禁止；长任务必须可 abort（容器可 kill）。
- 所有调用可重放：参数与结果都进事件日志。

## 12. 待确认

- 配置式自定义工具的执行方式（模板命令 or 容器内脚本）。
- `assert.run` 是否由 verifier 独占，还是 supervisor 也可触发复查。
