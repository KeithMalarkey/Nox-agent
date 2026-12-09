"""SQLite connection management."""

from __future__ import annotations

from pathlib import Path

import aiosqlite


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.conn: aiosqlite.Connection | None = None

    async def connect(self) -> aiosqlite.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA synchronous = FULL")
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA busy_timeout = 5000")
        self.conn = conn
        await self._migrate()
        return conn

    async def _migrate(self) -> None:
        assert self.conn is not None
        sql = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
        await self.conn.executescript(sql)
        cur = await self.conn.execute("PRAGMA table_info(sessions)")
        columns = {row[1] for row in await cur.fetchall()}
        additions = {
            "tier": "TEXT NOT NULL DEFAULT 'normal'",
            "archived": "INTEGER NOT NULL DEFAULT 0",
            "archive_path": "TEXT",
        }
        for name, ddl in additions.items():
            if name not in columns:
                await self.conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} {ddl}")
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    def get(self) -> aiosqlite.Connection:
        if self.conn is None:
            raise RuntimeError("database is not connected")
        return self.conn
