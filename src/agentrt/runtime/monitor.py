"""Monitor: event-stream state machine + hooks. No LLM calls."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..config import HooksConfig
from ..events import Event, EventBus, now_ms


@dataclass(slots=True)
class AgentState:
    agent_id: str
    session_id: str
    task_id: str | None = None
    status: str = "idle"
    last_event_ts: int = field(default_factory=now_ms)
    turns: int = 0
    turns_without_progress: int = 0
    consecutive_errors: int = 0
    calls: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    pending_messages: dict[str, int] = field(default_factory=dict)


class Monitor:
    def __init__(
        self,
        bus: EventBus,
        hooks: HooksConfig | None = None,
        repo: Any | None = None,
    ) -> None:
        self.bus = bus
        self.hooks = hooks or HooksConfig()
        self.repo = repo
        self.states: dict[str, AgentState] = {}
        self._cooldowns: dict[tuple[str, str], int] = {}

    async def on_event(self, event: Event) -> None:
        if not event.agent_id:
            return
        state = self.states.get(event.agent_id)
        if state is None:
            state = AgentState(
                agent_id=event.agent_id,
                session_id=event.session_id,
                task_id=event.task_id,
            )
            self.states[event.agent_id] = state
        state.last_event_ts = event.ts
        if event.task_id:
            state.task_id = event.task_id

        handler = getattr(self, f"_on_{event.type.replace('.', '_')}", None)
        if handler is not None:
            await handler(state, event)
        else:
            if state.status == "stalled":
                state.status = "running"

    # ------------------------------------------------------------- state hooks
    async def _on_agent_started(self, state: AgentState, event: Event) -> None:
        state.status = "running"

    async def _on_agent_turn_started(self, state: AgentState, event: Event) -> None:
        state.status = "running"
        state.turns += 1
        state.turns_without_progress += 1
        if state.turns_without_progress >= self.hooks.no_progress_turns:
            await self._alert(
                state,
                "no_progress",
                "warn",
                f"{state.turns_without_progress} turns without a workspace change",
                suggest="steer the agent with a concrete next step",
            )

    async def _on_tool_requested(self, state: AgentState, event: Event) -> None:
        state.status = "waiting_tool"
        signature = f"{event.payload.get('tool')}:{json.dumps(event.payload.get('args'), sort_keys=True, ensure_ascii=False)}"
        state.calls.append(signature)
        threshold = self.hooks.repeated_call_count
        if len(state.calls) >= threshold and len(set(list(state.calls)[-threshold:])) == 1:
            await self._alert(
                state,
                "repeated_call",
                "critical",
                f"same tool call repeated {threshold} times: {signature[:200]}",
                suggest="cancel and reassign, or steer a different approach",
            )

    async def _on_tool_completed(self, state: AgentState, event: Event) -> None:
        state.status = "running"
        tool = str(event.payload.get("tool") or "")
        if event.payload.get("ok"):
            state.consecutive_errors = 0
            if tool.startswith(("fs.write", "fs.edit")):
                state.turns_without_progress = 0
        else:
            state.consecutive_errors += 1
            if state.consecutive_errors >= self.hooks.error_streak_count:
                await self._alert(
                    state,
                    "error_streak",
                    "warn",
                    f"{state.consecutive_errors} consecutive tool errors; last: {event.payload.get('error')}",
                    suggest="steer a different approach or return to spec",
                )

    async def _on_permission_requested(self, state: AgentState, event: Event) -> None:
        state.status = "waiting_permission"

    async def _on_agent_message_delta(self, state: AgentState, event: Event) -> None:
        if state.status != "waiting_tool":
            state.status = "running"

    async def _on_agent_completed(self, state: AgentState, event: Event) -> None:
        state.status = "completed"

    async def _on_agent_failed(self, state: AgentState, event: Event) -> None:
        state.status = "failed"
        await self._alert(
            state,
            "agent_failed",
            "critical",
            str(event.payload.get("error") or event.payload.get("reason") or "agent failed"),
            suggest="inspect failure, then reassign or replan",
        )

    async def _on_agent_aborted(self, state: AgentState, event: Event) -> None:
        state.status = "aborted"
        await self._alert(
            state,
            "agent_aborted",
            "critical",
            "agent run aborted",
            suggest="cancel task and reassign",
        )

    async def _on_message_sent(self, state: AgentState, event: Event) -> None:
        state.pending_messages[event.event_id] = event.ts

    async def _on_message_delivered(self, state: AgentState, event: Event) -> None:
        state.pending_messages.pop(event.correlation_id or "", None)

    async def _on_message_replied(self, state: AgentState, event: Event) -> None:
        state.pending_messages.pop(event.correlation_id or "", None)

    async def _on_budget_exceeded(self, state: AgentState, event: Event) -> None:
        await self._alert(
            state,
            "budget_burn",
            "critical",
            "session budget exhausted",
            suggest="pause low-priority tasks and escalate",
        )

    # ------------------------------------------------------------------- ticks
    async def tick(self, now: int | None = None) -> None:
        now = now or now_ms()
        stall_ms = self.hooks.stall_seconds * 1000
        blocked_ms = self.hooks.message_blocked_seconds * 1000
        for state in self.states.values():
            if (
                state.status in {"running", "waiting_tool", "waiting_permission"}
                and now - state.last_event_ts >= stall_ms
            ):
                state.status = "stalled"
                await self._alert(
                        state,
                        "stall",
                        "warn",
                        f"no events for {self.hooks.stall_seconds}s",
                        suggest="check the container, then kill and reassign if needed",
                    )
            for event_id, sent_at in list(state.pending_messages.items()):
                if now - sent_at >= blocked_ms:
                    state.pending_messages.pop(event_id, None)
                    await self._alert(
                        state,
                        "message_blocked",
                        "warn",
                        f"message {event_id} not delivered within {self.hooks.message_blocked_seconds}s",
                        suggest="inspect the target agent and message routing",
                    )

    # ------------------------------------------------------------------ alerts
    def _cooldown_ok(self, hook: str, agent_id: str, now: int) -> bool:
        key = (hook, agent_id)
        last = self._cooldowns.get(key, 0)
        if now - last < 60_000:
            return False
        self._cooldowns[key] = now
        return True

    async def _alert(
        self,
        state: AgentState,
        hook: str,
        level: str,
        detail: str,
        *,
        suggest: str | None = None,
    ) -> None:
        now = now_ms()
        if not self._cooldown_ok(hook, state.agent_id, now):
            return
        payload = {
            "hook": hook,
            "level": level,
            "detail": detail,
            "suggest": suggest,
        }
        await self.bus.publish(
            Event(
                type="monitor.alert",
                session_id=state.session_id,
                task_id=state.task_id,
                agent_id=state.agent_id,
                payload=payload,
            )
        )
        if self.repo is not None:
            await self.repo.add_alert(
                session_id=state.session_id,
                task_id=state.task_id,
                agent_id=state.agent_id,
                hook=hook,
                level=level,
                payload=payload,
            )
