"""Decomposer: turn a goal into a validated task graph."""

from __future__ import annotations

from pathlib import Path

from ..events import Event
from ..models import Session, TaskGraph
from .agent_runner import run_role_agent
from .deps import RuntimeDeps


class DecomposerError(RuntimeError):
    pass


class Decomposer:
    def __init__(self, deps: RuntimeDeps, session: Session, workspace: Path) -> None:
        self.deps = deps
        self.session = session
        self.workspace = Path(workspace)

    async def decompose(
        self,
        goal: str,
        *,
        feedback: str | None = None,
        require_single: bool = False,
    ) -> TaskGraph:
        await self.deps.bus.publish(
            Event(
                type="supervisor.plan_requested",
                session_id=self.session.id,
                payload={"goal": goal, "replan": require_single},
            )
        )
        prompt = (
            "Decompose the following goal into a task graph.\n\n"
            f"Goal:\n{goal}\n\n"
            f"Workspace (host): {self.workspace}\n"
            f"Container workspace: /workspace\n"
            f"Maximum depth: {self.deps.max_depth}\n"
            "Refer to files with workspace-relative paths only.\n"
            "Call submit_plan with nodes and dependencies."
        )
        if feedback:
            prompt += f"\nFeedback from the previous attempt:\n{feedback}\n"
        if require_single:
            prompt += (
                "\nThis is a re-plan of a failed task. Return exactly one leaf node "
                "with a refined, actionable goal.\n"
            )
        result, ctx = await run_role_agent(
            self.deps,
            self.session,
            "decomposer",
            prompt,
            workspace=self.workspace,
            extra={"max_depth": self.deps.max_depth},
        )
        plan = ctx.extra.get("plan")
        if result.stop_reason == "budget":
            raise DecomposerError("budget exhausted during decomposition")
        if plan is None:
            await self.deps.bus.publish(
                Event(
                    type="supervisor.plan_rejected",
                    session_id=self.session.id,
                    payload={"reason": "decomposer did not call submit_plan"},
                )
            )
            raise DecomposerError("decomposer did not call submit_plan")
        await self.deps.bus.publish(
            Event(
                type="supervisor.plan_proposed",
                session_id=self.session.id,
                payload={"graph": plan.to_dict()},
            )
        )
        return plan
