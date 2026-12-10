"""Context assembly: task brief injection, turn pruning, tool output truncation."""

from __future__ import annotations

from dataclasses import replace

from .messages import AgentMessage, estimate_chars


class ContextManager:
    def __init__(
        self,
        system_prompt: str,
        *,
        keep_turns: int = 8,
        max_chars: int = 120_000,
        compact_threshold: float = 0.7,
        max_tool_chars: int = 4000,
    ) -> None:
        self.system_prompt = system_prompt
        self.keep_turns = keep_turns
        self.max_chars = max_chars
        self.compact_threshold = compact_threshold
        self.max_tool_chars = max_tool_chars

    def build(
        self,
        messages: list[AgentMessage],
        *,
        task_brief: str | None = None,
        summary: str | None = None,
    ) -> list[AgentMessage]:
        pruned = self._prune(messages)
        head: list[AgentMessage] = []
        if self.system_prompt:
            head.append(AgentMessage(role="system", content=self.system_prompt))
        if task_brief:
            head.append(AgentMessage(role="user", content=f"[TASK BRIEF]\n{task_brief}"))
        if summary:
            head.append(AgentMessage(role="user", content=f"[SUMMARY OF EARLIER WORK]\n{summary}"))
        result = head + pruned

        limit = int(self.max_chars * self.compact_threshold)
        # drop oldest working messages first (never the system/brief/summary head).
        # Drop whole user/turn units so an assistant tool_call is never separated
        # from its tool result.
        while estimate_chars(result) > limit and len(result) > len(head):
            if not self._drop_oldest_working(result, len(head)):
                break
        if estimate_chars(result) > self.max_chars:
            # still too large: hard truncate the remaining content
            result = self._hard_truncate(result, self.max_chars)
        return result

    def _prune(self, messages: list[AgentMessage]) -> list[AgentMessage]:
        trimmed = [self._truncate_message(m) for m in messages]
        user_indexes = [i for i, m in enumerate(trimmed) if m.role == "user"]
        if len(user_indexes) > self.keep_turns:
            start = user_indexes[-self.keep_turns]
            trimmed = trimmed[start:]
            # A pruned slice should never begin with an orphan tool result.
            while trimmed and trimmed[0].role == "tool":
                trimmed.pop(0)
        return trimmed

    def _truncate_message(self, message: AgentMessage) -> AgentMessage:
        if message.role not in {"tool", "agent_msg"}:
            return message
        limit = self.max_tool_chars
        if len(message.content) <= limit:
            return message
        keep = max(0, limit - 40)
        clipped = message.content[:keep] + "\n...[truncated]"
        return replace(message, content=clipped)

    def _drop_oldest_working(self, messages: list[AgentMessage], head_len: int) -> bool:
        """Drop one complete working unit, starting at ``head_len``.

        A unit runs from a user message (or the current oldest message) to the
        next user message, so assistant tool_call messages and their tool results
        are removed together.
        """
        if len(messages) <= head_len:
            return False
        end = head_len + 1
        while end < len(messages) and messages[end].role != "user":
            end += 1
        del messages[head_len:end]
        return True

    def _hard_truncate(self, messages: list[AgentMessage], limit: int) -> list[AgentMessage]:
        out: list[AgentMessage] = []
        used = 0
        for message in messages:
            if used + len(message.content) <= limit:
                out.append(message)
                used += len(message.content)
            else:
                remaining = limit - used
                if remaining <= 0:
                    break
                out.append(replace(message, content=message.content[:remaining] + "\n...[truncated]"))
                break
        return out
