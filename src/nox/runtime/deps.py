"""Shared runtime dependencies."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..agent.loop import AgentOptions
from ..config import ModelsConfig
from ..events import EventBus
from ..guardrails.policy import PolicyEngine
from ..llm.base import LLMClient
from ..models import Spec, TaskNode
from ..sandbox.base import Sandbox
from ..storage.repo import Repo
from ..tools.base import AllowAllPermissions, PermissionBroker
from ..tools.registry import ToolRegistry
from .budget import BudgetLedger, TokenBucket


@dataclass(slots=True)
class RuntimeDeps:
    bus: EventBus
    registry: ToolRegistry
    llm_factory: Callable[[str], LLMClient]
    models: ModelsConfig = field(default_factory=ModelsConfig)
    repo: Repo | None = None
    permissions: PermissionBroker = field(default_factory=AllowAllPermissions)
    budget: BudgetLedger | None = None
    rate_limiter: TokenBucket | None = None
    budget_ttl_ms: int = 600_000
    sandbox_factory: Callable[[str, TaskNode, Spec | None], Sandbox] | None = None
    # Separate, short-lived sandbox used to execute deterministic checks. It must
    # not be the same container the executor used.
    checker_sandbox_factory: Callable[[str, TaskNode, Spec | None], Sandbox] | None = None
    snapshot_checker_workspace: bool = True
    options: AgentOptions = field(default_factory=AgentOptions)
    max_executor_retries: int = 3
    max_spec_retries: int = 2
    max_depth: int = 3
    default_image: str = "python:3.12-slim"
    task_token_budget: int = 90_000
    judge: Callable[[str, dict[str, Any]], Any] | None = None
    policy: PolicyEngine | None = None
    active_agents: dict[str, Any] = field(default_factory=dict)
