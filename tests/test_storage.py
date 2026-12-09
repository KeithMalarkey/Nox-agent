from pathlib import Path

from agentrt.events import Event
from agentrt.models import Session, SessionStatus, TaskGraph
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo


async def make_repo(tmp_path: Path) -> tuple[Database, Repo]:
    db = Database(tmp_path / "test.sqlite3")
    await db.connect()
    return db, Repo(db)


async def test_event_append_is_idempotent(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    event = Event(type="task.created", session_id="ses1", task_id="t1", payload={"x": 1})
    first = await repo.append_event(event)
    second = await repo.append_event(event)
    assert first == second
    events = await repo.recent_events("ses1")
    assert len(events) == 1
    assert events[0].payload == {"x": 1}
    await db.close()


async def test_session_roundtrip(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    session = Session(id="ses1", user_id="u1", workspace=str(tmp_path / "ws"), budget_total=1000)
    await repo.upsert_session(session)
    loaded = await repo.get_session("ses1")
    assert loaded is not None
    assert loaded.user_id == "u1"
    assert loaded.status is SessionStatus.RUNNING

    await repo.add_session_usage("ses1", 42)
    loaded = await repo.get_session("ses1")
    assert loaded is not None and loaded.budget_used == 42
    await db.close()


async def test_task_graph_roundtrip(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    graph = TaskGraph.from_dict(
        {
            "id": "g1",
            "root": "a",
            "nodes": [
                {"id": "a", "title": "A"},
                {"id": "b", "title": "B", "deps": ["a"]},
            ],
        }
    )
    await repo.upsert_graph("ses1", graph)
    table = await repo.load_task_table("ses1")
    assert len(table.graphs) == 1
    loaded = table.graphs[0]
    assert loaded.root == "a"
    assert set(loaded.nodes) == {"a", "b"}
    assert loaded.edges["b"] == ["a"]
    await db.close()
