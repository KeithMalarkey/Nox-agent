from pathlib import Path

from agentrt.models import Session, SessionStatus, TaskNode, TaskStatus
from agentrt.runtime.recovery import recover
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo


async def test_recovery_marks_in_flight_tasks(tmp_path: Path):
    db = Database(tmp_path / "test.sqlite3")
    await db.connect()
    repo = Repo(db)

    await repo.upsert_session(
        Session(id="ses1", user_id="u1", workspace=str(tmp_path / "ws"))
    )
    await repo.upsert_task(
        "ses1",
        TaskNode(
            id="t1",
            graph_id="g1",
            title="running task",
            status=TaskStatus.EXECUTING,
        ),
    )

    report = await recover(repo)
    assert report.interrupted_tasks == 1
    assert report.sessions == ["ses1"]

    task = await repo.get_task("t1")
    assert task is not None and task.status is TaskStatus.INTERRUPTED
    session = await repo.get_session("ses1")
    assert session is not None and session.status is SessionStatus.RUNNING
    await db.close()
