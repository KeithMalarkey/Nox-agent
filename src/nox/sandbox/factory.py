"""Sandbox factory."""

from __future__ import annotations

import re
from pathlib import Path

from ..config import SandboxConfig
from .base import Sandbox
from .docker import DockerSandbox
from .local import LocalSandbox

_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe(value: str) -> str:
    return _SAFE_RE.sub("-", value)[:80]


def create_sandbox(
    config: SandboxConfig,
    workspace: str | Path,
    task_id: str | None = None,
    session_id: str | None = None,
) -> Sandbox:
    if config.backend == "docker":
        name = None
        if task_id:
            name = f"nox-{_safe(session_id or 'ses')}-{_safe(task_id)}"
        return DockerSandbox(
            workspace,
            name=name,
            pids_limit=config.pids_limit,
            cap_drop=config.cap_drop,
            no_new_privileges=config.no_new_privileges,
            memory_limit=config.memory_limit,
            cpu_limit=config.cpu_limit,
            run_as_user=config.run_as_user,
        )
    return LocalSandbox(workspace)
