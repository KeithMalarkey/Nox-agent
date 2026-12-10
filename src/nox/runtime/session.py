"""Session runner: decompose, schedule concurrently, replan, monitor."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from ..config import HooksConfig
from ..events import Event, new_id, now_ms
from ..models import (
    Session,
    SessionStatus,
    TaskGraph,
    TaskKind,
    TaskNode,
    TaskStatus,
    TaskTable,
)
from .decomposer import Decomposer, DecomposerError
from .deps import RuntimeDeps
from .global_scheduler import GlobalScheduler
from .monitor import Monitor
from .orchestrator import Orchestrator
from .ring import RingResult, RingRunner
from .scheduler import FairScheduler


class SessionRunner:
    def __init__(
        self,
        deps: RuntimeDeps,
        workspace: str | Path,
        *,
        user_id: str = "local",
        budget_total: int = 500_000,
        session_id: str | None = None,
        session: Session | None = None,
        close_session: bool = True,
        announce_session: bool = True,
        max_concurrent: int = 2,
        max_replans: int = 1,
        hooks: HooksConfig | None = None,
        enable_monitor: bool = True,
        scheduler: GlobalScheduler | None = None,
        tier: str = "normal",
    ) -> None:
        self.deps = deps
        self.workspace = Path(workspace)
        self.session = session or Session(
            id=session_id or new_id("ses"),
            user_id=user_id,
            workspace=str(self.workspace),
            tier=tier,
            budget_total=budget_total,
        )
        self.close_session = close_session
        self.announce_session = announce_session
        self.scheduler = scheduler
        self.tier = self.session.tier
        self.table = TaskTable(session_id=self.session.id)
        self.max_concurrent = max(1, max_concurrent)
        self.max_replans = max(0, max_replans)
        self.monitor = (
            Monitor(deps.bus, hooks or HooksConfig(), deps.repo) if enable_monitor else None
        )
        self.orchestrator = Orchestrator(deps) if enable_monitor else None
        self._monitor_sub = None
        self._tick_task: asyncio.Task[None] | None = None
        self._resumed: set[str] = set()

    async def start(self, goal: str, *, decompose: bool = True) -> Session:
        await self._start_monitoring()
        if self.deps.repo is not None:
            await self.deps.repo.upsert_session(self.session)
        if self.announce_session:
            await self._emit("session.created", goal=goal, user_id=self.session.user_id)

        try:
            if decompose:
                graph = await Decomposer(self.deps, self.session, self.workspace).decompose(goal)
            else:
                graph = self._single_graph(goal)

            self.table.graphs.append(graph)
            if self.deps.repo is not None:
                await self.deps.repo.upsert_graph(self.session.id, graph)
            await self._emit(
                "task.decomposed",
                graph_id=graph.id,
                nodes=len(graph.nodes),
                root=graph.root,
            )
            await self._run_ready()
        except DecomposerError as exc:
            await self._emit("session.failed", error=f"decomposition failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - session must close cleanly
            await self._emit("session.failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            await self._finalize()
        return self.session

    async def resume(self) -> Session:
        if self.deps.repo is None:
            raise RuntimeError("resume requires a repository")
        await self._start_monitoring()
        self.session.status = SessionStatus.RUNNING
        self.table = await self.deps.repo.load_task_table(self.session.id)

        await self.deps.repo.mark_actions_unknown(self.session.id)
        for node in self.table.all_nodes():
            if node.status is TaskStatus.INTERRUPTED or node.status.is_in_flight:
                node.status = TaskStatus.CREATED
                # Keep the spec and checkpoints; the ring can resume from them.
                self._resumed.add(node.id)
                await self._persist_node(node)

        for graph in self.table.graphs:
            for node in graph.nodes.values():
                if node.status is TaskStatus.BLOCKED and all(
                    graph.nodes[dep].status is TaskStatus.DONE
                    for dep in graph.edges.get(node.id, [])
                ):
                    node.status = TaskStatus.CREATED
                    await self._persist_node(node)

        await self._emit("session.resumed", tasks=len(self.table.all_nodes()))
        try:
            await self._run_ready()
        except Exception as exc:  # noqa: BLE001 - session must close cleanly
            await self._emit("session.failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            await self._finalize()
        return self.session

    async def _finalize(self) -> None:
        await self._stop_monitoring()
        self.session.updated_at = now_ms()
        if self.close_session:
            counts = self._counts()
            self.session.status = SessionStatus.CLOSED
            if self.deps.repo is not None:
                await self.deps.repo.upsert_session(self.session)
            await self._emit("session.closed", **counts)
        elif self.deps.repo is not None:
            await self.deps.repo.upsert_session(self.session)

    # ------------------------------------------------------------- concurrency
    async def _run_ready(self) -> None:
        scheduler = FairScheduler()
        scheduled: set[str] = set()
        pending: dict[asyncio.Task[Any], TaskNode] = {}
        critical = {
            graph.id: self._critical_path_lengths(graph) for graph in self.table.graphs
        }
        tier_weight = 2.0 if self.tier == "vip" else 1.0

        while True:
            for graph, node in self._ready_nodes():
                if node.id in scheduled:
                    continue
                path = critical.get(graph.id, {}).get(node.id, 1)
                weight = (
                    tier_weight
                    * (1.0 + max(0, node.priority) * 0.5)
                    * (1.0 + path * 0.25)
                )
                scheduler.push(
                    node.id,
                    weight=weight,
                    cost=1.0,
                    pinned=node.priority >= 100,
                )
                scheduled.add(node.id)

            while len(pending) < self.max_concurrent:
                key = scheduler.pop(time.monotonic())
                if key is None:
                    break
                node = self.table.get_node(key)
                graph = self.table.get_graph_of(key)
                if node is None or graph is None:
                    scheduled.discard(key)
                    continue
                task = asyncio.create_task(self._run_node(graph, node))
                pending[task] = node

            if not pending:
                if len(scheduler) == 0:
                    break
                eligible = scheduler.next_eligible_at()
                delay = max(0.05, (eligible or time.monotonic()) - time.monotonic())
                await asyncio.sleep(min(delay, 1.0))
                continue

            done, _ = await asyncio.wait(
                set(pending), return_when=asyncio.FIRST_COMPLETED
            )
            errors: list[BaseException] = []
            for task in done:
                node = pending.pop(task)
                scheduled.discard(node.id)
                try:
                    task.result()
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001 - re-raised below
                    errors.append(exc)
            if errors:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise errors[0]

        await self._mark_leftovers()

    @staticmethod
    def _critical_path_lengths(graph: TaskGraph) -> dict[str, int]:
        children: dict[str, list[str]] = {}
        for node_id, deps in graph.edges.items():
            for dep in deps:
                children.setdefault(dep, []).append(node_id)
        memo: dict[str, int] = {}

        def visit(node_id: str) -> int:
            if node_id in memo:
                return memo[node_id]
            downstream = children.get(node_id, [])
            memo[node_id] = 1 + max((visit(child) for child in downstream), default=0)
            return memo[node_id]

        for node_id in graph.nodes:
            visit(node_id)
        return memo

    def _ready_nodes(self) -> list[tuple[TaskGraph, TaskNode]]:
        ready: list[tuple[TaskGraph, TaskNode]] = []
        for graph in self.table.graphs:
            for node in graph.nodes.values():
                if node.status not in {TaskStatus.CREATED, TaskStatus.ASSIGNED}:
                    continue
                deps_done = all(
                    graph.nodes[dep].status is TaskStatus.DONE
                    for dep in graph.edges.get(node.id, [])
                )
                if deps_done:
                    ready.append((graph, node))
        return ready

    async def _run_node(self, graph: TaskGraph, node: TaskNode) -> None:
        if node.status not in {TaskStatus.CREATED, TaskStatus.ASSIGNED}:
            return
        if node.kind is TaskKind.COMPOSITE:
            await self._emit("task.composite_fallback", task_id=node.id, title=node.title)
        node.status = TaskStatus.ASSIGNED
        await self._persist_node(node)

        result = await self._run_ring(node)
        if result.passed:
            node.status = TaskStatus.DONE
            await self._persist_node(node)
            return

        if (
            not self._budget_exhausted()
            and "budget" not in result.reason.lower()
            and node.attempts.get("replan", 0) < self.max_replans
        ):
            node.attempts["replan"] = node.attempts.get("replan", 0) + 1
            await self._emit("replan.requested", task_id=node.id, reason=result.reason)
            replanned = await self._replan(node, result.reason)
            if replanned is not None:
                node.goal = replanned.goal or node.goal
                node.title = replanned.title or node.title
                node.priority = replanned.priority
                node.spec = None
                node.status = TaskStatus.CREATED
                await self._persist_node(node)
                await self._emit(
                    "replan.completed",
                    task_id=node.id,
                    goal=node.goal,
                    attempts=node.attempts,
                )
                return
            await self._emit("replan.rejected", task_id=node.id, reason="no single-leaf plan")

        node.status = TaskStatus.FAILED
        await self._persist_node(node)
        await self._block_downstream(graph, node.id)

    async def _replan(self, node: TaskNode, reason: str) -> TaskNode | None:
        try:
            graph = await Decomposer(self.deps, self.session, self.workspace).decompose(
                node.goal or node.title,
                feedback=f"The previous attempt failed: {reason}",
                require_single=True,
            )
        except Exception:  # noqa: BLE001 - replan failure just fails the task
            return None
        nodes = list(graph.nodes.values())
        if len(nodes) != 1:
            return None
        candidate = nodes[0]
        if candidate.kind is TaskKind.COMPOSITE:
            return None
        return candidate

    # ----------------------------------------------------------------- helpers
    def _budget_exhausted(self) -> bool:
        return self.session.budget_used >= self.session.budget_total

    async def _run_ring(self, node: TaskNode) -> RingResult:
        resume = node.id in self._resumed
        self._resumed.discard(node.id)
        ring = RingRunner(
            self.deps, self.session, self.workspace, node, resume=resume
        )
        if self.scheduler is None:
            return await ring.run(node.goal or node.title)
        async with self.scheduler.slot(self.tier):
            return await ring.run(node.goal or node.title)

    def _single_graph(self, goal: str) -> TaskGraph:
        graph = TaskGraph(id=new_id("graph"), root="")
        node = TaskNode(id=new_id("task"), graph_id=graph.id, title=goal[:80] or "task", goal=goal)
        graph.add_node(node)
        graph.root = node.id
        return graph

    async def _block_downstream(self, graph: TaskGraph, failed_id: str) -> None:
        blocked = {failed_id}
        changed = True
        while changed:
            changed = False
            for node_id, deps in graph.edges.items():
                node = graph.nodes[node_id]
                if node.status in {
                    TaskStatus.DONE,
                    TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                    TaskStatus.BLOCKED,
                }:
                    continue
                if any(dep in blocked for dep in deps):
                    node.status = TaskStatus.BLOCKED
                    blocked.add(node_id)
                    await self._persist_node(node)
                    changed = True

    async def _mark_leftovers(self) -> None:
        for node in self.table.all_nodes():
            if node.status in {
                TaskStatus.DONE,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
                TaskStatus.BLOCKED,
            }:
                continue
            node.status = TaskStatus.BLOCKED
            await self._persist_node(node)

    async def _persist_node(self, node: TaskNode) -> None:
        node.updated_at = now_ms()
        if self.deps.repo is not None:
            await self.deps.repo.upsert_task(self.session.id, node)

    async def _emit(self, event_type: str, **payload: Any) -> None:
        await self.deps.bus.publish(
            Event(type=event_type, session_id=self.session.id, payload=payload)
        )

    def _counts(self) -> dict[str, int]:
        nodes = self.table.all_nodes()
        return {
            "tasks": len(nodes),
            "done": sum(1 for n in nodes if n.status is TaskStatus.DONE),
            "failed": sum(1 for n in nodes if n.status is TaskStatus.FAILED),
            "blocked": sum(1 for n in nodes if n.status is TaskStatus.BLOCKED),
            "tokens": self.session.budget_used,
        }

    # --------------------------------------------------------------- monitoring
    async def _start_monitoring(self) -> None:
        if self.monitor is None:
            return
        self._monitor_sub = self.deps.bus.subscribe(self.monitor.on_event)
        self._tick_task = asyncio.create_task(self._tick_loop())

    async def _stop_monitoring(self) -> None:
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None
        if self._monitor_sub is not None:
            await self._monitor_sub.close()
            self._monitor_sub = None
        if self.orchestrator is not None:
            await self.orchestrator.close()
            self.orchestrator = None

    async def _tick_loop(self) -> None:
        assert self.monitor is not None
        try:
            while True:
                await asyncio.sleep(5)
                await self.monitor.tick()
        except asyncio.CancelledError:
            return
