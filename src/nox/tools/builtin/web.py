"""Web fetch tool; network access requires permission."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin

import httpx

from ..base import ToolContext, ToolResult
from ..registry import ToolRegistry, ToolSpec

MAX_CHARS = 8000
MAX_BYTES = 512 * 1024
MAX_REDIRECTS = 5
_TAG_RE = re.compile(r"<[^>]+>")


async def _policy_check(ctx: ToolContext, url: str) -> tuple[bool, str]:
    if ctx.policy is None:
        return True, ""
    # check_url performs DNS resolution; keep it off the event loop.
    return await asyncio.to_thread(ctx.policy.check_url, url)


async def web_fetch(args: dict, ctx: ToolContext) -> ToolResult:
    url = str(args["url"])
    if not url.startswith(("http://", "https://")):
        return ToolResult(ok=False, error="url must start with http:// or https://")
    allowed, reason = await _policy_check(ctx, url)
    if not allowed:
        return ToolResult(ok=False, error=reason)
    allowed = await ctx.permissions.request("network", {"url": url}, timeout=60)
    if not allowed:
        return ToolResult(ok=False, error="network access denied by user")

    current = url
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            for _ in range(MAX_REDIRECTS + 1):
                allowed, reason = await _policy_check(ctx, current)
                if not allowed:
                    return ToolResult(ok=False, error=reason)
                async with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            return ToolResult(
                                ok=False,
                                error=f"HTTP {response.status_code} without Location",
                            )
                        current = urljoin(current, location)
                        continue

                    chunks = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        remaining = MAX_BYTES - len(chunks)
                        if len(chunk) > remaining:
                            chunks.extend(chunk[:remaining])
                            truncated = True
                            break
                        chunks.extend(chunk)
                    body = chunks.decode(response.encoding or "utf-8", errors="replace")
                    if args.get("format", "text") == "text":
                        body = _TAG_RE.sub("", body)
                        body = re.sub(r"\n{3,}", "\n\n", body)
                    if len(body) > MAX_CHARS:
                        body = body[:MAX_CHARS] + "\n...[truncated]"
                        truncated = True
                    ok = response.status_code < 400
                    return ToolResult(
                        ok=ok,
                        data={
                            "status": response.status_code,
                            "url": current,
                            "content": body,
                        },
                        error=None if ok else f"HTTP {response.status_code}",
                        truncated=truncated,
                    )
    except httpx.HTTPError as exc:
        return ToolResult(ok=False, error=f"fetch failed: {exc}")
    return ToolResult(ok=False, error=f"too many redirects (max {MAX_REDIRECTS})")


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
