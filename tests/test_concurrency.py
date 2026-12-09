import asyncio
from pathlib import Path

from agentrt.events import EventBus
from agentrt.llm.base import Usage
from agentrt.llm.fake import FakeLLM, FakeTurn, fake_call
from agentrt.models import TaskStatus
from agentrt.runtime.deps import RuntimeDeps
from agentrt.runtime.session import SessionRunner
from agentrt.tools.builtin import build_registry


class Probe:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0

    def enter(self) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    def exit(self) -> None:
        self.active -= 1


class ProbeLLM(FakeLLM):
    def __init__(self, turns: list[FakeTurn], probe: Probe, delay: float = 0.02) -> None:
        super().__init__(turns)
        self.probe = probe
        self.delay = delay

    async def stream(self, messages, tools, model, **kwargs):
        self.probe.enter()
        try:
            await asyncio.sleep(self.delay)
            async for event in super().stream(messages, tools, model, **kwargs):
                yield event
        finally:
            self.probe.exit()


def plan_args() -> dict:
    return {
        "root": "a",
        "nodes": [
            {"id": "a", "title": "A", "goal": "create a.txt"},
            {"id": "b", "title": "B", "goal": "create b.txt"},
        ],
    }


def build_factory(probe: Probe):
    def factory(role: str):
        if role == "decomposer":
            return ProbeLLM(
                [FakeTurn(tool_calls=[fake_call("submit_plan", **plan_args())], usage=Usage(1, 1))],
                probe,
            )
        if role == "specs":
            return ProbeLLM(
                [
                    FakeTurn(
                        tool_calls=[
                            fake_call(
                                "submit_spec",
                                requirements="create a file",
                                checks=[{"id": "x", "kind": "file_exists", "path": "a.txt"}],
                            )
                        ],
                        usage=Usage(1, 1),
                    )
                ],
                probe,
            )
        if role == "executor":
            return ProbeLLM(
                [
                    FakeTurn(
                        tool_calls=[fake_call("fs.write", path="a.txt", content="x")],
                        usage=Usage(1, 1),
                    ),
                    FakeTurn(text="done", usage=Usage(1, 1)),
                ],
                probe,
            )
        return ProbeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("submit_verdict", checks=[{"id": "x", "ok": True}])],
                    usage=Usage(1, 1),
                )
            ],
            probe,
        )

    return factory


async def test_independent_tasks_run_concurrently(tmp_path: Path):
    probe = Probe()
    bus = EventBus()
    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=build_factory(probe),
    )
    runner = SessionRunner(
        deps,
        tmp_path / "ws",
        max_concurrent=2,
        enable_monitor=False,
    )
    session = await runner.start("create two files")

    assert session.status.value == "closed"
    nodes = runner.table.all_nodes()
    assert len(nodes) == 2
    assert all(node.status is TaskStatus.DONE for node in nodes)
    assert probe.max_active >= 2
