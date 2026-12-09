"""Core domain models: sessions, tasks, task graphs, specs, checks, artifacts."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePosixPath
from typing import Any

from .events import new_id, now_ms


def _is_workspace_relative(path: str) -> bool:
    normalized = path.replace("\\", "/")
    if normalized.startswith("/"):
        return False
    if len(normalized) >= 2 and normalized[1] == ":":
        return False
    return ".." not in PurePosixPath(normalized).parts


class SessionStatus(str, Enum):
    RUNNING = "running"
    CLOSED = "closed"
    RECOVERING = "recovering"


class TaskStatus(str, Enum):
    CREATED = "created"
    DECOMPOSED = "decomposed"
    ASSIGNED = "assigned"
    SPEC_WRITING = "spec_writing"
    SPEC_READY = "spec_ready"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    PASSED = "passed"
    DONE = "done"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"

    @property
    def is_terminal(self) -> bool:
        return self in {
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }

    @property
    def is_in_flight(self) -> bool:
        return self in {
            TaskStatus.ASSIGNED,
            TaskStatus.SPEC_WRITING,
            TaskStatus.SPEC_READY,
            TaskStatus.EXECUTING,
            TaskStatus.VERIFYING,
        }


class TaskKind(str, Enum):
    LEAF = "leaf"
    COMPOSITE = "composite"


class CheckKind(str, Enum):
    SHELL = "shell"
    FILE_EXISTS = "file_exists"
    FILE_CONTAINS = "file_contains"
    JSON_SCHEMA = "json_schema"
    REGEX = "regex"
    JUDGE = "judge"


@dataclass(slots=True)
class Check:
    id: str
    kind: CheckKind
    cmd: str | None = None
    path: str | None = None
    pattern: str | None = None
    expect: dict[str, Any] = field(default_factory=dict)
    prompt: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "cmd": self.cmd,
            "path": self.path,
            "pattern": self.pattern,
            "expect": self.expect,
            "prompt": self.prompt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Check:
        kind = CheckKind(data["kind"])
        if "id" not in data:
            raise ValueError("check.id is required")
        check = cls(
            id=data["id"],
            kind=kind,
            cmd=data.get("cmd"),
            path=data.get("path"),
            pattern=data.get("pattern"),
            expect=data.get("expect") or {},
            prompt=data.get("prompt"),
        )
        check.validate()
        return check

    def validate(self) -> None:
        prefix = f"check {self.id}"
        if self.kind is CheckKind.SHELL:
            if not self.cmd or not self.cmd.strip():
                raise ValueError(f"{prefix}: shell requires a non-empty cmd")
        elif self.kind is CheckKind.FILE_EXISTS:
            if not self.path:
                raise ValueError(f"{prefix}: file_exists requires path")
        elif self.kind in {CheckKind.FILE_CONTAINS, CheckKind.REGEX}:
            if not self.path:
                raise ValueError(f"{prefix}: {self.kind.value} requires path")
            if not self.pattern:
                raise ValueError(f"{prefix}: {self.kind.value} requires pattern")
        elif self.kind is CheckKind.JSON_SCHEMA:
            if not self.path:
                raise ValueError(f"{prefix}: json_schema requires path")
            if not isinstance(self.expect.get("schema"), dict):
                raise ValueError(f"{prefix}: json_schema requires expect.schema")
        elif (
            self.kind is CheckKind.JUDGE
            and not self.prompt
            and not self.expect.get("prompt")
        ):
            raise ValueError(f"{prefix}: judge requires prompt")
        if self.path and not _is_workspace_relative(self.path):
            raise ValueError(
                f"{prefix}: path must be workspace-relative, got {self.path!r}"
            )


@dataclass(slots=True)
class Spec:
    requirements: str
    checks: list[Check] = field(default_factory=list)
    image: str | None = None
    network: bool = False
    expects_writes: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirements": self.requirements,
            "checks": [c.to_dict() for c in self.checks],
            "image": self.image,
            "network": self.network,
            "expects_writes": self.expects_writes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Spec:
        requirements = data.get("requirements")
        if not isinstance(requirements, str) or not requirements.strip():
            raise ValueError("spec.requirements must be a non-empty string")
        checks = [Check.from_dict(c) for c in data.get("checks") or []]
        if not checks:
            raise ValueError("spec.checks must contain at least one check")
        ids = [c.id for c in checks]
        if len(ids) != len(set(ids)):
            raise ValueError("spec.checks ids must be unique")
        return cls(
            requirements=requirements,
            checks=checks,
            image=data.get("image"),
            network=bool(data.get("network", False)),
            expects_writes=bool(data.get("expects_writes", True)),
        )


@dataclass(slots=True)
class Artifact:
    path: str
    sha256: str
    kind: str = "file"
    size: int | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "kind": self.kind,
            "size": self.size,
            "note": self.note,
        }


@dataclass(slots=True)
class TaskNode:
    id: str
    graph_id: str
    title: str
    goal: str = ""
    parent_id: str | None = None
    kind: TaskKind = TaskKind.LEAF
    status: TaskStatus = TaskStatus.CREATED
    priority: int = 0
    depth: int = 0
    image: str | None = None
    spec: Spec | None = None
    role_agents: dict[str, str] = field(default_factory=dict)
    container_id: str | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    budget_used: int = 0
    created_at: int = field(default_factory=now_ms)
    updated_at: int = field(default_factory=now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "graph_id": self.graph_id,
            "title": self.title,
            "goal": self.goal,
            "parent_id": self.parent_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "priority": self.priority,
            "depth": self.depth,
            "image": self.image,
            "spec": self.spec.to_dict() if self.spec else None,
            "role_agents": self.role_agents,
            "container_id": self.container_id,
            "attempts": self.attempts,
            "budget_used": self.budget_used,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class TaskGraph:
    id: str
    root: str
    nodes: dict[str, TaskNode] = field(default_factory=dict)
    edges: dict[str, list[str]] = field(default_factory=dict)

    def add_node(self, node: TaskNode, deps: Iterable[str] | None = None) -> None:
        if node.id in self.nodes:
            raise ValueError(f"duplicate node id: {node.id}")
        self.nodes[node.id] = node
        self.edges[node.id] = list(deps or [])

    def validate(self, max_depth: int = 3) -> None:
        if self.root not in self.nodes:
            raise ValueError("graph.root must exist in nodes")
        for node_id, deps in self.edges.items():
            if node_id not in self.nodes:
                raise ValueError(f"edge source missing: {node_id}")
            for dep in deps:
                if dep not in self.nodes:
                    raise ValueError(f"dependency missing: {dep}")
                if dep == node_id:
                    raise ValueError(f"node depends on itself: {node_id}")
            if self.nodes[node_id].depth > max_depth:
                raise ValueError(f"node {node_id} exceeds max depth {max_depth}")
        # cycle detection (DFS colors)
        color: dict[str, int] = {n: 0 for n in self.nodes}

        def visit(n: str) -> None:
            if color[n] == 1:
                raise ValueError(f"cycle detected at {n}")
            if color[n] == 2:
                return
            color[n] = 1
            for dep in self.edges.get(n, []):
                visit(dep)
            color[n] = 2

        for node_id in self.nodes:
            visit(node_id)

    def ready_nodes(self) -> list[TaskNode]:
        ready: list[TaskNode] = []
        for node in self.nodes.values():
            if node.kind is not TaskKind.LEAF:
                continue
            if node.status not in {TaskStatus.ASSIGNED, TaskStatus.CREATED}:
                continue
            deps = self.edges.get(node.id, [])
            if all(self.nodes[d].status is TaskStatus.DONE for d in deps):
                ready.append(node)
        return ready

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "root": self.root,
            "nodes": [n.to_dict() for n in self.nodes.values()],
            "edges": self.edges,
        }

    def prefix_node_ids(self, separator: str = ":") -> None:
        """Make node ids globally unique by prefixing them with the graph id.

        Task ids are only unique inside a plan; the database uses a global primary
        key for tasks, so two plans that both contain "readme" would collide.
        """
        mapping = {old: f"{self.id}{separator}{old}" for old in self.nodes}
        new_nodes: dict[str, TaskNode] = {}
        for old_id, node in self.nodes.items():
            node.id = mapping[old_id]
            node.graph_id = self.id
            new_nodes[node.id] = node
        self.nodes = new_nodes
        self.edges = {
            mapping[node_id]: [mapping[dep] for dep in deps]
            for node_id, deps in self.edges.items()
        }
        self.root = mapping.get(self.root, self.root)

    @classmethod
    def from_dict(cls, data: dict[str, Any], max_depth: int = 3) -> TaskGraph:
        graph_id = data.get("id") or new_id("graph")
        nodes_data = data.get("nodes") or []
        if not nodes_data:
            raise ValueError("plan.nodes must not be empty")
        ids = [n.get("id") for n in nodes_data]
        if any(not i for i in ids):
            raise ValueError("every node needs an id")
        if len(ids) != len(set(ids)):
            raise ValueError("node ids must be unique")
        root = data.get("root")
        if root not in ids:
            root = ids[0]
        graph = cls(id=graph_id, root=root)
        for item in nodes_data:
            node = TaskNode(
                id=item["id"],
                graph_id=graph_id,
                title=item.get("title") or item["id"],
                goal=item.get("goal") or "",
                kind=TaskKind(item.get("kind", "leaf")),
                priority=int(item.get("priority", 0)),
                depth=int(item.get("depth", 0)),
                image=item.get("image"),
            )
            graph.add_node(node, item.get("deps") or [])
        graph.validate(max_depth=max_depth)
        return graph


@dataclass(slots=True)
class TaskTable:
    session_id: str
    graphs: list[TaskGraph] = field(default_factory=list)

    def all_nodes(self) -> list[TaskNode]:
        return [n for g in self.graphs for n in g.nodes.values()]

    def get_node(self, node_id: str) -> TaskNode | None:
        for graph in self.graphs:
            if node_id in graph.nodes:
                return graph.nodes[node_id]
        return None

    def get_graph_of(self, node_id: str) -> TaskGraph | None:
        for graph in self.graphs:
            if node_id in graph.nodes:
                return graph
        return None


@dataclass(slots=True)
class Session:
    id: str
    user_id: str
    workspace: str
    tier: str = "normal"
    status: SessionStatus = SessionStatus.RUNNING
    budget_total: int = 500_000
    budget_used: int = 0
    archived: bool = False
    archive_path: str | None = None
    created_at: int = field(default_factory=now_ms)
    updated_at: int = field(default_factory=now_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "workspace": self.workspace,
            "tier": self.tier,
            "status": self.status.value,
            "budget_total": self.budget_total,
            "budget_used": self.budget_used,
            "archived": self.archived,
            "archive_path": self.archive_path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
