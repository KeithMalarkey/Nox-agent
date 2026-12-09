"""Scripted LLM used by tests and the offline demo."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from .base import StreamEvent, ToolCall, Usage


@dataclass(slots=True)
class FakeTurn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    error: str | None = None


def fake_call(name: str, call_id: str | None = None, **arguments: Any) -> ToolCall:
    return ToolCall(id=call_id or f"call_{name}_{abs(hash((name, str(arguments)))) % 100000}", name=name, arguments=arguments)


class FakeLLM:
    """Pops one scripted turn per request; records the messages it saw."""

    def __init__(self, turns: list[FakeTurn], *, chunk_size: int = 8) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []
        self.chunk_size = chunk_size

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append({"messages": messages, "tools": tools, "model": model})
        turn = self.turns.pop(0) if self.turns else FakeTurn(text="done")
        if turn.error:
            yield StreamEvent(kind="error", error=turn.error)
            return
        for i in range(0, len(turn.text), self.chunk_size):
            yield StreamEvent(kind="text", text=turn.text[i : i + self.chunk_size])
        for call in turn.tool_calls:
            yield StreamEvent(kind="tool_call", tool_call=call)
        yield StreamEvent(kind="usage", usage=turn.usage)
        yield StreamEvent(kind="done")
