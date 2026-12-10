"""Event envelope and in-process pub/sub bus.

Design notes (docs/03-event-protocol.md):
- events are validated, persisted by the sink, and only then dispatched;
- every subscriber has its own queue, so a slow UI cannot block agents;
- token deltas may be dropped when a queue is full, critical events are not.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

EventSink = Callable[["Event"], Awaitable[int]]
Handler = Callable[["Event"], Awaitable[None]]


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


@dataclass(slots=True)
class Event:
    type: str
    session_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    ts: int = field(default_factory=now_ms)
    task_id: str | None = None
    agent_id: str | None = None
    role: str | None = None
    source: str = ""
    target: str | None = None
    correlation_id: str | None = None
    seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "type": self.type,
            "ts": self.ts,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "role": self.role,
            "source": self.source,
            "target": self.target,
            "correlation_id": self.correlation_id,
            "seq": self.seq,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        return cls(
            type=data["type"],
            session_id=data["session_id"],
            payload=data.get("payload") or {},
            event_id=data.get("event_id") or new_id("evt"),
            ts=data.get("ts") or now_ms(),
            task_id=data.get("task_id"),
            agent_id=data.get("agent_id"),
            role=data.get("role"),
            source=data.get("source") or "",
            target=data.get("target"),
            correlation_id=data.get("correlation_id"),
            seq=data.get("seq"),
        )


class Subscription:
    """A filtered queue that can be consumed with ``async for``."""

    def __init__(
        self,
        bus: EventBus,
        *,
        types: Iterable[str] | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        agent_id: str | None = None,
        role: str | None = None,
        handler: Handler | None = None,
        maxsize: int = 2000,
    ) -> None:
        self.bus = bus
        self.types = tuple(types) if types else None
        self.session_id = session_id
        self.task_id = task_id
        self.agent_id = agent_id
        self.role = role
        self.handler = handler
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=maxsize)
        self._task: asyncio.Task[None] | None = None
        self.closed = False

    def matches(self, event: Event) -> bool:
        if self.closed:
            return False
        if self.session_id and event.session_id != self.session_id:
            return False
        if self.task_id and event.task_id != self.task_id:
            return False
        if self.agent_id and event.agent_id != self.agent_id:
            return False
        if self.role and event.role != self.role:
            return False
        return not (
            self.types
            and not any(event.type == t or event.type.startswith(t + ".") for t in self.types)
        )

    def start(self) -> None:
        if self.handler and self._task is None:
            self._task = asyncio.create_task(self._run_handler())

    async def _run_handler(self) -> None:
        assert self.handler is not None
        while True:
            event = await self.queue.get()
            if event is None:
                break
            try:
                await self.handler(event)
            except Exception:  # pragma: no cover - defensive
                log.exception("event handler failed for %s", event.type)

    def _offer(self, event: Event) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            if event.type.endswith(".delta"):
                return  # drop token deltas first
            # keep the newest critical event, drop the oldest queued one
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self.queue.put_nowait(event)
            except asyncio.QueueFull:  # pragma: no cover
                log.warning("dropping event %s: subscriber queue full", event.type)

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> Event:
        event = await self.queue.get()
        if event is None:
            raise StopAsyncIteration
        return event

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.bus._unsubscribe(self)
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


class EventBus:
    def __init__(self, sink: EventSink | None = None) -> None:
        self._subs: set[Subscription] = set()
        self._sink = sink

    def set_sink(self, sink: EventSink | None) -> None:
        self._sink = sink

    def subscribe(
        self,
        handler: Handler | None = None,
        *,
        types: Iterable[str] | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        agent_id: str | None = None,
        role: str | None = None,
        maxsize: int = 2000,
    ) -> Subscription:
        sub = Subscription(
            self,
            types=types,
            session_id=session_id,
            task_id=task_id,
            agent_id=agent_id,
            role=role,
            handler=handler,
            maxsize=maxsize,
        )
        self._subs.add(sub)
        sub.start()
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    async def publish(self, event: Event) -> Event:
        # Token-level deltas are high-volume UI telemetry. They are broadcast to
        # live subscribers, but must not be written to SQLite (see docs/03 §7);
        # replay uses message_completed and tool.completed instead.
        if self._sink is not None and not (
            event.type == "agent.message_delta" or event.type.endswith(".delta")
        ):
            event.seq = await self._sink(event)
        for sub in list(self._subs):
            if sub.matches(event):
                sub._offer(event)
        return event

    async def emit(self, type: str, session_id: str, **kwargs: Any) -> Event:
        return await self.publish(Event(type=type, session_id=session_id, **kwargs))

    async def close(self) -> None:
        for sub in list(self._subs):
            await sub.close()
        self._subs.clear()
