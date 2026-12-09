import asyncio
from pathlib import Path

from agentrt.events import Event, EventBus
from agentrt.llm.base import Usage
from agentrt.llm.fake import FakeLLM, FakeTurn, fake_call
from agentrt.models import TaskStatus
from agentrt.runtime.deps import RuntimeDeps
from agentrt.runtime.session import SessionRunner
from agentrt.tools.builtin import build_registry


def plan(goal: str) -> dict:
    return {"root": "a", "nodes": [{"id": "a", "title": "A", "goal": goal}]}


async def test_no_replan_when_budget_is_exhausted(tmp_path: Path):
    events: list[Event] = []
    bus = EventBus()

    async def handler(event: Event) -> None:
        events.append(event)

    bus.subscribe(handler)

    def factory(role: str):
        if role == "specs":
            return FakeLLM(
                [
                    FakeTurn(
                        tool_calls=[
                            fake_call(
                                "submit_spec",
                                requirements="do x",
                                checks=[{"id": "x", "kind": "file_exists", "path": "x.txt"}],
                            )
                        ],
                        usage=Usage(1000, 0),
                    )
                ]
            )
        if role == "decomposer":
            raise AssertionError("decomposer must not run after budget exhaustion")
        return FakeLLM([])

    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=factory,
        max_spec_retries=2,
    )
    runner = SessionRunner(
        deps,
        tmp_path / "ws",
        budget_total=10,
        max_concurrent=1,
        max_replans=1,
        enable_monitor=False,
    )
    await runner.start("do x", decompose=False)
    await asyncio.sleep(0.01)

    nodes = runner.table.all_nodes()
    assert len(nodes) == 1
    assert nodes[0].status is TaskStatus.FAILED
    assert nodes[0].attempts.get("replan", 0) == 0
    assert not any(event.type == "replan.requested" for event in events)


async def test_failed_task_is_replanned_once(tmp_path: Path):
    events: list[Event] = []
    bus = EventBus()

    async def handler(event: Event) -> None:
        events.append(event)

    bus.subscribe(handler)

    decomposer_calls = {"count": 0}

    spec_llm = FakeLLM(
        [
            FakeTurn(text="no spec"),
            FakeTurn(text="no spec"),
            FakeTurn(text="no spec"),
            FakeTurn(
                tool_calls=[
                    fake_call(
                        "submit_spec",
                        requirements="create a.txt",
                        checks=[{"id": "x", "kind": "file_exists", "path": "a.txt"}],
                    )
                ],
                usage=Usage(1, 1),
            ),
        ]
    )
    executor_llm = FakeLLM(
        [
            FakeTurn(tool_calls=[fake_call("fs.write", path="a.txt", content="x")], usage=Usage(1, 1)),
            FakeTurn(text="done", usage=Usage(1, 1)),
        ]
    )
    verifier_llm = FakeLLM(
        [
            FakeTurn(
                tool_calls=[fake_call("submit_verdict", checks=[{"id": "x", "ok": True}])],
                usage=Usage(1, 1),
            )
        ]
    )

    def factory(role: str):
        if role == "decomposer":
            decomposer_calls["count"] += 1
            goal = "do x" if decomposer_calls["count"] == 1 else "do x refined"
            return FakeLLM([FakeTurn(tool_calls=[fake_call("submit_plan", **plan(goal))])])
        if role == "specs":
            return spec_llm
        if role == "executor":
            return executor_llm
        return verifier_llm

    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=factory,
        max_spec_retries=2,
    )
    runner = SessionRunner(
        deps,
        tmp_path / "ws",
        max_concurrent=1,
        max_replans=1,
        enable_monitor=False,
    )
    session = await runner.start("do x")
    await asyncio.sleep(0.01)

    nodes = runner.table.all_nodes()
    assert len(nodes) == 1
    node = nodes[0]
    assert node.status is TaskStatus.DONE
    assert node.attempts.get("replan") == 1
    assert node.goal == "do x refined"
    assert decomposer_calls["count"] == 2

    types = [event.type for event in events]
    assert "replan.requested" in types
    assert "replan.completed" in types
    assert types[-1] == "session.closed"
    assert session.budget_used > 0
