"""pi-style agent loop: streaming, tool calls, steering, budgets."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..llm.base import LLMClient, StreamEvent, Usage
from ..tools.base import ToolContext, ToolResult
from ..tools.registry import ToolRegistry
from .context import ContextManager
from .messages import AgentMessage, to_llm_messages

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]


class AgentError(Exception):
    pass


class LLMError(AgentError):
    pass


class BudgetExceeded(AgentError):
    pass


class AgentAborted(AgentError):
    pass


@dataclass(slots=True)
class AgentOptions:
    max_turns: int = 30
    max_tool_calls_per_turn: int = 10
    keep_turns: int = 8
    max_context_chars: int = 120_000
    compact_threshold: float = 0.7
    max_tool_output_chars: int = 4000
    max_output_tokens: int = 4096


@dataclass(slots=True)
class AgentResult:
    text: str
    stop_reason: str
    usage: Usage
    messages: list[AgentMessage]
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)


class Agent:
    def __init__(
        self,
        *,
        agent_id: str,
        role: str,
        session_id: str,
        llm: LLMClient,
        registry: ToolRegistry,
        tool_names: list[str],
        system_prompt: str,
        model: str,
        task_id: str | None = None,
        options: AgentOptions | None = None,
        emit: Emit | None = None,
        budget_gate: Any | None = None,
        action_journal: Any | None = None,
        checkpoint: Any | None = None,
        initial_messages: list[AgentMessage] | None = None,
        resume: bool = False,
    ) -> None:
        self.agent_id = agent_id
        self.role = role
        self.session_id = session_id
        self.task_id = task_id
        self.llm = llm
        self.registry = registry
        self.tool_names = list(tool_names)
        self.model = model
        self.options = options or AgentOptions()
        self.emit = emit
        self.budget_gate = budget_gate
        self.action_journal = action_journal
        self.checkpoint = checkpoint
        self.initial_messages = list(initial_messages or [])
        self.resume = resume
        self.context = ContextManager(
            system_prompt,
            keep_turns=self.options.keep_turns,
            max_chars=self.options.max_context_chars,
            compact_threshold=self.options.compact_threshold,
            max_tool_chars=self.options.max_tool_output_chars,
        )
        self.messages: list[AgentMessage] = []
        self.usage = Usage()
        self._steer: deque[str] = deque()
        self._aborted = asyncio.Event()

    # ------------------------------------------------------------------ control
    def steer(self, text: str) -> None:
        self._steer.append(text)

    def abort(self) -> None:
        self._aborted.set()

    # -------------------------------------------------------------------- run
    async def run(
        self,
        user_input: str,
        ctx: ToolContext,
        *,
        task_brief: str | None = None,
        budget_remaining: int | None = None,
    ) -> AgentResult:
        self._aborted.clear()
        if self.initial_messages:
            self.messages.extend(self.initial_messages)
        if not self.resume or not self.messages:
            await self._append(ctx, AgentMessage(role="user", content=user_input))
        await self._emit(
            "agent.started",
            role=self.role,
            model=self.model,
            task_id=self.task_id,
        )

        stop_reason = "completed"
        final_text = ""
        tool_results: list[dict[str, Any]] = []
        tool_trace: list[dict[str, Any]] = []

        try:
            for turn in range(1, self.options.max_turns + 1):
                if self._aborted.is_set():
                    raise AgentAborted()
                await self._drain_steering(ctx)
                if budget_remaining is not None and self.usage.total > budget_remaining:
                    raise BudgetExceeded()

                await self._emit("agent.turn_started", turn=turn)
                context = self.context.build(self.messages, task_brief=task_brief)
                llm_messages = to_llm_messages(context)
                tools, tool_name_map = self.registry.provider_schemas(self.tool_names)

                await self._emit("agent.message_started", turn=turn, role="assistant")
                parts: list[str] = []
                calls = []
                reservation: str | None = None
                estimated = 0
                before_usage = self.usage.total
                failed = False
                if self.budget_gate is not None:
                    estimated = self.budget_gate.estimate(
                        context, self.options.max_output_tokens
                    )
                    reservation = await self.budget_gate.reserve(estimated)
                    if reservation is None:
                        raise BudgetExceeded()
                try:
                    async for event in self.llm.stream(
                        llm_messages,
                        tools,
                        self.model,
                        max_tokens=self.options.max_output_tokens,
                    ):
                        if self._aborted.is_set():
                            raise AgentAborted()
                        await self._consume_stream_event(
                            event, turn, parts, calls, tool_name_map
                        )
                except BaseException:
                    failed = True
                    raise
                finally:
                    if reservation is not None and self.budget_gate is not None:
                        actual = self.usage.total - before_usage
                        if actual == 0 and failed:
                            # Provider usage may be missing after an abort/error.
                            # Charge the reservation conservatively.
                            actual = estimated
                        settled = await self.budget_gate.settle(reservation, actual)
                        if settled and settled.get("overrun"):
                            await self._emit(
                                "budget.overrun",
                                reservation=reservation,
                                actual=actual,
                                overrun=settled["overrun"],
                            )

                text = "".join(parts)
                assistant = AgentMessage(role="assistant", content=text, tool_calls=calls)
                await self._append(ctx, assistant)
                if text:
                    final_text = text
                await self._emit(
                    "agent.message_completed",
                    turn=turn,
                    content=text,
                    tool_calls=[{"id": c.id, "name": c.name} for c in calls],
                )

                if budget_remaining is not None and self.usage.total > budget_remaining:
                    raise BudgetExceeded()
                if not calls:
                    if self.checkpoint is not None:
                        await self.checkpoint(self.messages, turn)
                    stop_reason = "completed"
                    break

                # Keep the assistant message and the tool-result messages in sync.
                # If we truncate the calls, we must still answer every tool_call id
                # that was sent to the provider, otherwise the next request is
                # rejected for having a dangling tool call.
                all_calls = list(calls)
                limit = self.options.max_tool_calls_per_turn
                if len(all_calls) > limit:
                    calls = all_calls[:limit]
                    dropped = all_calls[limit:]
                else:
                    calls = all_calls
                    dropped = []

                results, terminated = await self._execute_tools(calls, ctx, turn)
                for call in dropped:
                    error = f"tool call limit exceeded ({limit} per turn); call not executed"
                    await self._emit(
                        "tool.completed",
                        tool=call.name,
                        call_id=call.id,
                        ok=False,
                        error=error,
                        exit_code=None,
                        duration_ms=0,
                        terminate=False,
                        turn=turn,
                    )
                    results.append(ToolResult(ok=False, error=error))
                tool_results = [r.to_dict() for r in results]
                for call, result in zip(all_calls, results):
                    tool_trace.append(
                        {
                            "name": call.name,
                            "args": call.arguments,
                            "ok": result.ok,
                            "error": result.error,
                            "exit_code": result.exit_code,
                            "duration_ms": result.duration_ms,
                        }
                    )
                    await self._append(
                        ctx,
                        AgentMessage(
                            role="tool",
                            content=json.dumps(result.to_dict(), ensure_ascii=False),
                            tool_call_id=call.id,
                            name=call.name,
                        ),
                    )
                await self._emit(
                    "agent.turn_completed",
                    turn=turn,
                    tool_results=[
                        {"tool": call.name, "call_id": call.id, **result.to_dict()}
                        for call, result in zip(calls, results)
                    ],
                )
                if self.checkpoint is not None:
                    await self.checkpoint(self.messages, turn)
                if terminated:
                    stop_reason = "terminated"
                    break
            else:
                stop_reason = "max_turns"
        except AgentAborted:
            stop_reason = "aborted"
            await self._emit("agent.aborted", reason="user")
        except BudgetExceeded:
            stop_reason = "budget"
            await self._emit("agent.failed", reason="budget", usage=self._usage_dict())
        except Exception as exc:
            await self._emit("agent.failed", error=f"{type(exc).__name__}: {exc}")
            raise

        if stop_reason in {"completed", "max_turns", "terminated"}:
            await self._emit(
                "agent.completed",
                stop_reason=stop_reason,
                usage=self._usage_dict(),
            )
        return AgentResult(
            text=final_text,
            stop_reason=stop_reason,
            usage=self.usage,
            messages=list(self.messages),
            tool_results=tool_results,
            tool_trace=tool_trace,
        )

    # ----------------------------------------------------------------- helpers
    async def _consume_stream_event(
        self,
        event: StreamEvent,
        turn: int,
        parts: list[str],
        calls: list,
        tool_name_map: dict[str, str],
    ) -> None:
        if event.kind == "text":
            parts.append(event.text)
            await self._emit("agent.message_delta", turn=turn, text=event.text)
        elif event.kind == "tool_call" and event.tool_call is not None:
            event.tool_call.name = tool_name_map.get(event.tool_call.name, event.tool_call.name)
            calls.append(event.tool_call)
        elif event.kind == "usage" and event.usage is not None:
            self.usage.prompt_tokens += event.usage.prompt_tokens
            self.usage.completion_tokens += event.usage.completion_tokens
        elif event.kind == "error":
            raise LLMError(event.error or "unknown LLM error")

    async def _execute_tools(
        self, calls: list, ctx: ToolContext, turn: int
    ) -> tuple[list[ToolResult], bool]:
        specs = [self.registry.get_spec(call.name) for call in calls]
        sequential = any(
            spec is None or not spec.parallel_safe or spec.execution_mode == "sequential"
            for spec in specs
        )
        if sequential:
            results = [await self._run_tool(call, ctx, turn) for call in calls]
        else:
            results = list(
                await asyncio.gather(*(self._run_tool(call, ctx, turn) for call in calls))
            )
        terminated = bool(results) and all(result.terminate for result in results)
        return results, terminated

    async def _run_tool(self, call, ctx: ToolContext, turn: int) -> ToolResult:
        await self._emit(
            "tool.requested",
            tool=call.name,
            call_id=call.id,
            args=call.arguments,
            turn=turn,
        )
        action_id = f"{self.task_id or self.session_id}:{call.id}"
        spec = self.registry.get_spec(call.name)
        # Submit/interaction tools mutate the tool context rather than an
        # external side effect; replaying just the result would lose the
        # spec/verdict/plan. Re-execute them instead of journaling.
        journal = (
            self.action_journal
            if self.action_journal is not None
            and not (spec is not None and spec.category in {"submit", "interaction"})
            else None
        )
        if journal is not None:
            prior = await journal.start(
                action_id, call.name, call.arguments
            )
            if prior is not None and prior.get("status") == "succeeded" and prior.get("result"):
                raw = prior["result"]
                result = ToolResult(
                    ok=bool(raw.get("ok")),
                    data=raw.get("data"),
                    error=raw.get("error"),
                    output_ref=raw.get("output_ref"),
                    exit_code=raw.get("exit_code"),
                    duration_ms=int(raw.get("duration_ms") or 0),
                    truncated=bool(raw.get("truncated")),
                    terminate=bool(raw.get("terminate")),
                )
                await self._emit(
                    "tool.completed",
                    tool=call.name,
                    call_id=call.id,
                    ok=result.ok,
                    error=result.error,
                    exit_code=result.exit_code,
                    duration_ms=result.duration_ms,
                    terminate=False,
                    turn=turn,
                    replayed=True,
                )
                return result

        # The tool list sent to the provider is only a hint. Enforce the role's
        # allowlist here as well so a hallucinated or injected tool call cannot
        # cross role boundaries (e.g. verifier -> fs.write).
        if call.name not in self.tool_names:
            result = ToolResult(
                ok=False,
                error=f"tool {call.name!r} is not allowed for role {self.role!r}",
            )
        else:
            result = await self.registry.execute(call.name, call.arguments, ctx)
        if journal is not None:
            await journal.finish(action_id, result.to_dict(), ok=result.ok)
        await self._emit(
            "tool.completed",
            tool=call.name,
            call_id=call.id,
            ok=result.ok,
            error=result.error,
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            terminate=result.terminate,
            turn=turn,
        )
        return result

    async def _append(self, ctx: ToolContext, message: AgentMessage) -> None:
        self.messages.append(message)
        if ctx.repo is not None:
            await ctx.repo.add_message(
                session_id=self.session_id,
                agent_id=self.agent_id,
                role=message.role,
                content={
                    "text": message.content,
                    "tool_calls": [
                        {"id": c.id, "name": c.name, "arguments": c.arguments}
                        for c in message.tool_calls
                    ],
                    "tool_call_id": message.tool_call_id,
                    "name": message.name,
                },
                task_id=self.task_id,
                turn=None,
            )

    async def _drain_steering(self, ctx: ToolContext) -> None:
        while self._steer:
            text = self._steer.popleft()
            await self._append(ctx, AgentMessage(role="user", content=f"[STEERING]\n{text}"))

    async def _emit(self, event_type: str, **payload: Any) -> None:
        if self.emit is not None:
            await self.emit(event_type, payload)

    def _usage_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.usage.prompt_tokens,
            "completion_tokens": self.usage.completion_tokens,
            "total_tokens": self.usage.total,
        }
