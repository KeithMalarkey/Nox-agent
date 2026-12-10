"""Structured submission tools: spec / verdict / plan."""

from __future__ import annotations

from ...models import Spec, TaskGraph
from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec


async def submit_spec(args: dict, ctx: ToolContext) -> ToolResult:
    try:
        spec = Spec.from_dict(args)
    except (KeyError, ValueError) as exc:
        return ToolResult(ok=False, error=f"invalid spec: {exc}")
    ctx.extra["spec"] = spec
    return ToolResult(ok=True, data={"spec": spec.to_dict()}, terminate=True)


async def submit_verdict(args: dict, ctx: ToolContext) -> ToolResult:
    checks = args.get("checks")
    if not isinstance(checks, list) or not checks:
        return ToolResult(ok=False, error="verdict.checks must be a non-empty list")
    for item in checks:
        if not isinstance(item, dict) or "id" not in item or "ok" not in item:
            return ToolResult(ok=False, error="each verdict check needs id and ok")
    spec = ctx.extra.get("spec")
    if isinstance(spec, dict):
        valid_ids = {
            str(check.get("id"))
            for check in spec.get("checks") or []
            if isinstance(check, dict) and check.get("id") is not None
        }
        unknown = [str(item.get("id")) for item in checks if str(item.get("id")) not in valid_ids]
        if unknown:
            return ToolResult(
                ok=False,
                error=f"verdict contains unknown check ids: {', '.join(unknown)}",
            )
    verdict = {
        "passed": all(bool(item["ok"]) for item in checks),
        "checks": checks,
        "summary": str(args.get("summary") or ""),
    }
    ctx.extra["verdict"] = verdict
    return ToolResult(ok=True, data=verdict, terminate=True)


async def submit_plan(args: dict, ctx: ToolContext) -> ToolResult:
    try:
        graph = TaskGraph.from_dict(args, max_depth=int(ctx.extra.get("max_depth", 3)))
        graph.prefix_node_ids()
    except (KeyError, ValueError) as exc:
        return ToolResult(ok=False, error=f"invalid plan: {exc}")
    ctx.extra["plan"] = graph
    return ToolResult(
        ok=True,
        data={"graph_id": graph.id, "nodes": len(graph.nodes), "root": graph.root},
        terminate=True,
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="submit_spec",
            description="Submit the final task specification: requirements, checks and image. Ends the run.",
            parameters={
                "type": "object",
                "properties": {
                    "requirements": {"type": "string"},
                    "checks": {"type": "array", "items": {"type": "object"}},
                    "image": {"type": "string"},
                    "network": {"type": "boolean"},
                    "expects_writes": {"type": "boolean"},
                },
                "required": ["requirements", "checks"],
                "additionalProperties": False,
            },
            category="submit",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        submit_spec,
    )
    registry.register(
        ToolSpec(
            name="submit_verdict",
            description="Submit per-check verification results. Ends the run.",
            parameters={
                "type": "object",
                "properties": {
                    "checks": {"type": "array", "items": {"type": "object"}},
                    "summary": {"type": "string"},
                },
                "required": ["checks"],
                "additionalProperties": False,
            },
            category="submit",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        submit_verdict,
    )
    registry.register(
        ToolSpec(
            name="submit_plan",
            description="Submit a task graph (DAG) for decomposition. Ends the run.",
            parameters={
                "type": "object",
                "properties": {
                    "root": {"type": "string"},
                    "nodes": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["nodes"],
                "additionalProperties": False,
            },
            category="submit",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        submit_plan,
    )
