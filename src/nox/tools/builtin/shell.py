"""Shell tool."""

from __future__ import annotations

from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec
from ._exec import exec_command, truncate

MAX_OUTPUT = 8000


async def run_shell(args: dict, ctx: ToolContext) -> ToolResult:
    if ctx.policy is not None:
        allowed, reason = ctx.policy.check_shell(args["cmd"])
        if not allowed:
            return ToolResult(ok=False, error=reason)
    timeout = min(float(args.get("timeout", 120)), 600.0)
    result = await exec_command(ctx, args["cmd"], cwd=args.get("cwd"), timeout=timeout)
    stdout, out_cut = truncate(result.stdout, MAX_OUTPUT)
    stderr, err_cut = truncate(result.stderr, MAX_OUTPUT)
    ok = result.exit_code == 0 and not result.timed_out
    error = None
    if result.timed_out:
        error = f"command timed out after {timeout:g}s"
    elif result.exit_code != 0:
        error = f"exit code {result.exit_code}"
    return ToolResult(
        ok=ok,
        data={"stdout": stdout, "stderr": stderr, "timed_out": result.timed_out},
        error=error,
        exit_code=result.exit_code,
        truncated=out_cut or err_cut,
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="shell",
            description="Run a shell command in the workspace. Returns exit code, stdout and stderr.",
            parameters={
                "type": "object",
                "properties": {
                    "cmd": {"type": "string"},
                    "cwd": {"type": "string", "description": "Working directory relative to workspace"},
                    "timeout": {"type": "integer", "description": "Seconds, max 600"},
                },
                "required": ["cmd"],
                "additionalProperties": False,
            },
            category="shell",
            dangerous=True,
            parallel_safe=False,
            execution_mode="sequential",
        ),
        run_shell,
    )
