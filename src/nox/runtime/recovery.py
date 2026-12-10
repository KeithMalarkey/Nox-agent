"""Crash recovery: rebuild state and mark in-flight work as interrupted."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..events import Event, EventBus, now_ms
from ..models import SessionStatus, TaskStatus
from ..storage.repo import Repo


@dataclass(slots=True)
class RecoveryReport:
    sessions: list[str] = field(default_factory=list)
    interrupted_tasks: int = 0
    lost_agents: int = 0
    removed_containers: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions,
            "interrupted_tasks": self.interrupted_tasks,
            "lost_agents": self.lost_agents,
            "removed_containers": self.removed_containers,
        }


async def recover(
    repo: Repo,
    *,
    bus: EventBus | None = None,
    cleanup_containers: Callable[[str], Awaitable[int]] | None = None,
) -> RecoveryReport:
    report = RecoveryReport()
    sessions = await repo.list_sessions_by_status(SessionStatus.RUNNING)
    await repo.expire_budget_reservations()
    for session in sessions:
        report.sessions.append(session.id)
        await repo.set_session_status(session.id, SessionStatus.RECOVERING)

        tasks = await repo.list_tasks(session.id)
        for task in tasks:
            if task.status.is_in_flight:
                await repo.set_task_status(task.id, TaskStatus.INTERRUPTED)
                report.interrupted_tasks += 1

        report.lost_agents += await repo.mark_agents_lost(session.id)
        await repo.mark_actions_unknown(session.id)
        if cleanup_containers is not None:
            report.removed_containers += await cleanup_containers(session.id)

        await repo.set_session_status(session.id, SessionStatus.RUNNING)
        if bus is not None:
            await bus.publish(
                Event(
                    type="system.recovered",
                    session_id=session.id,
                    ts=now_ms(),
                    payload=report.to_dict(),
                )
            )
    return report
