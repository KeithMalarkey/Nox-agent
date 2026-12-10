"""Repository: all SQL lives here."""

from __future__ import annotations

import asyncio
import json

from ..events import Event, new_id, now_ms
from ..models import (
    Artifact,
    Session,
    SessionStatus,
    Spec,
    TaskGraph,
    TaskKind,
    TaskNode,
    TaskStatus,
    TaskTable,
)
from .db import Database


def _json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class Repo:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ events
    async def append_event(self, event: Event) -> int:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT OR IGNORE INTO events
                  (event_id, session_id, task_id, agent_id, type, ts, correlation_id, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.session_id,
                    event.task_id,
                    event.agent_id,
                    event.type,
                    event.ts,
                    event.correlation_id,
                    _json(event.payload),
                ),
            )
            await conn.commit()
            cur = await conn.execute("SELECT seq FROM events WHERE event_id = ?", (event.event_id,))
            row = await cur.fetchone()
            if row is None:  # pragma: no cover
                raise RuntimeError("event insert failed")
            return int(row["seq"])

    async def recent_events(self, session_id: str, from_seq: int = 0, limit: int = 1000) -> list[Event]:
        conn = self.db.get()
        cur = await conn.execute(
            """
            SELECT seq, event_id, type, ts, session_id, task_id, agent_id,
                   correlation_id, payload_json
            FROM events WHERE session_id = ? AND seq > ?
            ORDER BY seq ASC LIMIT ?
            """,
            (session_id, from_seq, limit),
        )
        rows = await cur.fetchall()
        out: list[Event] = []
        for row in rows:
            out.append(
                Event(
                    type=row["type"],
                    session_id=row["session_id"],
                    payload=json.loads(row["payload_json"]),
                    event_id=row["event_id"],
                    ts=row["ts"],
                    task_id=row["task_id"],
                    agent_id=row["agent_id"],
                    correlation_id=row["correlation_id"],
                    seq=row["seq"],
                )
            )
        return out

    async def all_events(self, session_id: str) -> list[Event]:
        conn = self.db.get()
        cur = await conn.execute(
            """
            SELECT seq, event_id, type, ts, session_id, task_id, agent_id,
                   correlation_id, payload_json
            FROM events WHERE session_id = ?
            ORDER BY seq ASC
            """,
            (session_id,),
        )
        rows = await cur.fetchall()
        return [
            Event(
                type=row["type"],
                session_id=row["session_id"],
                payload=json.loads(row["payload_json"]),
                event_id=row["event_id"],
                ts=row["ts"],
                task_id=row["task_id"],
                agent_id=row["agent_id"],
                correlation_id=row["correlation_id"],
                seq=row["seq"],
            )
            for row in rows
        ]

    async def update_event_payload(self, seq: int, payload: dict) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE events SET payload_json = ? WHERE seq = ?",
                (_json(payload), seq),
            )
            await conn.commit()

    async def delete_session_events(self, session_id: str) -> int:
        async with self._lock:
            conn = self.db.get()
            cur = await conn.execute("DELETE FROM events WHERE session_id = ?", (session_id,))
            await conn.commit()
            return cur.rowcount or 0

    async def prune_session_events(self, session_id: str, keep_last: int = 500) -> int:
        async with self._lock:
            conn = self.db.get()
            cur = await conn.execute(
                """
                DELETE FROM events
                WHERE session_id = ?
                  AND seq NOT IN (
                    SELECT seq FROM events WHERE session_id = ? ORDER BY seq DESC LIMIT ?
                  )
                  AND type NOT LIKE 'task.%'
                  AND type NOT LIKE 'session.%'
                """,
                (session_id, session_id, keep_last),
            )
            await conn.commit()
            return cur.rowcount or 0

    async def mark_session_archived(self, session_id: str, archive_path: str) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE sessions SET archived = 1, archive_path = ?, updated_at = ? WHERE id = ?",
                (archive_path, now_ms(), session_id),
            )
            await conn.commit()

    # ------------------------------------------------------------------- users
    async def ensure_user(
        self, user_id: str, tier: str = "normal", quota_tokens: int = 500_000
    ) -> dict:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT OR IGNORE INTO users (id, tier, quota_tokens, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, tier, quota_tokens, now_ms()),
            )
            await conn.execute(
                "UPDATE users SET tier = ?, quota_tokens = ? WHERE id = ?",
                (tier, quota_tokens, user_id),
            )
            await conn.commit()
        user = await self.get_user(user_id)
        assert user is not None
        return user

    async def get_user(self, user_id: str) -> dict | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def user_usage(self, user_id: str) -> int:
        conn = self.db.get()
        cur = await conn.execute(
            "SELECT COALESCE(SUM(budget_used), 0) AS used FROM sessions WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
        return int(row["used"]) if row else 0

    async def upsert_session(self, session: Session) -> None:
        async with self._lock:
            conn = self.db.get()
            await self._upsert_session(conn, session)
            await conn.commit()

    async def _upsert_session(self, conn, session: Session) -> None:
        await conn.execute(
            """
            INSERT INTO sessions
              (id, user_id, workspace, tier, status, budget_total, budget_used,
               archived, archive_path, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              user_id = excluded.user_id,
              workspace = excluded.workspace,
              tier = excluded.tier,
              status = excluded.status,
              budget_total = excluded.budget_total,
              budget_used = excluded.budget_used,
              archived = excluded.archived,
              archive_path = excluded.archive_path,
              updated_at = excluded.updated_at
            """,
            (
                session.id,
                session.user_id,
                session.workspace,
                session.tier,
                session.status.value,
                session.budget_total,
                session.budget_used,
                int(session.archived),
                session.archive_path,
                session.created_at,
                session.updated_at,
            ),
        )

    async def create_session_with_quota(
        self, session: Session, quota_tokens: int
    ) -> int | None:
        """Atomically reserve budget for a new session.

        Running sessions reserve their full budget_total; closed sessions only
        count budget_used. Returns the granted budget, or None if quota is full.
        """
        async with self._lock:
            conn = self.db.get()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(
                        budget_used + CASE WHEN status = 'running' THEN budget_total ELSE 0 END
                    ), 0) AS reserved
                    FROM sessions WHERE user_id = ?
                    """,
                    (session.user_id,),
                )
                row = await cur.fetchone()
                reserved = int(row["reserved"]) if row else 0
                remaining = quota_tokens - reserved
                if remaining <= 0:
                    await conn.rollback()
                    return None
                session.budget_total = min(session.budget_total, remaining)
                await self._upsert_session(conn, session)
                await conn.commit()
                return session.budget_total
            except Exception:
                await conn.rollback()
                raise

    async def get_session(self, session_id: str) -> Session | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,))
        row = await cur.fetchone()
        return self._row_to_session(row) if row else None

    async def list_sessions(self, user_id: str | None = None) -> list[Session]:
        conn = self.db.get()
        if user_id:
            cur = await conn.execute(
                "SELECT * FROM sessions WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
            )
        else:
            cur = await conn.execute("SELECT * FROM sessions ORDER BY created_at DESC")
        return [self._row_to_session(r) for r in await cur.fetchall()]

    async def list_sessions_by_status(self, status: SessionStatus) -> list[Session]:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM sessions WHERE status = ?", (status.value,))
        return [self._row_to_session(r) for r in await cur.fetchall()]

    async def set_session_status(self, session_id: str, status: SessionStatus) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                (status.value, now_ms(), session_id),
            )
            await conn.commit()

    async def add_session_usage(self, session_id: str, tokens: int) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE sessions SET budget_used = budget_used + ?, updated_at = ? WHERE id = ?",
                (tokens, now_ms(), session_id),
            )
            await conn.commit()

    # ------------------------------------------------------------------ graphs
    async def upsert_graph(self, session_id: str, graph: TaskGraph) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO task_graphs (id, session_id, root_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET root_id = excluded.root_id
                """,
                (graph.id, session_id, graph.root, now_ms()),
            )
            for node in graph.nodes.values():
                await self._upsert_task(conn, session_id, node)
            for node_id, deps in graph.edges.items():
                for dep in deps:
                    await conn.execute(
                        "INSERT OR IGNORE INTO task_edges (graph_id, node_id, dep_id) VALUES (?, ?, ?)",
                        (graph.id, node_id, dep),
                    )
            await conn.commit()

    async def _upsert_task(self, conn, session_id: str, node: TaskNode) -> None:
        await conn.execute(
            """
            INSERT INTO tasks
              (id, session_id, graph_id, parent_id, title, goal, kind, status, priority,
               depth, image, spec_json, attempts_json, budget_used, container_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              title = excluded.title,
              goal = excluded.goal,
              kind = excluded.kind,
              status = excluded.status,
              priority = excluded.priority,
              depth = excluded.depth,
              image = excluded.image,
              spec_json = excluded.spec_json,
              attempts_json = excluded.attempts_json,
              budget_used = excluded.budget_used,
              container_id = excluded.container_id,
              updated_at = excluded.updated_at
            """,
            (
                node.id,
                session_id,
                node.graph_id,
                node.parent_id,
                node.title,
                node.goal,
                node.kind.value,
                node.status.value,
                node.priority,
                node.depth,
                node.image,
                _json(node.spec.to_dict()) if node.spec else None,
                _json(node.attempts),
                node.budget_used,
                node.container_id,
                node.created_at,
                node.updated_at,
            ),
        )

    async def upsert_task(self, session_id: str, node: TaskNode) -> None:
        async with self._lock:
            conn = self.db.get()
            node.updated_at = now_ms()
            await self._upsert_task(conn, session_id, node)
            await conn.commit()

    async def get_task(self, task_id: str) -> TaskNode | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
        row = await cur.fetchone()
        return self._row_to_task(row) if row else None

    async def task_session_id(self, task_id: str) -> str | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT session_id FROM tasks WHERE id = ?", (task_id,))
        row = await cur.fetchone()
        return row["session_id"] if row else None

    async def list_tasks(self, session_id: str) -> list[TaskNode]:
        conn = self.db.get()
        cur = await conn.execute(
            "SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at ASC", (session_id,)
        )
        return [self._row_to_task(r) for r in await cur.fetchall()]

    async def list_agents(self, session_id: str) -> list[dict]:
        conn = self.db.get()
        cur = await conn.execute(
            "SELECT * FROM agents WHERE session_id = ? ORDER BY created_at ASC", (session_id,)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def upsert_agent(
        self,
        *,
        agent_id: str,
        session_id: str,
        task_id: str | None,
        role: str,
        model: str | None,
        status: str,
    ) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO agents (id, session_id, task_id, role, model, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  task_id = excluded.task_id,
                  model = excluded.model,
                  status = excluded.status
                """,
                (agent_id, session_id, task_id, role, model, status, now_ms()),
            )
            await conn.commit()

    async def mark_agents_lost(self, session_id: str) -> int:
        async with self._lock:
            conn = self.db.get()
            cur = await conn.execute(
                "UPDATE agents SET status = 'lost' WHERE session_id = ? AND status = 'running'",
                (session_id,),
            )
            await conn.commit()
            return cur.rowcount or 0

    async def set_task_status(self, task_id: str, status: TaskStatus) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status.value, now_ms(), task_id),
            )
            await conn.commit()

    async def load_task_table(self, session_id: str) -> TaskTable:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM task_graphs WHERE session_id = ?", (session_id,))
        graph_rows = await cur.fetchall()
        table = TaskTable(session_id=session_id)
        for grow in graph_rows:
            graph = TaskGraph(id=grow["id"], root=grow["root_id"])
            tcur = await conn.execute("SELECT * FROM tasks WHERE graph_id = ?", (grow["id"],))
            for trow in await tcur.fetchall():
                node = self._row_to_task(trow)
                graph.nodes[node.id] = node
            ecur = await conn.execute("SELECT node_id, dep_id FROM task_edges WHERE graph_id = ?", (grow["id"],))
            for erow in await ecur.fetchall():
                graph.edges.setdefault(erow["node_id"], []).append(erow["dep_id"])
            table.graphs.append(graph)
        return table

    # ---------------------------------------------------------------- messages
    async def add_message(
        self,
        *,
        session_id: str,
        agent_id: str,
        role: str,
        content: object,
        task_id: str | None = None,
        turn: int | None = None,
    ) -> str:
        message_id = new_id("msg")
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO messages (id, session_id, task_id, agent_id, turn, role, content_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, session_id, task_id, agent_id, turn, role, _json(content), now_ms()),
            )
            await conn.commit()
        return message_id

    async def list_messages(self, agent_id: str, limit: int = 500) -> list[dict]:
        conn = self.db.get()
        cur = await conn.execute(
            "SELECT * FROM messages WHERE agent_id = ? ORDER BY created_at ASC LIMIT ?",
            (agent_id, limit),
        )
        rows = await cur.fetchall()
        return [
            {
                "id": row["id"],
                "session_id": row["session_id"],
                "task_id": row["task_id"],
                "agent_id": row["agent_id"],
                "turn": row["turn"],
                "role": row["role"],
                "content": json.loads(row["content_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # --------------------------------------------------------------- artifacts
    async def add_artifact(self, artifact: Artifact, *, session_id: str, task_id: str) -> str:
        artifact_id = new_id("art")
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO artifacts (id, session_id, task_id, path, sha256, size, kind, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    session_id,
                    task_id,
                    artifact.path,
                    artifact.sha256,
                    artifact.size,
                    artifact.kind,
                    now_ms(),
                ),
            )
            await conn.commit()
        return artifact_id

    async def list_artifacts(self, task_id: str) -> list[dict]:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM artifacts WHERE task_id = ?", (task_id,))
        return [dict(r) for r in await cur.fetchall()]

    # ------------------------------------------------------------- permissions
    async def create_permission(
        self,
        *,
        session_id: str,
        kind: str,
        request: dict,
        task_id: str | None = None,
        expires_at: int | None = None,
    ) -> str:
        permission_id = new_id("perm")
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO permissions
                  (id, session_id, task_id, kind, request_json, response, status, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, 'pending', ?, ?)
                """,
                (permission_id, session_id, task_id, kind, _json(request), expires_at, now_ms()),
            )
            await conn.commit()
        return permission_id

    async def resolve_permission(self, permission_id: str, approved: bool, response: str = "") -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE permissions SET status = 'resolved', response = ? WHERE id = ?",
                ("approved" if approved else "denied", permission_id),
            )
            await conn.commit()

    async def get_permission(self, permission_id: str) -> dict | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM permissions WHERE id = ?", (permission_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ alerts
    async def add_alert(
        self,
        *,
        session_id: str,
        hook: str,
        level: str,
        payload: dict,
        task_id: str | None = None,
        agent_id: str | None = None,
    ) -> str:
        alert_id = new_id("alert")
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO alerts (id, session_id, task_id, agent_id, hook, level, payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (alert_id, session_id, task_id, agent_id, hook, level, _json(payload), now_ms()),
            )
            await conn.commit()
        return alert_id

    # ------------------------------------------------------------------ budget
    async def ensure_budget_account(
        self, scope: str, limit_tokens: int, used_tokens: int = 0
    ) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO budget_accounts
                  (scope, limit_tokens, used_tokens, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                  limit_tokens = excluded.limit_tokens,
                  used_tokens = MAX(budget_accounts.used_tokens, excluded.used_tokens),
                  updated_at = excluded.updated_at
                """,
                (
                    scope,
                    max(0, int(limit_tokens)),
                    max(0, int(used_tokens)),
                    now_ms(),
                ),
            )
            await conn.commit()

    async def reserve_budget(
        self,
        *,
        session_id: str,
        task_id: str | None,
        agent_id: str | None,
        amount: int,
        limits: dict[str, int],
        ttl_ms: int = 600_000,
    ) -> dict | None:
        """Atomically reserve tokens across all scopes or return None."""
        amount = max(1, int(amount))
        now = now_ms()
        scopes = sorted(limits)
        reservation_id = new_id("bres")
        async with self._lock:
            conn = self.db.get()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                for scope in scopes:
                    limit = max(0, int(limits[scope]))
                    await conn.execute(
                        """
                        INSERT INTO budget_accounts
                          (scope, limit_tokens, used_tokens, reserved_tokens, updated_at)
                        VALUES (?, ?, 0, 0, ?)
                        ON CONFLICT(scope) DO UPDATE SET
                          limit_tokens = excluded.limit_tokens,
                          updated_at = excluded.updated_at
                        """,
                        (scope, limit, now),
                    )
                    cur = await conn.execute(
                        "SELECT used_tokens, reserved_tokens, limit_tokens "
                        "FROM budget_accounts WHERE scope = ?",
                        (scope,),
                    )
                    row = await cur.fetchone()
                    assert row is not None
                    if (
                        int(row["used_tokens"])
                        + int(row["reserved_tokens"])
                        + amount
                        > int(row["limit_tokens"])
                    ):
                        await conn.rollback()
                        return None
                for scope in scopes:
                    await conn.execute(
                        "UPDATE budget_accounts SET reserved_tokens = reserved_tokens + ?, "
                        "updated_at = ? WHERE scope = ?",
                        (amount, now, scope),
                    )
                await conn.execute(
                    """
                    INSERT INTO budget_reservations
                      (id, session_id, task_id, agent_id, amount, scopes_json,
                       status, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        reservation_id,
                        session_id,
                        task_id,
                        agent_id,
                        amount,
                        _json(scopes),
                        now + max(1, ttl_ms),
                        now,
                    ),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return {"id": reservation_id, "amount": amount, "scopes": scopes}

    async def settle_budget(self, reservation_id: str, actual_tokens: int) -> dict | None:
        actual = max(0, int(actual_tokens))
        async with self._lock:
            conn = self.db.get()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    "SELECT * FROM budget_reservations WHERE id = ?", (reservation_id,)
                )
                row = await cur.fetchone()
                if row is None or row["status"] != "active":
                    await conn.rollback()
                    return None
                amount = int(row["amount"])
                scopes = json.loads(row["scopes_json"])
                for scope in scopes:
                    await conn.execute(
                        "UPDATE budget_accounts SET "
                        "reserved_tokens = MAX(0, reserved_tokens - ?), "
                        "used_tokens = used_tokens + ?, updated_at = ? "
                        "WHERE scope = ?",
                        (amount, actual, now_ms(), scope),
                    )
                await conn.execute(
                    "UPDATE budget_reservations SET status = 'settled', actual_tokens = ? "
                    "WHERE id = ?",
                    (actual, reservation_id),
                )
                overrun: list[str] = []
                for scope in scopes:
                    cur = await conn.execute(
                        "SELECT used_tokens, limit_tokens FROM budget_accounts WHERE scope = ?",
                        (scope,),
                    )
                    account = await cur.fetchone()
                    if account is not None and int(account["used_tokens"]) > int(
                        account["limit_tokens"]
                    ):
                        overrun.append(scope)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return {"id": reservation_id, "actual": actual, "overrun": overrun}

    async def release_budget(self, reservation_id: str) -> bool:
        async with self._lock:
            conn = self.db.get()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    "SELECT * FROM budget_reservations WHERE id = ?", (reservation_id,)
                )
                row = await cur.fetchone()
                if row is None or row["status"] != "active":
                    await conn.rollback()
                    return False
                for scope in json.loads(row["scopes_json"]):
                    await conn.execute(
                        "UPDATE budget_accounts SET "
                        "reserved_tokens = MAX(0, reserved_tokens - ?), updated_at = ? "
                        "WHERE scope = ?",
                        (int(row["amount"]), now_ms(), scope),
                    )
                await conn.execute(
                    "UPDATE budget_reservations SET status = 'released' WHERE id = ?",
                    (reservation_id,),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return True

    async def expire_budget_reservations(self, now: int | None = None) -> int:
        """Expire stale reservations. Unknown usage is charged conservatively."""
        now = now or now_ms()
        expired = 0
        async with self._lock:
            conn = self.db.get()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cur = await conn.execute(
                    "SELECT * FROM budget_reservations "
                    "WHERE status = 'active' AND expires_at <= ?",
                    (now,),
                )
                rows = await cur.fetchall()
                for row in rows:
                    amount = int(row["amount"])
                    for scope in json.loads(row["scopes_json"]):
                        await conn.execute(
                            "UPDATE budget_accounts SET "
                            "reserved_tokens = MAX(0, reserved_tokens - ?), "
                            "used_tokens = used_tokens + ?, updated_at = ? "
                            "WHERE scope = ?",
                            (amount, amount, now, scope),
                        )
                    await conn.execute(
                        "UPDATE budget_reservations SET status = 'expired', "
                        "actual_tokens = ? WHERE id = ?",
                        (amount, row["id"]),
                    )
                    expired += 1
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return expired

    # ------------------------------------------------------------- checkpoints
    async def save_checkpoint(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str | None,
        role: str | None,
        turn: int | None,
        payload: dict,
    ) -> str:
        checkpoint_id = new_id("ckpt")
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                """
                INSERT INTO checkpoints
                  (id, session_id, task_id, agent_id, role, turn, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint_id,
                    session_id,
                    task_id,
                    agent_id,
                    role,
                    turn,
                    _json(payload),
                    now_ms(),
                ),
            )
            await conn.commit()
        return checkpoint_id

    async def latest_checkpoint(
        self, task_id: str, role: str | None = None
    ) -> dict | None:
        conn = self.db.get()
        if role is None:
            cur = await conn.execute(
                "SELECT * FROM checkpoints WHERE task_id = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            )
        else:
            cur = await conn.execute(
                "SELECT * FROM checkpoints WHERE task_id = ? AND role = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (task_id, role),
            )
        row = await cur.fetchone()
        if row is None:
            return None
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json"))
        return data

    # ---------------------------------------------------------------- actions
    async def get_action(self, action_id: str) -> dict | None:
        conn = self.db.get()
        cur = await conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,))
        row = await cur.fetchone()
        if row is None:
            return None
        data = dict(row)
        data["args"] = json.loads(data.pop("args_json"))
        raw_result = data.pop("result_json")
        data["result"] = json.loads(raw_result) if raw_result else None
        return data

    async def start_action(
        self,
        *,
        action_id: str,
        session_id: str,
        task_id: str | None,
        agent_id: str | None,
        tool: str,
        args: dict,
    ) -> dict | None:
        """Record an action start. Returns a succeeded prior result if replayable."""
        async with self._lock:
            conn = self.db.get()
            cur = await conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,))
            row = await cur.fetchone()
            if row is not None and row["status"] == "succeeded":
                data = dict(row)
                data["args"] = json.loads(data.pop("args_json"))
                raw_result = data.pop("result_json")
                data["result"] = json.loads(raw_result) if raw_result else None
                return data
            now = now_ms()
            await conn.execute(
                """
                INSERT INTO actions
                  (id, session_id, task_id, agent_id, tool, args_json, status,
                   result_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'started', NULL, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  status = 'started',
                  updated_at = excluded.updated_at
                """,
                (
                    action_id,
                    session_id,
                    task_id,
                    agent_id,
                    tool,
                    _json(args),
                    now,
                    now,
                ),
            )
            await conn.commit()
        return None

    async def finish_action(
        self, action_id: str, result: dict, *, ok: bool
    ) -> None:
        async with self._lock:
            conn = self.db.get()
            await conn.execute(
                "UPDATE actions SET status = ?, result_json = ?, updated_at = ? "
                "WHERE id = ?",
                ("succeeded" if ok else "failed", _json(result), now_ms(), action_id),
            )
            await conn.commit()

    async def mark_actions_unknown(self, session_id: str) -> int:
        async with self._lock:
            conn = self.db.get()
            cur = await conn.execute(
                "UPDATE actions SET status = 'unknown', updated_at = ? "
                "WHERE session_id = ? AND status = 'started'",
                (now_ms(), session_id),
            )
            await conn.commit()
            return cur.rowcount or 0

    async def list_actions(self, task_id: str) -> list[dict]:
        conn = self.db.get()
        cur = await conn.execute(
            "SELECT * FROM actions WHERE task_id = ? ORDER BY created_at ASC",
            (task_id,),
        )
        out = []
        for row in await cur.fetchall():
            data = dict(row)
            data["args"] = json.loads(data.pop("args_json"))
            raw_result = data.pop("result_json")
            data["result"] = json.loads(raw_result) if raw_result else None
            out.append(data)
        return out

    # ------------------------------------------------------------------ helpers
    def _row_to_session(self, row) -> Session:
        return Session(
            id=row["id"],
            user_id=row["user_id"],
            workspace=row["workspace"],
            tier=row["tier"],
            status=SessionStatus(row["status"]),
            budget_total=row["budget_total"],
            budget_used=row["budget_used"],
            archived=bool(row["archived"]),
            archive_path=row["archive_path"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _row_to_task(self, row) -> TaskNode:
        spec = Spec.from_dict(json.loads(row["spec_json"])) if row["spec_json"] else None
        attempts = json.loads(row["attempts_json"]) if row["attempts_json"] else {}
        return TaskNode(
            id=row["id"],
            graph_id=row["graph_id"],
            parent_id=row["parent_id"],
            title=row["title"],
            goal=row["goal"] or "",
            kind=TaskKind(row["kind"]),
            status=TaskStatus(row["status"]),
            priority=row["priority"],
            depth=row["depth"],
            image=row["image"],
            spec=spec,
            attempts=attempts,
            budget_used=row["budget_used"],
            container_id=row["container_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
