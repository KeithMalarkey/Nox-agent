"""Built-in tools and per-role toolsets."""

from __future__ import annotations

from ..registry import ToolRegistry
from . import asserts, fs, interact, shell, submit, web

ROLE_TOOLS: dict[str, list[str]] = {
    "decomposer": ["fs.read", "fs.list", "fs.glob", "fs.grep", "submit_plan", "ask_user"],
    "specs": ["fs.read", "fs.list", "fs.glob", "fs.grep", "submit_spec", "ask_user"],
    "executor": ["fs.read", "fs.write", "fs.edit", "fs.list", "fs.glob", "fs.grep", "shell", "web.fetch"],
    # Deterministic checks are executed by the runtime. The verifier is
    # intentionally read-only so it cannot mutate the workspace after checks run.
    "verifier": ["fs.read", "fs.list", "fs.glob", "fs.grep", "submit_verdict"],
    "supervisor": ["task.update", "ask_user", "agent.message"],
}


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for module in (fs, shell, web, asserts, submit, interact):
        module.register(registry)
    return registry


__all__ = ["ROLE_TOOLS", "build_registry"]
