"""WebSocket server: sessions, runs, subscriptions, permissions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from ..agent.loop import AgentOptions
from ..config import AppConfig
from ..events import Event, EventBus, new_id, now_ms
from ..guardrails.policy import PolicyEngine
from ..llm.base import LLMClient
from ..llm.openai import OpenAICompatibleClient
from ..models import Session, SessionStatus, TaskStatus
from ..runtime.budget import BudgetLedger, TokenBucket
from ..runtime.deps import RuntimeDeps
from ..runtime.global_scheduler import GlobalScheduler
from ..runtime.recovery import recover
from ..runtime.session import SessionRunner
from ..sandbox.base import Sandbox
from ..sandbox.docker import remove_containers
from ..sandbox.factory import create_sandbox
from ..storage.archive import archive_session, compact_session
from ..storage.db import Database
from ..storage.repo import Repo
from ..tools.builtin import build_registry
from ..tools.registry import ToolRegistry
from .connection import ClientConnection
from .permissions import BusPermissionBroker
from .protocol import RpcError

log = logging.getLogger(__name__)

LLMFactory = Callable[[str], LLMClient]
SandboxFactory = Callable[[str, Any, Any], Sandbox]


@dataclass
class Run:
    run_id: str
    session_id: str
    runner: SessionRunner
    deps: RuntimeDeps
    task: asyncio.Task[Any]


class AgentServer:
    def __init__(
        self,
        config: AppConfig,
        *,
        llm_factory: LLMFactory | None = None,
        sandbox_factory: SandboxFactory | None = None,
        registry: ToolRegistry | None = None,
    ) -> None:
        self.config = config
        self.db = Database(config.db_path())
        self.repo = Repo(self.db)
        self.bus = EventBus()
        self.registry = registry or build_registry()
        self.llm_factory = llm_factory or (lambda role: OpenAICompatibleClient(config.llm))
        self._sandbox_override = sandbox_factory
        self.policy = PolicyEngine(config.guardrails)
        self.sessions: dict[str, Session] = {}
        self.runs: dict[str, Run] = {}
        self.brokers: dict[str, list[BusPermissionBroker]] = {}
        self.connections: set[ClientConnection] = set()
        self._active_sessions: set[str] = set()
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self.rate_limiter = (
            TokenBucket(
                config.budget.rate_burst_tokens,
                config.budget.rate_tokens_per_sec,
            )
            if config.budget.rate_tokens_per_sec > 0
            and config.budget.rate_burst_tokens > 0
            else None
        )
        self.scheduler = GlobalScheduler(
            max_concurrent=config.scheduler.max_concurrent,
            reserved_normal=config.scheduler.reserved_normal,
        )

    # --------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self.config.sandbox.backend != "docker" and self.config.server.host not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise RuntimeError(
                "refusing to expose a local sandbox on a non-loopback address; "
                "set [sandbox].backend = \"docker\" or bind to 127.0.0.1"
            )
        await self.db.connect()
        await self.repo.expire_budget_reservations()
        self.bus.set_sink(self.repo.append_event)
        report = await recover(
            self.repo,
            bus=self.bus,
            cleanup_containers=self._cleanup_containers,
        )
        if report.sessions:
            log.info(
                "recovered %d session(s), %d interrupted task(s), %d container(s) removed",
                len(report.sessions),
                report.interrupted_tasks,
                report.removed_containers,
            )
            if self.config.recovery.resume_on_start:
                for session_id in report.sessions:
                    try:
                        await self._start_resume(session_id)
                    except Exception:
                        log.exception("auto-resume failed for %s", session_id)

    async def _start_resume(self, session_id: str) -> dict[str, Any]:
        session = await self._require_session(session_id)
        if session.id in self._active_sessions:
            raise RpcError("CONFLICT", "session already has an active run")
        deps = self._make_deps(session)
        runner = SessionRunner(
            deps,
            session.workspace,
            session=session,
            close_session=False,
            announce_session=False,
            scheduler=self.scheduler,
            tier=session.tier,
        )
        run_id = new_id("run")

        async def run_main() -> None:
            try:
                await runner.resume()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("resume failed: %s", run_id)

        task = asyncio.create_task(run_main())
        run = Run(
            run_id=run_id,
            session_id=session.id,
            runner=runner,
            deps=deps,
            task=task,
        )
        self._track_run(run)
        return {"run_id": run_id, "session_id": session.id, "resumed": True}

    def _track_run(self, run: Run) -> None:
        self.runs[run.run_id] = run
        self._active_sessions.add(run.session_id)
        run.task.add_done_callback(lambda _task: self._on_run_done(run))

    def _on_run_done(self, run: Run) -> None:
        self.runs.pop(run.run_id, None)
        if not any(item.session_id == run.session_id for item in self.runs.values()):
            self._active_sessions.discard(run.session_id)
        cleanup = asyncio.create_task(self._close_run_broker(run))
        self._cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._cleanup_tasks.discard)

    async def _close_run_broker(self, run: Run) -> None:
        broker = run.deps.permissions
        close = getattr(broker, "close", None)
        if close is None:
            return
        brokers = self.brokers.get(run.session_id, [])
        if broker in brokers:
            brokers.remove(broker)
        if not brokers:
            self.brokers.pop(run.session_id, None)
        await close()

    async def _cleanup_containers(self, session_id: str) -> int:
        tasks = await self.repo.list_tasks(session_id)
        task_ids = [task.id for task in tasks if task.status is TaskStatus.INTERRUPTED]
        return await remove_containers(task_ids)

    async def close(self) -> None:
        tasks = []
        for run in list(self.runs.values()):
            run.task.cancel()
            tasks.append(run.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._cleanup_tasks:
            await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
            self._cleanup_tasks.clear()
        for brokers in list(self.brokers.values()):
            for broker in list(brokers):
                await broker.close()
        self.brokers.clear()
        self.runs.clear()
        self._active_sessions.clear()
        await self.bus.close()
        await self.db.close()

    # ---------------------------------------------------------------- dispatch
    async def dispatch(
        self, conn: ClientConnection, method: str, params: dict[str, Any]
    ) -> Any:
        if method == "ping":
            return {"ts": now_ms()}
        if method == "auth.login":
            return await self.rpc_auth_login(conn, params)
        if self.config.auth.required and conn.user_id is None:
            raise RpcError("UNAUTHORIZED", "login required")
        handler = getattr(self, "rpc_" + method.replace(".", "_"), None)
        if handler is None:
            raise RpcError("NOT_FOUND", f"unknown method: {method}")
        return await handler(conn, params)

    # -------------------------------------------------------------------- auth
    async def rpc_auth_login(self, conn: ClientConnection, params: dict[str, Any]) -> dict[str, Any]:
        token = str(params.get("token") or "")
        if self.config.auth.required:
            user_id = self.config.auth.tokens.get(token)
            if not user_id:
                raise RpcError("UNAUTHORIZED", "invalid token")
        else:
            # In auth-off mode, arbitrary token strings must not become user ids.
            # Only explicitly configured tokens are trusted; everything else is
            # the local development user.
            user_id = self.config.auth.tokens.get(token) or "local"
        tier = self.config.auth.tiers.get(user_id, "normal")
        quota = (
            self.config.auth.vip_quota_tokens
            if tier == "vip"
            else self.config.auth.quota_tokens
        )
        user = await self.repo.ensure_user(user_id, tier, quota)
        conn.user_id = user_id
        conn.tier = tier
        return {
            "user_id": user_id,
            "tier": tier,
            "quota_tokens": user["quota_tokens"],
            "used_tokens": await self.repo.user_usage(user_id),
            "auth_required": self.config.auth.required,
        }

    # ---------------------------------------------------------------- sessions
    async def rpc_session_create(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._create_session(conn, params)
        return session.to_dict()

    async def _create_session(self, conn: ClientConnection, params: dict[str, Any]) -> Session:
        workspace = Path(params.get("workspace") or Path.cwd()).expanduser().resolve()
        allowed, reason = self.policy.check_workspace(workspace)
        if not allowed:
            raise RpcError("FORBIDDEN", reason)
        workspace.mkdir(parents=True, exist_ok=True)
        user_id = conn.user_id or "local"
        tier = conn.tier or "normal"
        user = await self.repo.get_user(user_id)
        if user is None:
            quota = (
                self.config.auth.vip_quota_tokens
                if tier == "vip"
                else self.config.auth.quota_tokens
            )
            user = await self.repo.ensure_user(user_id, tier, quota)
        used = await self.repo.user_usage(user_id)
        requested = int(params.get("budget") or user["quota_tokens"])
        session = Session(
            id=new_id("ses"),
            user_id=user_id,
            workspace=str(workspace),
            tier=tier,
            budget_total=requested,
        )
        granted = await self.repo.create_session_with_quota(
            session, int(user["quota_tokens"])
        )
        if granted is None:
            raise RpcError(
                "QUOTA_EXCEEDED",
                f"user {user_id} has used/reserved {used}/{user['quota_tokens']} tokens",
            )
        self.sessions[session.id] = session
        await self.bus.publish(
            Event(
                type="session.created",
                session_id=session.id,
                source="server",
                payload={
                    "workspace": str(workspace),
                    "user_id": session.user_id,
                    "tier": tier,
                    "budget_total": granted,
                    "quota_used": used,
                },
            )
        )
        return session

    async def rpc_session_list(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        sessions = await self.repo.list_sessions(conn.user_id)
        return [session.to_dict() for session in sessions]

    async def rpc_session_resume(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._require_session(str(params.get("session_id") or ""), conn)
        result: dict[str, Any] = {"session": session.to_dict()}
        if params.get("subscribe", True):
            result["subscription"] = await conn.subscribe(
                {
                    "session_id": session.id,
                    "from_seq": int(params.get("from_seq") or 0),
                }
            )
        return result

    async def rpc_session_close(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._require_session(str(params.get("session_id") or ""), conn)
        await self._cancel_session_runs(session.id)
        for broker in list(self.brokers.pop(session.id, [])):
            await broker.close()
        session.status = SessionStatus.CLOSED
        session.updated_at = now_ms()
        await self.repo.upsert_session(session)
        await self.bus.publish(
            Event(
                type="session.closed",
                session_id=session.id,
                payload={"reason": "client", "tokens": session.budget_used},
            )
        )
        if self.config.recovery.archive_on_close:
            try:
                path = await archive_session(self.db, self.repo, session.id)
                log.info("archived session %s -> %s", session.id, path)
            except Exception:
                log.exception("archive failed for %s", session.id)
        return {"closed": True, "session_id": session.id}

    async def rpc_run_resume(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = str(params.get("session_id") or "")
        if not session_id:
            raise RpcError("BAD_REQUEST", "session_id is required")
        await self._require_session(session_id, conn)
        return await self._start_resume(session_id)

    async def rpc_session_archive(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._require_session(str(params.get("session_id") or ""), conn)
        if session.id in self._active_sessions or any(
            run.session_id == session.id for run in self.runs.values()
        ):
            raise RpcError("CONFLICT", "cannot archive a session with running tasks")
        path = await archive_session(self.db, self.repo, session.id)
        session.archived = True
        session.archive_path = str(path)
        return {"archive_path": str(path)}

    async def rpc_session_compact(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session = await self._require_session(str(params.get("session_id") or ""), conn)
        changed = await compact_session(
            self.repo,
            session.id,
            max_payload_chars=int(params.get("max_payload_chars") or 4000),
        )
        return {"compacted": changed}

    async def _require_session(
        self, session_id: str, conn: ClientConnection | None = None
    ) -> Session:
        session = self.sessions.get(session_id) or await self.repo.get_session(session_id)
        if session is None:
            raise RpcError("NOT_FOUND", f"unknown session: {session_id}")
        if conn is not None and session.user_id != (conn.user_id or "local"):
            raise RpcError("FORBIDDEN", "session belongs to another user")
        self.sessions[session_id] = session
        return session

    async def _run_owned(self, run: Run, conn: ClientConnection) -> bool:
        session = self.sessions.get(run.session_id) or await self.repo.get_session(run.session_id)
        if session is not None:
            self.sessions[run.session_id] = session
        return session is not None and session.user_id == (conn.user_id or "local")

    async def _cancel_session_runs(self, session_id: str) -> int:
        cancelled = 0
        tasks: list[asyncio.Task[Any]] = []
        for run in list(self.runs.values()):
            if run.session_id != session_id:
                continue
            for agent in list(run.deps.active_agents.values()):
                agent.abort()
            run.task.cancel()
            tasks.append(run.task)
            cancelled += 1
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return cancelled

    # ------------------------------------------------------------------- tasks
    async def rpc_task_submit(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        goal = str(params.get("goal") or "").strip()
        if not goal:
            raise RpcError("BAD_REQUEST", "goal is required")
        session_id = str(params.get("session_id") or "")
        if session_id:
            session = await self._require_session(session_id, conn)
        else:
            session = await self._create_session(conn, params)
        if session.status is SessionStatus.CLOSED:
            raise RpcError("CONFLICT", "session is closed")
        if session.id in self._active_sessions:
            raise RpcError("CONFLICT", "session already has an active run")

        deps = self._make_deps(session)
        runner = SessionRunner(
            deps,
            session.workspace,
            session=session,
            close_session=False,
            announce_session=False,
            max_concurrent=int(params.get("max_concurrent") or 2),
            max_replans=int(params.get("max_replans") or 1),
            scheduler=self.scheduler,
            tier=session.tier,
        )
        run_id = new_id("run")

        async def run_main() -> None:
            try:
                await runner.start(goal, decompose=bool(params.get("decompose", True)))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("run failed: %s", run_id)

        task = asyncio.create_task(run_main())
        run = Run(
            run_id=run_id,
            session_id=session.id,
            runner=runner,
            deps=deps,
            task=task,
        )
        self._track_run(run)
        return {
            "run_id": run_id,
            "session_id": session.id,
            "goal": goal,
            "decompose": bool(params.get("decompose", True)),
        }

    async def rpc_task_cancel(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        run_id = str(params.get("run_id") or "")
        session_id = str(params.get("session_id") or "")
        target_session = session_id
        if not target_session and run_id:
            run = self.runs.get(run_id)
            if run is not None:
                target_session = run.session_id
        if target_session:
            await self._require_session(target_session, conn)
        cancelled = 0
        tasks: list[asyncio.Task[Any]] = []
        for run in list(self.runs.values()):
            if run_id and run.run_id != run_id:
                continue
            if session_id and run.session_id != session_id:
                continue
            if not await self._run_owned(run, conn):
                continue
            for agent in list(run.deps.active_agents.values()):
                agent.abort()
            run.task.cancel()
            tasks.append(run.task)
            cancelled += 1
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return {"cancelled": cancelled}

    async def rpc_task_list(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        session_id = str(params.get("session_id") or "")
        if not session_id:
            raise RpcError("BAD_REQUEST", "session_id is required")
        await self._require_session(session_id, conn)
        tasks = await self.repo.list_tasks(session_id)
        return [task.to_dict() for task in tasks]

    async def rpc_task_show(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        task_id = str(params.get("task_id") or "")
        task = await self.repo.get_task(task_id)
        if task is None:
            raise RpcError("NOT_FOUND", f"unknown task: {task_id}")
        owner_session = await self.repo.task_session_id(task_id)
        if owner_session:
            await self._require_session(owner_session, conn)
        artifacts = await self.repo.list_artifacts(task_id)
        return {"task": task.to_dict(), "artifacts": artifacts}

    # ------------------------------------------------------------------ steer
    async def rpc_user_steer(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        text = str(params.get("text") or "").strip()
        if not text:
            raise RpcError("BAD_REQUEST", "text is required")
        agent_id = str(params.get("agent_id") or "")
        session_id = str(params.get("session_id") or "")
        run_id = str(params.get("run_id") or "")
        if session_id:
            await self._require_session(session_id, conn)
        if run_id:
            run = self.runs.get(run_id)
            if run is not None:
                await self._require_session(run.session_id, conn)
        steered = 0
        for run in list(self.runs.values()):
            if run_id and run.run_id != run_id:
                continue
            if session_id and run.session_id != session_id:
                continue
            if not await self._run_owned(run, conn):
                continue
            if agent_id:
                agent = run.deps.active_agents.get(agent_id)
                if agent is not None:
                    agent.steer(text)
                    steered += 1
            else:
                for agent in list(run.deps.active_agents.values()):
                    agent.steer(text)
                    steered += 1
        return {"steered": steered, "reason": None if steered else "no active agent"}

    async def rpc_user_follow_up(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        return {"queued": 0, "reason": "follow-up queue is not wired yet"}

    # -------------------------------------------------------------- permission
    async def rpc_permission_respond(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        permission_id = str(params.get("permission_id") or params.get("request_id") or "")
        if not permission_id:
            raise RpcError("BAD_REQUEST", "permission_id is required")
        approved = bool(params.get("approved"))
        permission = await self.repo.get_permission(permission_id)
        if permission is None:
            raise RpcError("NOT_FOUND", f"unknown permission: {permission_id}")
        session_id = str(permission.get("session_id") or "")
        if session_id:
            await self._require_session(session_id, conn)
        resolved = False
        for broker in list(self.brokers.get(session_id, [])):
            if broker.resolve(permission_id, approved):
                resolved = True
        return {"permission_id": permission_id, "resolved": resolved}

    # ------------------------------------------------------------- subscribing
    async def rpc_subscribe(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = str(params.get("session_id") or "")
        if not session_id:
            raise RpcError("BAD_REQUEST", "session_id is required")
        await self._require_session(session_id, conn)
        return await conn.subscribe(params)

    async def rpc_unsubscribe(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        return await conn.unsubscribe(params)

    # ------------------------------------------------------------------ config
    async def rpc_config_get(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "models": asdict(self.config.models),
            "agent": asdict(self.config.agent),
            "sandbox": asdict(self.config.sandbox),
            "budget": asdict(self.config.budget),
            "scheduler": asdict(self.config.scheduler),
            "recovery": asdict(self.config.recovery),
        }

    async def rpc_config_set(
        self, conn: ClientConnection, params: dict[str, Any]
    ) -> dict[str, Any]:
        models = params.get("models")
        if isinstance(models, dict):
            for role, model in models.items():
                if hasattr(self.config.models, role) and isinstance(model, str):
                    setattr(self.config.models, role, model)
        return {"models": asdict(self.config.models)}

    # ---------------------------------------------------------------- internals
    def _make_deps(self, session: Session) -> RuntimeDeps:
        def make_sandbox(
            session_id: str, task: Any, spec: Any, *, suffix: str = ""
        ) -> Sandbox:
            if self._sandbox_override is not None:
                return self._sandbox_override(session_id, task, spec)
            return create_sandbox(
                self.config.sandbox,
                session.workspace,
                f"{task.id}{suffix}",
                session_id,
            )

        def sandbox_factory(session_id: str, task: Any, spec: Any) -> Sandbox:
            return make_sandbox(session_id, task, spec)

        def checker_sandbox_factory(session_id: str, task: Any, spec: Any) -> Sandbox:
            return make_sandbox(session_id, task, spec, suffix="-check")

        broker = BusPermissionBroker(
            self.bus,
            self.repo,
            session.id,
            timeout=float(self.config.hooks.permission_timeout_seconds),
        )
        self.brokers.setdefault(session.id, []).append(broker)
        return RuntimeDeps(
            bus=self.bus,
            registry=self.registry,
            llm_factory=self.llm_factory,
            models=self.config.models,
            repo=self.repo,
            permissions=broker,
            budget=BudgetLedger(self.repo),
            rate_limiter=self.rate_limiter,
            budget_ttl_ms=self.config.budget.reservation_ttl_seconds * 1000,
            sandbox_factory=sandbox_factory,
            checker_sandbox_factory=checker_sandbox_factory,
            snapshot_checker_workspace=self.config.sandbox.snapshot_checker_workspace,
            options=AgentOptions(
                max_turns=self.config.agent.max_turns,
                max_tool_calls_per_turn=self.config.agent.max_tool_calls_per_turn,
                keep_turns=self.config.agent.keep_turns,
                max_context_chars=self.config.agent.max_context_chars,
                max_output_tokens=self.config.agent.max_output_tokens,
                compact_threshold=self.config.agent.compact_threshold,
                max_tool_output_chars=self.config.agent.max_tool_output_chars,
            ),
            max_executor_retries=3,
            max_spec_retries=2,
            max_depth=self.config.max_depth(),
            default_image=self.config.sandbox.default_image,
            task_token_budget=self.config.budget.task_tokens,
            policy=self.policy,
        )


# -------------------------------------------------------------------- aiohttp
SERVER_KEY: web.AppKey[AgentServer] = web.AppKey("server", AgentServer)


def create_app(server: AgentServer) -> web.Application:
    app = web.Application()
    app[SERVER_KEY] = server

    async def health(request: web.Request) -> web.Response:
        return web.json_response(
            {"ok": True, "sessions": len(server.sessions), "runs": len(server.runs)}
        )

    async def websocket(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        connection = ClientConnection(server, ws)
        server.connections.add(connection)
        try:
            await connection.run()
        finally:
            server.connections.discard(connection)
        return ws

    app.router.add_get("/health", health)
    app.router.add_get("/ws", websocket)
    return app


def run_server(config: AppConfig) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = AgentServer(config)
    app = create_app(server)

    async def startup(_: web.Application) -> None:
        await server.start()

    async def cleanup(_: web.Application) -> None:
        await server.close()

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    web.run_app(app, host=config.server.host, port=config.server.port)
