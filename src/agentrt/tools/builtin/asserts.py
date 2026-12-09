"""Verifier assertions: shell / file / regex / json_schema / judge."""

from __future__ import annotations

import json
import re
from typing import Any

from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec
from ._exec import exec_command
from .fs import resolve


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _validate_json(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    errors: list[str] = []
    expected = schema.get("type")
    if expected and not _type_matches(value, expected):
        errors.append(f"{path}: expected {expected}")
        return errors
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path}: missing required key {key}")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                errors.extend(_validate_json(value[key], sub, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors.extend(_validate_json(item, schema["items"], f"{path}[{index}]"))
    return errors


async def _run_check(check: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    check_id = str(check.get("id") or "check")
    kind = check.get("kind")
    expect = check.get("expect") or {}
    detail: str = ""
    ok = False

    if kind == "shell":
        cmd = check.get("cmd")
        if not cmd:
            return {"id": check_id, "kind": kind, "ok": False, "detail": "missing cmd"}
        result = await exec_command(ctx, cmd, timeout=float(expect.get("timeout", 120)))
        expected_code = int(expect.get("exit_code", 0))
        ok = result.exit_code == expected_code
        detail = f"exit_code={result.exit_code} (expected {expected_code})"
        contains = expect.get("stdout_contains")
        if ok and contains:
            combined = result.stdout + result.stderr
            ok = contains in combined
            detail += f"; stdout_contains={contains!r} -> {ok}"
        if not ok:
            detail += f"; output={ (result.stdout + result.stderr)[:500] }"

    elif kind == "file_exists":
        ok = resolve(ctx, check["path"]).exists()
        detail = f"exists={ok}"

    elif kind == "file_contains":
        target = resolve(ctx, check["path"])
        if not target.is_file():
            detail = "file missing"
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
            ok = (check.get("pattern") or "") in text
            detail = f"contains={ok}"

    elif kind == "regex":
        target = resolve(ctx, check["path"])
        if not target.is_file():
            detail = "file missing"
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
            ok = re.search(check.get("pattern") or "", text) is not None
            detail = f"regex_match={ok}"

    elif kind == "json_schema":
        target = resolve(ctx, check["path"])
        if not target.is_file():
            detail = "file missing"
        else:
            try:
                value = json.loads(target.read_text(encoding="utf-8"))
                errors = _validate_json(value, expect.get("schema") or check.get("schema") or {})
                ok = not errors
                detail = "valid" if ok else "; ".join(errors[:5])
            except (OSError, json.JSONDecodeError) as exc:
                detail = f"invalid json: {exc}"

    elif kind == "judge":
        judge = ctx.extra.get("judge")
        if not callable(judge):
            detail = "judge is not available in this environment"
        else:
            prompt = check.get("prompt") or check.get("expect", {}).get("prompt") or ""
            outcome = await judge(prompt, check)
            if isinstance(outcome, tuple):
                ok = bool(outcome[0])
                detail = str(outcome[1]) if len(outcome) > 1 else ""
            else:
                ok = bool(outcome)
                detail = "" if ok else "judge rejected"

    else:
        detail = f"unknown check kind: {kind}"

    return {"id": check_id, "kind": kind, "ok": ok, "detail": detail}


async def run_asserts(args: dict, ctx: ToolContext) -> ToolResult:
    checks = args.get("checks")
    if not isinstance(checks, list) or not checks:
        return ToolResult(ok=False, error="checks must be a non-empty list")
    results = [await _run_check(check, ctx) for check in checks]
    passed = all(item["ok"] for item in results)
    failed = [item["id"] for item in results if not item["ok"]]
    return ToolResult(
        ok=passed,
        data={"results": results, "passed": passed},
        error=None if passed else f"failed checks: {', '.join(failed)}",
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="assert.run",
            description="Run structured checks (shell, file_exists, file_contains, regex, json_schema, judge).",
            parameters={
                "type": "object",
                "properties": {
                    "checks": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Checks from the task spec",
                    }
                },
                "required": ["checks"],
                "additionalProperties": False,
            },
            category="assert",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        run_asserts,
    )
