import asyncio

from nox.events import Event, EventBus


async def test_sink_runs_before_dispatch():
    order: list[str] = []

    async def sink(event: Event) -> int:
        order.append("sink")
        return 7

    bus = EventBus(sink)
    received: list[Event] = []

    async def handler(event: Event) -> None:
        order.append("handler")
        received.append(event)

    bus.subscribe(handler, types=["task"])
    await bus.publish(Event(type="task.created", session_id="s"))
    await asyncio.sleep(0.01)

    assert order == ["sink", "handler"]
    assert received[0].seq == 7


async def test_type_filter_is_prefix_based():
    bus = EventBus()
    seen: list[str] = []

    async def handler(event: Event) -> None:
        seen.append(event.type)

    bus.subscribe(handler, types=["agent"])
    await bus.publish(Event(type="agent.started", session_id="s"))
    await bus.publish(Event(type="agent.turn_started", session_id="s"))
    await bus.publish(Event(type="task.created", session_id="s"))
    await asyncio.sleep(0.01)

    assert seen == ["agent.started", "agent.turn_started"]


async def test_token_deltas_are_broadcast_but_not_persisted():
    persisted: list[str] = []

    async def sink(event: Event) -> int:
        persisted.append(event.type)
        return 1

    bus = EventBus(sink)
    seen: list[Event] = []

    async def handler(event: Event) -> None:
        seen.append(event)

    bus.subscribe(handler)
    delta = await bus.publish(Event(type="agent.message_delta", session_id="s"))
    persisted_event = await bus.publish(Event(type="task.created", session_id="s"))
    await asyncio.sleep(0.01)

    assert persisted == ["task.created"]
    assert delta.seq is None
    assert persisted_event.seq == 1
    assert [event.type for event in seen] == ["agent.message_delta", "task.created"]


async def test_session_and_task_filters():
    bus = EventBus()
    seen: list[str] = []

    async def handler(event: Event) -> None:
        seen.append(event.type)

    bus.subscribe(handler, session_id="s1", task_id="t1")
    await bus.publish(Event(type="a", session_id="s1", task_id="t1"))
    await bus.publish(Event(type="b", session_id="s2", task_id="t1"))
    await bus.publish(Event(type="c", session_id="s1", task_id="t2"))
    await asyncio.sleep(0.01)

    assert seen == ["a"]
