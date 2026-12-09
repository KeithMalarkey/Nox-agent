"""Filesystem tools (operate on the mounted workspace)."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


def resolve(ctx: ToolContext, path: str) -> Path:
    root = ctx.workspace.resolve()
    candidate = Path(path)
    target = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"path escapes workspace: {path}")
    return target


def _truncate(text: str, limit: int = 20_000) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]", True


def _guard(ctx: ToolContext, path: str, action: str) -> str | None:
    if ctx.policy is None:
        return None
    check = ctx.policy.check_write if action == "write" else ctx.policy.check_read
    ok, reason = check(path)
    return None if ok else reason


async def read_file(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args["path"], "read")
    if problem:
        return ToolResult(ok=False, error=problem)
    target = resolve(ctx, args["path"])
    if not target.is_file():
        return ToolResult(ok=False, error=f"not a file: {args['path']}")
    offset = max(1, int(args.get("offset", 1)))
    limit = int(args.get("limit", 400))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    chunk = lines[offset - 1 : offset - 1 + limit]
    numbered = "\n".join(f"{offset + i}: {line}" for i, line in enumerate(chunk))
    text, truncated = _truncate(numbered)
    return ToolResult(ok=True, data=text, truncated=truncated)


async def write_file(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args["path"], "write")
    if problem:
        return ToolResult(ok=False, error=problem)
    target = resolve(ctx, args["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    content = args.get("content", "")
    target.write_text(content, encoding="utf-8")
    return ToolResult(ok=True, data={"path": args["path"], "bytes": len(content.encode("utf-8"))})


async def edit_file(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args["path"], "write")
    if problem:
        return ToolResult(ok=False, error=problem)
    target = resolve(ctx, args["path"])
    if not target.is_file():
        return ToolResult(ok=False, error=f"not a file: {args['path']}")
    old = args.get("old", "")
    new = args.get("new", "")
    if not old:
        return ToolResult(ok=False, error="old must be a non-empty string")
    text = target.read_text(encoding="utf-8")
    count = text.count(old)
    if count == 0:
        return ToolResult(ok=False, error="old string not found")
    if count > 1 and not args.get("replace_all", False):
        return ToolResult(ok=False, error=f"old string is not unique ({count} matches); pass replace_all=true")
    updated = text.replace(old, new) if args.get("replace_all", False) else text.replace(old, new, 1)
    target.write_text(updated, encoding="utf-8")
    return ToolResult(ok=True, data={"path": args["path"], "replacements": count if args.get("replace_all") else 1})


async def list_dir(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args.get("path", "."), "read")
    if problem:
        return ToolResult(ok=False, error=problem)
    target = resolve(ctx, args.get("path", "."))
    if not target.is_dir():
        return ToolResult(ok=False, error=f"not a directory: {args.get('path', '.')}")
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        entries.append(item.name + ("/" if item.is_dir() else ""))
    return ToolResult(ok=True, data={"path": args.get("path", "."), "entries": entries[:500]})


async def glob_files(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args.get("path", "."), "read")
    if problem:
        return ToolResult(ok=False, error=problem)
    base = resolve(ctx, args.get("path", "."))
    pattern = args.get("pattern") or "*"
    matches: list[str] = []
    for path in base.glob(pattern):
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.is_file():
            matches.append(str(path.relative_to(ctx.workspace.resolve())).replace("\\", "/"))
        if len(matches) >= 500:
            break
    return ToolResult(ok=True, data={"matches": sorted(matches)})


async def grep_files(args: dict, ctx: ToolContext) -> ToolResult:
    problem = _guard(ctx, args.get("path", "."), "read")
    if problem:
        return ToolResult(ok=False, error=problem)
    base = resolve(ctx, args.get("path", "."))
    pattern = re.compile(args["pattern"])
    include = args.get("include") or "*"
    hits: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            if not fnmatch.fnmatch(name, include):
                continue
            path = Path(root) / name
            rel = str(path.relative_to(ctx.workspace.resolve())).replace("\\", "/")
            if ctx.policy is not None:
                allowed, _ = ctx.policy.check_read(rel)
                if not allowed:
                    continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    hits.append(f"{rel}:{number}: {line[:300]}")
                    if len(hits) >= 300:
                        return ToolResult(ok=True, data={"matches": hits, "truncated": True})
    return ToolResult(ok=True, data={"matches": hits})


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="fs.read",
            description="Read a text file from the workspace. Returns line-numbered content.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to workspace"},
                    "offset": {"type": "integer", "description": "1-based first line"},
                    "limit": {"type": "integer", "description": "Max lines to read"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            category="fs",
            parallel_safe=True,
        ),
        read_file,
    )
    registry.register(
        ToolSpec(
            name="fs.write",
            description="Create or overwrite a file in the workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            category="fs",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        write_file,
    )
    registry.register(
        ToolSpec(
            name="fs.edit",
            description="Replace an exact string in a file. Fails when the old string is missing or ambiguous.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old", "new"],
                "additionalProperties": False,
            },
            category="fs",
            parallel_safe=False,
            execution_mode="sequential",
        ),
        edit_file,
    )
    registry.register(
        ToolSpec(
            name="fs.list",
            description="List directory entries.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            category="fs",
        ),
        list_dir,
    )
    registry.register(
        ToolSpec(
            name="fs.glob",
            description="Find files by glob pattern (e.g. **/*.py).",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
            category="fs",
        ),
        glob_files,
    )
    registry.register(
        ToolSpec(
            name="fs.grep",
            description="Search file contents with a regular expression.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "include": {"type": "string", "description": "Filename glob, e.g. *.py"},
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
            category="fs",
        ),
        grep_files,
    )
