"""Interaction tools: ask the user, message another agent, update task status."""

from __future__ import annotations

from ...events import Event
from ...models import TaskStatus
from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec


async def ask_user(args: dict, ctx: ToolContext) -> ToolResult:
    asker = ctx.extra.get("ask_user")
    if not callable(asker):
        return ToolResult(ok=False, error="ask_user is not available in this environment")
    answer = await asker(args["question"], args.get("options") or [])
    return ToolResult(ok=True, data={"answer": answer})


async def agent_message(args: dict, ctx: ToolContext) -> ToolResult:
    if ctx.bus is None:
        return ToolResult(ok=False, error="message bus is not available")
    event = Event(
        type="message.sent",
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        agent_id=ctx.agent_id,
        target=args["to"],
        payload={"text": args["text"], "from": ctx.agent_id, "role": ctx.role},
    )
    await ctx.bus.publish(event)
    return ToolResult(ok=True, data={"event_id": event.event_id})


async def task_update(args: dict, ctx: ToolContext) -> ToolResult:
    if ctx.role != "supervisor":
        return ToolResult(ok=False, error="task.update is restricted to supervisors")
    if ctx.repo is None:
        return ToolResult(ok=False, error="repository is not available")
    try:
        status = TaskStatus(args["status"])
    except ValueError:
        return ToolResult(ok=False, error=f"unknown status: {args['status']}")
    await ctx.repo.set_task_status(args["task_id"], status)
    return ToolResult(ok=True, data={"task_id": args["task_id"], "status": status.value})


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="ask_user",
            description="Ask the user a question and wait for the answer.",
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
            category="interaction",
            dangerous=True,
            parallel_safe=False,
            execution_mode="sequential",
        ),
        ask_user,
    )
    registry.register(
        ToolSpec(
            name="agent.message",
            description="Send a message to another agent on the event bus.",
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Target agent id"},
                    "text": {"type": "string"},
                },
                "required": ["to", "text"],
                "additionalProperties": False,
            },
            category="agent",
            parallel_safe=True,
        ),
        agent_message,
    )
    registry.register(
        ToolSpec(
            name="task.update",
            description="Update a task status (supervisor only).",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "status": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["task_id", "status"],
                "additionalProperties": False,
            },
            category="agent",
            dangerous=True,
            parallel_safe=False,
            execution_mode="sequential",
        ),
        task_update,
    )
