"""Agent-level message type, separate from provider wire messages."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..events import now_ms
from ..llm.base import ToolCall
from ..tools.registry import sanitize_tool_name


@dataclass(slots=True)
class AgentMessage:
    role: str  # system | user | assistant | tool | agent_msg
    content: str = ""
    timestamp: int = field(default_factory=now_ms)
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_llm(self) -> dict[str, Any] | None:
        if self.role == "system":
            return {"role": "system", "content": self.content}
        if self.role == "user":
            return {"role": "user", "content": self.content}
        if self.role == "assistant":
            if not self.tool_calls:
                return {"role": "assistant", "content": self.content}
            return {
                "role": "assistant",
                "content": self.content or "",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": sanitize_tool_name(call.name),
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in self.tool_calls
                ],
            }
        if self.role == "tool":
            return {
                "role": "tool",
                "tool_call_id": self.tool_call_id or "",
                "content": self.content,
            }
        if self.role == "agent_msg":
            sender = self.name or "agent"
            return {"role": "user", "content": f"[message from {sender}]\n{self.content}"}
        return None


def to_llm_messages(messages: list[AgentMessage]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        converted = message.to_llm()
        if converted is not None:
            out.append(converted)
    return out


def estimate_chars(messages: list[AgentMessage]) -> int:
    return sum(len(m.content or "") for m in messages)
