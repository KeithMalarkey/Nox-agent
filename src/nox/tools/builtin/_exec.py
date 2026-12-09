"""Execute a command through the sandbox (or host fallback)."""

from __future__ import annotations

from ...sandbox.base import ExecResult
from ...sandbox.local import LocalSandbox
from ..base import ToolContext


async def exec_command(
    ctx: ToolContext,
    cmd: str,
    *,
    cwd: str | None = None,
    timeout: float | None = 120.0,
) -> ExecResult:
    if ctx.sandbox is not None:
        return await ctx.sandbox.exec(cmd, cwd=cwd, timeout=timeout)
    return await LocalSandbox(ctx.workspace).exec(cmd, cwd=cwd, timeout=timeout)


def truncate(text: str, limit: int = 8000) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]", True
