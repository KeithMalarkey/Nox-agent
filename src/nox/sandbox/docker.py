"""Docker sandbox: one long-lived container per task, workspace volume-mounted."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from .base import ExecResult


class SandboxUnavailable(RuntimeError):
    pass


class DockerSandbox:
    def __init__(
        self,
        workspace: str | Path,
        *,
        name: str | None = None,
        pids_limit: int = 512,
        cap_drop: bool = True,
        no_new_privileges: bool = True,
        memory_limit: str = "512m",
        cpu_limit: float = 1.0,
        run_as_user: str = "",
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.name = name
        self.image: str | None = None
        self.pids_limit = pids_limit
        self.cap_drop = cap_drop
        self.no_new_privileges = no_new_privileges
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.run_as_user = run_as_user

    @staticmethod
    def available() -> bool:
        return shutil.which("docker") is not None

    async def start(
        self,
        *,
        image: str | None = None,
        workspace: str | None = None,
        task_id: str | None = None,
        network: bool = False,
    ) -> None:
        if not self.available():
            raise SandboxUnavailable("docker CLI not found in PATH")
        if not image:
            raise SandboxUnavailable("sandbox.start requires an image")
        self.image = image
        self.name = self.name or f"nox-{(task_id or 'task').replace('/', '-')}"
        mount = Path(workspace).resolve() if workspace else self.workspace
        await self._run(["docker", "rm", "-f", self.name], check=False)
        argv = [
            "docker",
            "run",
            "-d",
            "--name",
            self.name,
            "--label",
            "nox=1",
            "--label",
            f"nox.task_id={task_id or ''}",
            "-v",
            f"{mount}:/workspace",
            "-w",
            "/workspace",
            "--init",
        ]
        if self.cap_drop:
            argv += ["--cap-drop", "ALL"]
        if self.no_new_privileges:
            argv += ["--security-opt", "no-new-privileges"]
        if self.pids_limit:
            argv += ["--pids-limit", str(self.pids_limit)]
        if self.memory_limit:
            argv += ["--memory", self.memory_limit]
        if self.cpu_limit and self.cpu_limit > 0:
            argv += ["--cpus", str(self.cpu_limit)]
        user = self.run_as_user
        if not user and hasattr(os, "getuid"):
            user = f"{os.getuid()}:{os.getgid()}"
        if user:
            argv += ["--user", user]
        argv += ["--tmpfs", "/tmp:rw,noexec,nosuid,size=64m"]
        argv += ["--env", "HOME=/tmp"]
        if not network:
            argv += ["--network", "none"]
        argv += [image, "sleep", "infinity"]
        result = await self._run(argv)
        if result.exit_code != 0:
            raise SandboxUnavailable(f"docker run failed: {result.stderr or result.stdout}")

    async def exec(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        if not self.name:
            raise SandboxUnavailable("sandbox is not started")
        workdir = f"/workspace/{cwd}" if cwd else "/workspace"
        argv = ["docker", "exec", "-w", workdir]
        for key, value in (env or {}).items():
            argv += ["-e", f"{key}={value}"]
        argv += [self.name, "sh", "-lc", cmd]
        return await self._run(argv, timeout=timeout)

    async def stop(self) -> None:
        if self.name:
            await self._run(["docker", "rm", "-f", self.name], check=False)
            self.name = None

    async def _run(
        self,
        argv: list[str],
        *,
        timeout: float | None = 300,
        check: bool = True,
    ) -> ExecResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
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


async def remove_containers(task_ids: Iterable[str]) -> int:
    """Force-remove containers labelled with the given task ids."""
    if not DockerSandbox.available():
        return 0
    removed = 0
    for task_id in task_ids:
        container_ids: list[str] = []
        # A task can leave both its executor container and its checker container.
        for label_id in (task_id, f"{task_id}-check"):
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=nox.task_id={label_id}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            container_ids.extend(
                line for line in stdout.decode().splitlines() if line.strip()
            )
        if not container_ids:
            # legacy names without the session prefix
            container_ids = [f"nox-{task_id}", f"nox-{task_id}-check"]
        remove = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            *container_ids,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await remove.wait() == 0:
            removed += 1
    return removed
