"""Run one role agent with bus events, persistence and budget accounting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.loop import Agent, AgentResult
from ..agent.roles import PROMPTS
from ..events import Event, new_id
from ..models import Session, TaskNode
from ..sandbox.base import Sandbox
from ..tools.base import ToolContext
from ..tools.builtin import ROLE_TOOLS
from .deps import RuntimeDeps


async def run_role_agent(
    deps: RuntimeDeps,
    session: Session,
    role: str,
    prompt: str,
    *,
    workspace: Path,
    task: TaskNode | None = None,
    sandbox: Sandbox | None = None,
    extra: dict[str, Any] | None = None,
    agent_id: str | None = None,
    budget_remaining: int | None = None,
) -> tuple[AgentResult, ToolContext]:
    agent_id = agent_id or new_id(f"agent_{role}")
    task_id = task.id if task else None
    model = getattr(deps.models, role, deps.models.default) or deps.models.default

    if deps.repo is not None:
        await deps.repo.upsert_agent(
            agent_id=agent_id,
            session_id=session.id,
            task_id=task_id,
            role=role,
            model=model,
            status="running",
        )

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        await deps.bus.publish(
            Event(
                type=event_type,
                session_id=session.id,
                task_id=task_id,
                agent_id=agent_id,
                role=role,
                source=f"agent:{agent_id}",
                payload=payload,
            )
        )

    agent = Agent(
        agent_id=agent_id,
        role=role,
        session_id=session.id,
        llm=deps.llm_factory(role),
        registry=deps.registry,
        tool_names=ROLE_TOOLS[role],
        system_prompt=PROMPTS[role],
        model=model,
        task_id=task_id,
        options=deps.options,
        emit=emit,
    )

    merged_extra = dict(extra or {})
    if deps.judge is not None and "judge" not in merged_extra:
        merged_extra["judge"] = deps.judge

    ctx = ToolContext(
        session_id=session.id,
        agent_id=agent_id,
        role=role,
        workspace=workspace,
        task_id=task_id,
        sandbox=sandbox,
        permissions=deps.permissions,
        bus=deps.bus,
        repo=deps.repo,
        policy=deps.policy,
        extra=merged_extra,
    )

    remaining = max(0, session.budget_total - session.budget_used)
    if budget_remaining is not None:
        remaining = min(remaining, max(0, budget_remaining))
    deps.active_agents[agent_id] = agent
    try:
        result = await agent.run(prompt, ctx, budget_remaining=remaining)
    finally:
        deps.active_agents.pop(agent_id, None)

    session.budget_used += result.usage.total
    if deps.repo is not None:
        await deps.repo.add_session_usage(session.id, result.usage.total)
        await deps.repo.upsert_agent(
            agent_id=agent_id,
            session_id=session.id,
            task_id=task_id,
            role=role,
            model=model,
            status="idle",
        )

    await deps.bus.publish(
        Event(
            type="budget.consumed",
            session_id=session.id,
            task_id=task_id,
            agent_id=agent_id,
            payload={
                "tokens": result.usage.total,
                "used": session.budget_used,
                "total": session.budget_total,
            },
        )
    )
    if session.budget_used >= session.budget_total:
        await deps.bus.publish(
            Event(
                type="budget.exceeded",
                session_id=session.id,
                task_id=task_id,
                agent_id=agent_id,
                payload={"used": session.budget_used, "total": session.budget_total},
            )
        )
    return result, ctx
