"""Sandbox abstraction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(slots=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str = ""
    timed_out: bool = False


class Sandbox(Protocol):
    async def start(
        self,
        *,
        image: str | None = None,
        workspace: str | None = None,
        task_id: str | None = None,
        network: bool = False,
    ) -> None:
        ...

    async def exec(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        ...

    async def stop(self) -> None:
        ...
