"""Orchestrator: turn monitor alerts into concrete actions."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..events import Event
from .deps import RuntimeDeps

STEER_HOOKS = {"no_progress", "repeated_call", "error_streak"}

STEER_MESSAGES = {
    "no_progress": (
        "No progress detected. Stop analyzing and take a concrete action now: "
        "edit a file or run a command, then report what changed."
    ),
    "repeated_call": (
        "You are repeating the same tool call. Stop and try a different approach; "
        "re-read the task and the last error before acting."
    ),
    "error_streak": (
        "Several tool calls failed in a row. Re-read the errors, change strategy, "
        "and avoid repeating the same failing command."
    ),
}


class Orchestrator:
    def __init__(self, deps: RuntimeDeps, *, max_steers_per_agent: int = 2) -> None:
        self.deps = deps
        self.max_steers_per_agent = max_steers_per_agent
        self._steers: dict[str, int] = defaultdict(int)
        self._sub = deps.bus.subscribe(
            self.on_event,
            types=["monitor.alert", "budget.exceeded"],
        )

    async def on_event(self, event: Event) -> None:
        if event.type == "monitor.alert":
            await self._handle_alert(event)
        elif event.type == "budget.exceeded":
            await self._escalate(event, "session budget exhausted")

    async def _handle_alert(self, event: Event) -> None:
        hook = str(event.payload.get("hook") or "")
        agent = self.deps.active_agents.get(event.agent_id) if event.agent_id else None

        if hook in STEER_HOOKS:
            if agent is None:
                return
            if self._steers[event.agent_id] >= self.max_steers_per_agent:
                agent.abort()
                await self._emit(
                    event,
                    "orchestrator.cancelled",
                    {"hook": hook, "reason": "steer budget exhausted"},
                )
                return
            self._steers[event.agent_id] += 1
            agent.steer(STEER_MESSAGES[hook])
            await self._emit(
                event,
                "orchestrator.steered",
                {"hook": hook, "message": STEER_MESSAGES[hook]},
            )
            return

        if hook == "stall":
            if agent is not None:
                agent.abort()
            await self._emit(event, "orchestrator.cancelled", {"hook": hook, "reason": "stalled"})
            return

        if hook in {"budget_burn", "permission_pending", "agent_failed", "agent_aborted"}:
            await self._escalate(event, str(event.payload.get("detail") or hook))

    async def _escalate(self, event: Event, reason: str) -> None:
        await self._emit(event, "orchestrator.escalated", {"reason": reason})

    async def _emit(self, source: Event, event_type: str, payload: dict[str, Any]) -> None:
        await self.deps.bus.publish(
            Event(
                type=event_type,
                session_id=source.session_id,
                task_id=source.task_id,
                agent_id=source.agent_id,
                payload=payload,
            )
        )

    async def close(self) -> None:
        await self._sub.close()
