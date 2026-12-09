from pathlib import Path

import aiosqlite

from agentrt.events import Event
from agentrt.models import Session
from agentrt.storage.archive import archive_session, compact_session
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo


async def make_repo(tmp_path: Path) -> tuple[Database, Repo]:
    db = Database(tmp_path / "main.sqlite3")
    await db.connect()
    repo = Repo(db)
    await repo.upsert_session(Session(id="ses1", user_id="u1", workspace=str(tmp_path)))
    return db, repo


async def test_archive_moves_events_and_marks_session(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    for index in range(3):
        await repo.append_event(
            Event(type="task.created", session_id="ses1", payload={"index": index})
        )

    archive_path = await archive_session(db, repo, "ses1")
    assert archive_path.exists()
    assert (await repo.all_events("ses1")) == []

    session = await repo.get_session("ses1")
    assert session is not None and session.archived
    assert session.archive_path == str(archive_path)

    archive = await aiosqlite.connect(str(archive_path))
    try:
        cur = await archive.execute("SELECT COUNT(*) FROM events")
        row = await cur.fetchone()
        assert row[0] == 3
    finally:
        await archive.close()
    await db.close()


async def test_compact_truncates_large_payloads(tmp_path: Path):
    db, repo = await make_repo(tmp_path)
    await repo.append_event(
        Event(type="tool.completed", session_id="ses1", payload={"data": "x" * 5000})
    )
    changed = await compact_session(repo, "ses1", max_payload_chars=100)
    assert changed == 1

    events = await repo.all_events("ses1")
    assert events[0].payload["_compacted"] is True
    assert len(events[0].payload["summary"]) == 100
    await db.close()
