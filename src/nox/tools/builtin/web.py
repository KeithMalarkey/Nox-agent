"""Web fetch tool; network access requires permission."""

from __future__ import annotations

import re

import httpx

from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec

MAX_CHARS = 8000
_TAG_RE = re.compile(r"<[^>]+>")


async def web_fetch(args: dict, ctx: ToolContext) -> ToolResult:
    url = args["url"]
    if not url.startswith(("http://", "https://")):
        return ToolResult(ok=False, error="url must start with http:// or https://")
    if ctx.policy is not None:
        allowed, reason = ctx.policy.check_url(url)
        if not allowed:
            return ToolResult(ok=False, error=reason)
    allowed = await ctx.permissions.request("network", {"url": url}, timeout=60)
    if not allowed:
        return ToolResult(ok=False, error="network access denied by user")
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            response = await client.get(url)
    except httpx.HTTPError as exc:
        return ToolResult(ok=False, error=f"fetch failed: {exc}")

    body = response.text
    if args.get("format", "text") == "text":
        body = _TAG_RE.sub("", body)
        body = re.sub(r"\n{3,}", "\n\n", body)
    truncated = len(body) > MAX_CHARS
    if truncated:
        body = body[:MAX_CHARS] + "\n...[truncated]"
    return ToolResult(
        ok=response.status_code < 400,
        data={"status": response.status_code, "url": str(response.url), "content": body},
        error=None if response.status_code < 400 else f"HTTP {response.status_code}",
        truncated=truncated,
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="web.fetch",
            description="Fetch a URL and return its text. Requires network permission.",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "format": {"type": "string", "enum": ["text", "html"]},
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            category="web",
            dangerous=True,
        ),
        web_fetch,
    )
