import asyncio
import sys
from pathlib import Path

from agentrt.config import AppConfig
from agentrt.models import Session, SessionStatus, TaskNode, TaskStatus
from agentrt.runtime.recovery import recover
from agentrt.server.app import AgentServer
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo

_CRASH_SCRIPT = r"""
import asyncio
import sys

from agentrt.events import Event
from agentrt.models import Session, TaskNode, TaskStatus
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo


async def main() -> None:
    db = Database(sys.argv[1])
    await db.connect()
    repo = Repo(db)
    await repo.upsert_session(Session(id="ses-crash", user_id="u1", workspace="."))
    await repo.upsert_task(
        "ses-crash",
        TaskNode(id="t1", graph_id="g1", title="crash", status=TaskStatus.EXECUTING),
    )
    await repo.append_event(
        Event(type="task.started", session_id="ses-crash", task_id="t1")
    )
    print("ready", flush=True)
    await asyncio.sleep(60)


asyncio.run(main())
"""


async def test_kill_keeps_committed_events(tmp_path: Path):
    db_path = tmp_path / "crash.sqlite3"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _CRASH_SCRIPT,
        str(db_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
        assert b"ready" in line
    finally:
        proc.kill()
        await proc.wait()

    await asyncio.sleep(0.2)
    db = Database(db_path)
    await db.connect()
    repo = Repo(db)
    try:
        events = await repo.all_events("ses-crash")
        assert any(event.type == "task.started" for event in events)

        report = await recover(repo)
        assert report.interrupted_tasks == 1
        task = await repo.get_task("t1")
        assert task is not None and task.status is TaskStatus.INTERRUPTED
        session = await repo.get_session("ses-crash")
        assert session is not None and session.status is SessionStatus.RUNNING
    finally:
        await db.close()


async def test_server_recovers_interrupted_task_on_start(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data")
    db = Database(config.db_path())
    await db.connect()
    repo = Repo(db)
    await repo.upsert_session(Session(id="ses1", user_id="u1", workspace=str(tmp_path)))
    await repo.upsert_task(
        "ses1",
        TaskNode(id="t1", graph_id="g1", title="running", status=TaskStatus.EXECUTING),
    )
    await db.close()

    server = AgentServer(config)
    await server.start()
    try:
        task = await server.repo.get_task("t1")
        assert task is not None and task.status is TaskStatus.INTERRUPTED
        events = await server.repo.all_events("ses1")
        assert any(event.type == "system.recovered" for event in events)
    finally:
        await server.close()
