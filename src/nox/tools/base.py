"""Tool primitives: context, result envelope, permission broker."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class PermissionBroker(Protocol):
    async def request(self, kind: str, detail: dict[str, Any], *, timeout: float | None = None) -> bool:
        ...


class AllowAllPermissions:
    async def request(self, kind: str, detail: dict[str, Any], *, timeout: float | None = None) -> bool:
        return True


class DenyAllPermissions:
    async def request(self, kind: str, detail: dict[str, Any], *, timeout: float | None = None) -> bool:
        return False


@dataclass(slots=True)
class ToolContext:
    session_id: str
    agent_id: str
    role: str
    workspace: Path
    task_id: str | None = None
    sandbox: Any | None = None
    permissions: PermissionBroker = field(default_factory=AllowAllPermissions)
    bus: Any | None = None
    repo: Any | None = None
    policy: Any | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolResult:
    ok: bool = True
    data: Any = None
    error: str | None = None
    output_ref: str | None = None
    exit_code: int | None = None
    duration_ms: int = 0
    truncated: bool = False
    terminate: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "data": self.data,
            "error": self.error,
            "output_ref": self.output_ref,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "truncated": self.truncated,
            "terminate": self.terminate,
        }
