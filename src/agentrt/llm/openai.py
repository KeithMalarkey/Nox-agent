"""OpenAI-compatible chat completions client with SSE streaming and tool calls."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import LLMConfig
from .base import StreamEvent, ToolCall, Usage


class OpenAICompatibleClient:
    def __init__(self, config: LLMConfig) -> None:
        self.config = config

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        api_key = self.config.api_key()
        if not api_key:
            yield StreamEvent(kind="error", error=f"missing API key: {self.config.api_key_env}")
            return

        url = self.config.base_url.rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]
        if kwargs.get("max_tokens") is not None:
            payload["max_tokens"] = kwargs["max_tokens"]
        if kwargs.get("include_usage", True):
            payload["stream_options"] = {"include_usage": True}
        if self.config.extra_body:
            payload.update(self.config.extra_body)

        buffered: dict[int, dict[str, str]] = {}
        usage = Usage()

        try:
            timeout = httpx.Timeout(self.config.timeout_seconds, connect=30.0)
            async with httpx.AsyncClient(timeout=timeout) as client:  # noqa: SIM117
                async with client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace")
                        yield StreamEvent(
                            kind="error",
                            error=f"LLM HTTP {response.status_code}: {body[:2000]}",
                        )
                        return

                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue

                        if chunk.get("usage"):
                            usage = Usage(
                                prompt_tokens=int(chunk["usage"].get("prompt_tokens") or 0),
                                completion_tokens=int(chunk["usage"].get("completion_tokens") or 0),
                            )

                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            text = delta.get("content")
                            if text:
                                yield StreamEvent(kind="text", text=text)
                            for part in delta.get("tool_calls") or []:
                                index = int(part.get("index", 0))
                                slot = buffered.setdefault(index, {"id": "", "name": "", "args": ""})
                                if part.get("id"):
                                    slot["id"] = part["id"]
                                function = part.get("function") or {}
                                if function.get("name"):
                                    slot["name"] = function["name"]
                                if function.get("arguments"):
                                    slot["args"] += function["arguments"]
        except httpx.HTTPError as exc:
            yield StreamEvent(kind="error", error=f"LLM transport error: {exc}")
            return

        for index in sorted(buffered):
            slot = buffered[index]
            if not slot["name"]:
                continue
            try:
                arguments = json.loads(slot["args"]) if slot["args"].strip() else {}
            except json.JSONDecodeError:
                arguments = {"__raw_arguments__": slot["args"]}
            if not isinstance(arguments, dict):
                arguments = {"value": arguments}
            yield StreamEvent(
                kind="tool_call",
                tool_call=ToolCall(
                    id=slot["id"] or f"call_{index}",
                    name=slot["name"],
                    arguments=arguments,
                ),
            )

        yield StreamEvent(kind="usage", usage=usage)
        yield StreamEvent(kind="done")
