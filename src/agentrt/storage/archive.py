"""Session archival and event compaction."""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite

from .db import Database
from .repo import Repo

_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  seq            INTEGER PRIMARY KEY,
  event_id       TEXT UNIQUE NOT NULL,
  session_id     TEXT NOT NULL,
  task_id        TEXT,
  agent_id       TEXT,
  type           TEXT NOT NULL,
  ts             INTEGER NOT NULL,
  correlation_id TEXT,
  payload_json   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS metadata (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


async def archive_session(
    db: Database,
    repo: Repo,
    session_id: str,
    *,
    archive_dir: Path | None = None,
    delete_events: bool = True,
) -> Path:
    session = await repo.get_session(session_id)
    if session is None:
        raise ValueError(f"unknown session: {session_id}")
    events = await repo.all_events(session_id)

    directory = Path(archive_dir) if archive_dir else db.path.parent / "archives"
    directory.mkdir(parents=True, exist_ok=True)
    archive_path = directory / f"session_{session_id}.sqlite3"

    archive = await aiosqlite.connect(str(archive_path))
    try:
        await archive.executescript(_ARCHIVE_SCHEMA)
        await archive.execute("DELETE FROM events")
        await archive.executemany(
            """
            INSERT OR REPLACE INTO events
              (seq, event_id, session_id, task_id, agent_id, type, ts, correlation_id, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    event.seq,
                    event.event_id,
                    event.session_id,
                    event.task_id,
                    event.agent_id,
                    event.type,
                    event.ts,
                    event.correlation_id,
                    json.dumps(event.payload, ensure_ascii=False),
                )
                for event in events
            ],
        )
        await archive.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('session', ?)",
            (json.dumps(session.to_dict(), ensure_ascii=False),),
        )
        await archive.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('event_count', ?)",
            (str(len(events)),),
        )
        await archive.commit()
    finally:
        await archive.close()

    if delete_events:
        await repo.delete_session_events(session_id)
    await repo.mark_session_archived(session_id, str(archive_path))
    return archive_path


async def compact_session(repo: Repo, session_id: str, *, max_payload_chars: int = 4000) -> int:
    """Replace oversized event payloads with a truncated summary. Returns changed count."""
    changed = 0
    for event in await repo.all_events(session_id):
        text = json.dumps(event.payload, ensure_ascii=False)
        if len(text) <= max_payload_chars:
            continue
        if event.seq is None:
            continue
        await repo.update_event_payload(
            event.seq,
            {"_compacted": True, "summary": text[:max_payload_chars]},
        )
        changed += 1
    return changed
