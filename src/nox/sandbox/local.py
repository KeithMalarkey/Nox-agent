"""Development-only sandbox: runs commands directly on the host workspace.

No isolation. Use Docker for anything untrusted.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from .base import ExecResult

_SENSITIVE_ENV = re.compile(
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.IGNORECASE
)


def _safe_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not _SENSITIVE_ENV.search(key)
    }


class LocalSandbox:
    def __init__(self, workspace: str | Path) -> None:
        self.workspace = Path(workspace)

    async def start(
        self,
        *,
        image: str | None = None,
        workspace: str | None = None,
        task_id: str | None = None,
        network: bool = False,
    ) -> None:
        if workspace:
            self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)

    async def exec(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        workdir = self.workspace / cwd if cwd else self.workspace
        workdir.mkdir(parents=True, exist_ok=True)
        merged = {**_safe_environment(), **(env or {})}
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=merged,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            stdout, stderr = await proc.communicate()
            return ExecResult(
                exit_code=-1,
                stdout=stdout.decode("utf-8", errors="replace"),
                stderr=stderr.decode("utf-8", errors="replace"),
                timed_out=True,
            )
        return ExecResult(
            exit_code=int(proc.returncode or 0),
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )

    async def stop(self) -> None:
        return None
