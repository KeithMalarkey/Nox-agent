"""Tool registry: descriptions, validation, execution."""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .base import ToolContext, ToolResult

Handler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult | dict[str, Any] | str]]

_PROVIDER_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


def sanitize_tool_name(name: str) -> str:
    """OpenAI/DeepSeek require tool names to match ^[a-zA-Z0-9_-]+$."""
    return _PROVIDER_NAME_RE.sub("_", name)

_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def validate_arguments(schema: dict[str, Any], args: Any) -> str | None:
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    for required in schema.get("required") or []:
        if required not in args:
            return f"missing required argument: {required}"
    props: dict[str, Any] = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        extra = sorted(set(args) - set(props))
        if extra:
            return f"unexpected arguments: {', '.join(extra)}"
    for key, value in args.items():
        spec = props.get(key)
        if not spec:
            continue
        expected = spec.get("type")
        if expected == "integer" and isinstance(value, bool):
            return f"argument {key} must be an integer"
        py_type = _TYPE_MAP.get(expected or "")
        if py_type is not None and not isinstance(value, py_type):
            return f"argument {key} must be {expected}"
    return None


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    category: str = "general"
    dangerous: bool = False
    parallel_safe: bool = True
    execution_mode: str = "parallel"

    def schema(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[ToolSpec, Handler]] = {}

    def register(self, spec: ToolSpec, handler: Handler) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = (spec, handler)

    def get_spec(self, name: str) -> ToolSpec | None:
        entry = self._tools.get(name)
        return entry[0] if entry else None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self, names: Iterable[str] | None = None) -> list[dict[str, Any]]:
        if names is None:
            return [spec.schema() for spec, _ in self._tools.values()]
        out: list[dict[str, Any]] = []
        for name in names:
            entry = self._tools.get(name)
            if entry:
                out.append(entry[0].schema())
        return out

    def provider_schemas(
        self, names: Iterable[str] | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Return provider-safe schemas plus a safe-name -> internal-name map."""
        selected = (
            [spec for spec, _ in self._tools.values()]
            if names is None
            else [self._tools[name][0] for name in names if name in self._tools]
        )
        tools: list[dict[str, Any]] = []
        mapping: dict[str, str] = {}
        for spec in selected:
            safe = sanitize_tool_name(spec.name)
            if safe in mapping and mapping[safe] != spec.name:
                safe = f"{safe}_{len(mapping)}"
            mapping[safe] = spec.name
            schema = spec.schema()
            schema["name"] = safe
            tools.append(schema)
        return tools, mapping

    async def execute(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        entry = self._tools.get(name)
        if entry is None:
            return ToolResult(ok=False, error=f"unknown tool: {name}")
        spec, handler = entry
        problem = validate_arguments(spec.parameters, args)
        if problem:
            return ToolResult(ok=False, error=problem)

        started = time.perf_counter()
        try:
            raw = await handler(args, ctx)
        except Exception as exc:  # noqa: BLE001 - tool failures are results, not crashes
            elapsed = int((time.perf_counter() - started) * 1000)
            return ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}", duration_ms=elapsed)

        elapsed = int((time.perf_counter() - started) * 1000)
        if isinstance(raw, ToolResult):
            raw.duration_ms = elapsed
            return raw
        if isinstance(raw, str):
            return ToolResult(data=raw, duration_ms=elapsed)
        if isinstance(raw, dict):
            return ToolResult(data=raw, duration_ms=elapsed)
        return ToolResult(data=str(raw), duration_ms=elapsed)
