import asyncio

from nox.events import Event, EventBus
from nox.runtime.deps import RuntimeDeps
from nox.runtime.orchestrator import Orchestrator
from nox.tools.builtin import build_registry


class FakeAgent:
    def __init__(self) -> None:
        self.steers: list[str] = []
        self.aborted = False

    def steer(self, text: str) -> None:
        self.steers.append(text)

    def abort(self) -> None:
        self.aborted = True


def make_deps(agent: FakeAgent) -> tuple[RuntimeDeps, list[Event], EventBus]:
    bus = EventBus()
    events: list[Event] = []

    async def handler(event: Event) -> None:
        events.append(event)

    bus.subscribe(handler)
    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=lambda role: None,  # type: ignore[arg-type,return-value]
        active_agents={"a1": agent},
    )
    return deps, events, bus


async def test_steer_on_no_progress():
    agent = FakeAgent()
    deps, events, bus = make_deps(agent)
    orchestrator = Orchestrator(deps)

    await bus.publish(
        Event(
            type="monitor.alert",
            session_id="s",
            task_id="t",
            agent_id="a1",
            payload={"hook": "no_progress", "level": "warn", "detail": "stuck"},
        )
    )
    await asyncio.sleep(0.01)

    assert agent.steers and "progress" in agent.steers[0]
    assert any(event.type == "orchestrator.steered" for event in events)
    await orchestrator.close()


async def test_abort_on_stall():
    agent = FakeAgent()
    deps, events, bus = make_deps(agent)
    orchestrator = Orchestrator(deps)

    await bus.publish(
        Event(
            type="monitor.alert",
            session_id="s",
            agent_id="a1",
            payload={"hook": "stall", "level": "warn", "detail": "300s"},
        )
    )
    await asyncio.sleep(0.01)

    assert agent.aborted
    assert any(event.type == "orchestrator.cancelled" for event in events)
    await orchestrator.close()


async def test_escalate_on_budget():
    agent = FakeAgent()
    deps, events, bus = make_deps(agent)
    orchestrator = Orchestrator(deps)

    await bus.publish(
        Event(type="budget.exceeded", session_id="s", task_id="t", payload={"used": 10, "total": 10})
    )
    await asyncio.sleep(0.01)

    assert any(event.type == "orchestrator.escalated" for event in events)
    await orchestrator.close()


async def test_steer_budget_aborts_agent():
    agent = FakeAgent()
    deps, events, bus = make_deps(agent)
    orchestrator = Orchestrator(deps, max_steers_per_agent=1)

    alert = Event(
        type="monitor.alert",
        session_id="s",
        agent_id="a1",
        payload={"hook": "repeated_call", "level": "critical", "detail": "loop"},
    )
    await bus.publish(alert)
    await bus.publish(alert)
    await asyncio.sleep(0.01)

    assert len(agent.steers) == 1
    assert agent.aborted
    assert any(event.type == "orchestrator.cancelled" for event in events)
    await orchestrator.close()
