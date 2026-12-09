import asyncio
from pathlib import Path

from nox.events import Event, EventBus
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn, fake_call
from nox.models import SessionStatus, TaskStatus
from nox.runtime.deps import RuntimeDeps
from nox.runtime.session import SessionRunner
from nox.storage.db import Database
from nox.storage.repo import Repo
from nox.tools.builtin import build_registry


def plan_args() -> dict:
    return {
        "root": "a",
        "nodes": [
            {"id": "a", "title": "A", "goal": "create a.txt"},
            {"id": "b", "title": "B", "goal": "create b.txt", "deps": ["a"]},
        ],
    }


async def make_deps(tmp_path: Path, fakes: dict[str, FakeLLM], events: list[Event]):
    db = Database(tmp_path / "state.sqlite3")
    await db.connect()
    repo = Repo(db)
    bus = EventBus(sink=repo.append_event)
    bus.subscribe(lambda event: _collect(events, event))
    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=lambda role: fakes[role],
        repo=repo,
    )
    return db, repo, deps


async def _collect(events: list[Event], event: Event) -> None:
    events.append(event)


def two_task_fakes(pass_verdict: bool = True) -> dict[str, FakeLLM]:
    return {
        "decomposer": FakeLLM(
            [FakeTurn(tool_calls=[fake_call("submit_plan", **plan_args())], usage=Usage(5, 5))]
        ),
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="create file",
                            checks=[{"id": "x", "kind": "file_exists", "path": "a.txt"}],
                        )
                    ],
                    usage=Usage(5, 5),
                ),
                FakeTurn(
                    tool_calls=[
                        fake_call(
                            "submit_spec",
                            requirements="create file",
                            checks=[{"id": "x", "kind": "file_exists", "path": "b.txt"}],
                        )
                    ],
                    usage=Usage(5, 5),
                ),
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(tool_calls=[fake_call("fs.write", path="a.txt", content="a")], usage=Usage(5, 5)),
                FakeTurn(text="a done", usage=Usage(5, 5)),
                FakeTurn(tool_calls=[fake_call("fs.write", path="b.txt", content="b")], usage=Usage(5, 5)),
                FakeTurn(text="b done", usage=Usage(5, 5)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("submit_verdict", checks=[{"id": "x", "ok": pass_verdict}])],
                    usage=Usage(5, 5),
                ),
                FakeTurn(
                    tool_calls=[fake_call("submit_verdict", checks=[{"id": "x", "ok": pass_verdict}])],
                    usage=Usage(5, 5),
                ),
            ]
        ),
    }


async def test_session_runs_dag_in_dependency_order(tmp_path: Path):
    events: list[Event] = []
    db, repo, deps = await make_deps(tmp_path, two_task_fakes(), events)
    workspace = tmp_path / "ws"
    runner = SessionRunner(deps, workspace, budget_total=100_000)
    session = await runner.start("create two files")
    await asyncio.sleep(0.01)

    assert session.status is SessionStatus.CLOSED
    tasks = await repo.list_tasks(session.id)
    assert len(tasks) == 2
    assert all(task.status is TaskStatus.DONE for task in tasks)
    assert (workspace / "a.txt").exists()
    assert (workspace / "b.txt").exists()

    table = await repo.load_task_table(session.id)
    graph = table.graphs[0]
    ids_by_title = {node.title: node.id for node in graph.nodes.values()}
    assert graph.edges[ids_by_title["B"]] == [ids_by_title["A"]]

    types = [event.type for event in events]
    assert types.count("task.completed") == 2
    assert "session.created" in types
    assert "task.decomposed" in types
    assert types[-1] == "session.closed"

    agents = await repo.list_agents(session.id)
    assert len(agents) >= 7  # decomposer + 2 tasks x (specs, executor, verifier)
    await db.close()


async def test_failed_task_blocks_downstream(tmp_path: Path):
    events: list[Event] = []
    fakes = two_task_fakes()
    fakes["specs"] = FakeLLM(
        [FakeTurn(text="no spec"), FakeTurn(text="no spec"), FakeTurn(text="no spec")]
    )
    db, repo, deps = await make_deps(tmp_path, fakes, events)
    runner = SessionRunner(deps, tmp_path / "ws", budget_total=100_000)
    session = await runner.start("create two files")
    await asyncio.sleep(0.01)

    tasks = {task.id: task for task in await repo.list_tasks(session.id)}
    by_title = {task.title: task for task in tasks.values()}
    assert by_title["A"].status is TaskStatus.FAILED
    assert by_title["B"].status is TaskStatus.BLOCKED
    assert session.status is SessionStatus.CLOSED

    types = [event.type for event in events]
    assert "task.failed" in types
    assert types[-1] == "session.closed"
    await db.close()
