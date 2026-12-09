import asyncio
from pathlib import Path

import pytest

from agentrt.config import AppConfig
from agentrt.events import Event, EventBus
from agentrt.llm.base import Usage
from agentrt.llm.fake import FakeLLM, FakeTurn, fake_call
from agentrt.models import Session, TaskGraph, TaskStatus
from agentrt.runtime.deps import RuntimeDeps
from agentrt.runtime.session import SessionRunner
from agentrt.server.app import AgentServer
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo
from agentrt.tools.builtin import build_registry


def graph_args() -> dict:
    return {
        "root": "a",
        "nodes": [
            {"id": "a", "title": "A", "goal": "write out.txt"},
            {"id": "b", "title": "B", "goal": "write out.txt", "deps": ["a"]},
        ],
    }


def fake_factory(role: str):
    checks = [{"id": "exists", "kind": "file_exists", "path": "out.txt"}]
    if role == "specs":
        return FakeLLM(
            [
                FakeTurn(tool_calls=[fake_call("submit_spec", requirements="write", checks=checks)], usage=Usage(1, 1)),
                FakeTurn(tool_calls=[fake_call("submit_spec", requirements="write", checks=checks)], usage=Usage(1, 1)),
            ]
        )
    if role == "executor":
        return FakeLLM(
            [
                FakeTurn(tool_calls=[fake_call("fs.write", path="out.txt", content="x")], usage=Usage(1, 1)),
                FakeTurn(text="done", usage=Usage(1, 1)),
                FakeTurn(tool_calls=[fake_call("fs.write", path="out.txt", content="y")], usage=Usage(1, 1)),
                FakeTurn(text="done", usage=Usage(1, 1)),
            ]
        )
    return FakeLLM(
        [
            FakeTurn(tool_calls=[fake_call("submit_verdict", checks=[{"id": "exists", "ok": True}])], usage=Usage(1, 1)),
            FakeTurn(tool_calls=[fake_call("submit_verdict", checks=[{"id": "exists", "ok": True}])], usage=Usage(1, 1)),
        ]
    )


async def test_resume_reruns_interrupted_tasks(tmp_path: Path):
    db = Database(tmp_path / "state.sqlite3")
    await db.connect()
    repo = Repo(db)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session = Session(id="ses1", user_id="u1", workspace=str(workspace))
    await repo.upsert_session(session)
    graph = TaskGraph.from_dict(graph_args())
    await repo.upsert_graph(session.id, graph)
    await repo.set_task_status("a", TaskStatus.EXECUTING)

    events: list[Event] = []
    bus = EventBus(sink=repo.append_event)

    async def handler(event: Event) -> None:
        events.append(event)

    bus.subscribe(handler)
    deps = RuntimeDeps(
        bus=bus,
        registry=build_registry(),
        llm_factory=fake_factory,
        repo=repo,
    )
    runner = SessionRunner(deps, workspace, session=session, close_session=True)
    await runner.resume()
    await asyncio.sleep(0.01)

    tasks = {task.id: task for task in await repo.list_tasks(session.id)}
    assert tasks["a"].status is TaskStatus.DONE
    assert tasks["b"].status is TaskStatus.DONE
    assert (workspace / "out.txt").exists()
    assert any(event.type == "session.resumed" for event in events)
    await db.close()


async def test_server_auto_resumes_on_start(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data")
    config.recovery.resume_on_start = True
    workspace = tmp_path / "ws"
    workspace.mkdir()

    db = Database(config.db_path())
    await db.connect()
    repo = Repo(db)
    session = Session(id="ses1", user_id="u1", workspace=str(workspace))
    await repo.upsert_session(session)
    graph = TaskGraph.from_dict(
        {"root": "a", "nodes": [{"id": "a", "title": "A", "goal": "write out.txt"}]}
    )
    await repo.upsert_graph(session.id, graph)
    await repo.set_task_status("a", TaskStatus.EXECUTING)
    await db.close()

    server = AgentServer(config, llm_factory=fake_factory)
    await server.start()
    try:
        for _ in range(100):
            task = await server.repo.get_task("a")
            if task is not None and task.status is TaskStatus.DONE:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("auto-resume did not finish")
        assert (workspace / "out.txt").exists()
    finally:
        await server.close()
