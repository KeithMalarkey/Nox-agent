"""Run one role agent with bus events, persistence and budget accounting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.loop import Agent, AgentResult
from ..agent.messages import AgentMessage
from ..agent.roles import PROMPTS
from ..events import Event, new_id
from ..llm.base import ToolCall
from ..models import Session, TaskNode
from ..sandbox.base import Sandbox
from ..tools.base import ToolContext
from ..tools.builtin import ROLE_TOOLS
from .deps import RuntimeDeps


def serialize_messages(messages: list[AgentMessage]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        out.append(
            {
                "role": message.role,
                "content": message.content,
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                    for call in message.tool_calls
                ],
                "tool_call_id": message.tool_call_id,
                "name": message.name,
                "meta": message.meta,
            }
        )
    return out


def deserialize_messages(data: list[dict[str, Any]]) -> list[AgentMessage]:
    messages: list[AgentMessage] = []
    for item in data:
        messages.append(
            AgentMessage(
                role=str(item.get("role") or "user"),
                content=str(item.get("content") or ""),
                tool_calls=[
                    ToolCall(
                        id=str(call.get("id") or ""),
                        name=str(call.get("name") or ""),
                        arguments=call.get("arguments") or {},
                    )
                    for call in item.get("tool_calls") or []
                ],
                tool_call_id=item.get("tool_call_id"),
                name=item.get("name"),
                meta=item.get("meta") or {},
            )
        )
    # A checkpoint can be written after the assistant emitted tool calls but
    # before the results were appended. Drop that trailing incomplete turn so the
    # provider does not receive a dangling tool call on resume.
    if messages and messages[-1].role == "assistant" and messages[-1].tool_calls:
        messages.pop()
    return messages


class RepoActionJournal:
    def __init__(
        self,
        repo: Any,
        *,
        session_id: str,
        task_id: str | None,
        agent_id: str,
    ) -> None:
        self.repo = repo
        self.session_id = session_id
        self.task_id = task_id
        self.agent_id = agent_id

    async def start(
        self, action_id: str, tool: str, args: dict[str, Any]
    ) -> dict | None:
        return await self.repo.start_action(
            action_id=action_id,
            session_id=self.session_id,
            task_id=self.task_id,
            agent_id=self.agent_id,
            tool=tool,
            args=args,
        )

    async def finish(self, action_id: str, result: dict[str, Any], *, ok: bool) -> None:
        await self.repo.finish_action(action_id, result, ok=ok)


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
    resume: bool = False,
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

    repo = deps.repo
    initial_messages: list[AgentMessage] | None = None
    action_journal: RepoActionJournal | None = None
    checkpoint = None
    if repo is not None and task_id:
        action_journal = RepoActionJournal(
            repo,
            session_id=session.id,
            task_id=task_id,
            agent_id=agent_id,
        )

        async def checkpoint_cb(messages: list[AgentMessage], turn: int) -> None:
            await repo.save_checkpoint(
                session_id=session.id,
                task_id=task_id,
                agent_id=agent_id,
                role=role,
                turn=turn,
                payload={"messages": serialize_messages(messages)},
            )

        checkpoint = checkpoint_cb
        if resume:
            checkpoint_row = await repo.latest_checkpoint(task_id, role)
            if checkpoint_row is not None:
                initial_messages = deserialize_messages(
                    checkpoint_row["payload"].get("messages") or []
                )

    budget_gate = None
    if deps.budget is not None and task_id:
        limits = {
            f"session:{session.id}": session.budget_total,
            f"task:{task_id}": deps.task_token_budget,
        }
        if deps.repo is not None:
            # Seed accounts from persisted usage so a restart cannot spend the
            # same session budget twice.
            await deps.repo.ensure_budget_account(
                f"session:{session.id}", session.budget_total, session.budget_used
            )
            await deps.repo.ensure_budget_account(
                f"task:{task_id}",
                deps.task_token_budget,
                task.budget_used if task is not None else 0,
            )
            user = await deps.repo.get_user(session.user_id)
            if user is not None:
                user_scope = f"user:{session.user_id}"
                limits[user_scope] = int(user["quota_tokens"])
                await deps.repo.ensure_budget_account(
                    user_scope,
                    int(user["quota_tokens"]),
                    await deps.repo.user_usage(session.user_id),
                )
        budget_gate = deps.budget.gate(
            session_id=session.id,
            task_id=task_id,
            agent_id=agent_id,
            limits=limits,
            rate_limiter=deps.rate_limiter,
            ttl_ms=getattr(deps, "budget_ttl_ms", 600_000),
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
        budget_gate=budget_gate,
        action_journal=action_journal,
        checkpoint=checkpoint,
        initial_messages=initial_messages,
        resume=resume,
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
    if task is not None:
        task.budget_used += result.usage.total
    if session.budget_used >= session.budget_total:
        # Stop other in-flight roles in this session as soon as the budget is
        # exhausted; they will observe the abort at their next streamed event.
        for active in list(deps.active_agents.values()):
            active.abort()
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
