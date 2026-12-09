import asyncio

from agentrt.config import HooksConfig
from agentrt.events import Event, EventBus
from agentrt.runtime.monitor import Monitor


async def test_no_progress_alert():
    bus = EventBus()
    alerts: list[Event] = []

    async def handler(event: Event) -> None:
        alerts.append(event)

    bus.subscribe(handler, types=["monitor"])
    monitor = Monitor(bus, HooksConfig(no_progress_turns=3))

    for index in range(3):
        await monitor.on_event(
            Event(type="agent.turn_started", session_id="s", agent_id="a", ts=1000 + index)
        )
    await asyncio.sleep(0.01)

    assert any(alert.payload["hook"] == "no_progress" for alert in alerts)


async def test_abort_alert():
    bus = EventBus()
    alerts: list[Event] = []

    async def handler(event: Event) -> None:
        alerts.append(event)

    bus.subscribe(handler, types=["monitor"])
    monitor = Monitor(bus)
    await monitor.on_event(Event(type="agent.aborted", session_id="s", agent_id="a"))
    await asyncio.sleep(0.01)

    assert any(alert.payload["hook"] == "agent_aborted" for alert in alerts)


async def test_stall_and_message_blocked():
    bus = EventBus()
    alerts: list[Event] = []

    async def handler(event: Event) -> None:
        alerts.append(event)

    bus.subscribe(handler, types=["monitor"])
    monitor = Monitor(bus, HooksConfig(stall_seconds=10, message_blocked_seconds=5))

    await monitor.on_event(Event(type="agent.started", session_id="s", agent_id="a", ts=0))
    await monitor.on_event(Event(type="message.sent", session_id="s", agent_id="a", ts=0))
    await monitor.tick(now=20_000)
    await asyncio.sleep(0.01)

    hooks = {alert.payload["hook"] for alert in alerts}
    assert "stall" in hooks
    assert "message_blocked" in hooks


async def test_repeated_call_alert():
    bus = EventBus()
    alerts: list[Event] = []

    async def handler(event: Event) -> None:
        alerts.append(event)

    bus.subscribe(handler, types=["monitor"])
    monitor = Monitor(bus, HooksConfig(repeated_call_count=3))
    for _ in range(3):
        await monitor.on_event(
            Event(
                type="tool.requested",
                session_id="s",
                agent_id="a",
                payload={"tool": "fs.read", "args": {"path": "x"}},
            )
        )
    await asyncio.sleep(0.01)
    assert any(alert.payload["hook"] == "repeated_call" for alert in alerts)
