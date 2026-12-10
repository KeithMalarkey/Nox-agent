import asyncio
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from nox.config import AppConfig, AuthConfig, SandboxConfig
from nox.events import Event, EventBus
from nox.llm.base import Usage
from nox.llm.fake import FakeLLM, FakeTurn, fake_call
from nox.server.app import AgentServer, create_app
from nox.server.permissions import BusPermissionBroker
from nox.storage.db import Database
from nox.storage.repo import Repo


async def rpc(ws, request_id: int, method: str, params: dict | None = None) -> dict:
    await ws.send_json({"id": str(request_id), "method": method, "params": params or {}})
    while True:
        message = await ws.receive_json(timeout=10)
        if message.get("id") == str(request_id):
            return message


async def rpc_with_events(
    ws, request_id: int, method: str, params: dict | None = None
) -> tuple[dict, list[dict]]:
    await ws.send_json({"id": str(request_id), "method": method, "params": params or {}})
    events: list[dict] = []
    while True:
        message = await ws.receive_json(timeout=10)
        if message.get("id") == str(request_id):
            return message, events
        if message.get("type") == "event":
            events.append(message["event"])


async def start_server(tmp_path: Path, fakes: dict[str, FakeLLM], *, auth_required: bool = False):
    config = AppConfig(data_dir=tmp_path / "data")
    config.sandbox = SandboxConfig(backend="local")
    config.auth = AuthConfig(required=auth_required, tokens={"secret": "alice"})
    server = AgentServer(config, llm_factory=lambda role: fakes[role])
    await server.start()
    client = TestClient(TestServer(create_app(server)))
    await client.start_server()
    return server, client


def ring_fakes() -> dict[str, FakeLLM]:
    checks = [{"id": "exists", "kind": "file_exists", "path": "hello.py"}]
    return {
        "specs": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[
                        fake_call("submit_spec", requirements="create hello.py", checks=checks)
                    ],
                    usage=Usage(1, 1),
                )
            ]
        ),
        "executor": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("fs.write", path="hello.py", content="print('hi')\n")],
                    usage=Usage(1, 1),
                ),
                FakeTurn(text="done", usage=Usage(1, 1)),
            ]
        ),
        "verifier": FakeLLM(
            [
                FakeTurn(
                    tool_calls=[fake_call("submit_verdict", checks=[{"id": "exists", "ok": True}])],
                    usage=Usage(1, 1),
                )
            ]
        ),
    }


async def test_auth_and_unauthorized(tmp_path: Path):
    server, client = await start_server(tmp_path, {}, auth_required=True)
    ws = await client.ws_connect("/ws")
    try:
        assert (await rpc(ws, 1, "ping"))["ok"]
        denied = await rpc(ws, 2, "session.create", {})
        assert not denied["ok"] and denied["error"]["code"] == "UNAUTHORIZED"

        bad = await rpc(ws, 3, "auth.login", {"token": "bad"})
        assert not bad["ok"]

        login = await rpc(ws, 4, "auth.login", {"token": "secret"})
        assert login["ok"] and login["result"]["user_id"] == "alice"

        created = await rpc(ws, 5, "session.create", {"workspace": str(tmp_path / "ws")})
        assert created["ok"] and created["result"]["status"] == "running"
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_task_submit_and_event_stream(tmp_path: Path):
    server, client = await start_server(tmp_path, ring_fakes())
    ws = await client.ws_connect("/ws")
    try:
        await rpc(ws, 1, "auth.login", {"token": ""})
        session = (await rpc(ws, 2, "session.create", {"workspace": str(tmp_path / "ws")}))[
            "result"
        ]
        session_id = session["id"]

        subscribed = await rpc(ws, 3, "subscribe", {"session_id": session_id, "from_seq": 0})
        assert subscribed["ok"]

        submitted = await rpc(
            ws,
            4,
            "task.submit",
            {"session_id": session_id, "goal": "create hello.py", "decompose": False},
        )
        assert submitted["ok"]

        completed = False
        for _ in range(200):
            frame = await ws.receive_json(timeout=10)
            if frame.get("type") != "event":
                continue
            event = frame["event"]
            if event["type"] == "task.completed":
                completed = True
                break
        assert completed

        await asyncio.sleep(0.1)
        tasks = (await rpc(ws, 5, "task.list", {"session_id": session_id}))["result"]
        assert len(tasks) == 1
        assert tasks[0]["status"] == "done"
        assert (Path(session["workspace"]) / "hello.py").exists()
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_subscribe_replays_old_events(tmp_path: Path):
    server, client = await start_server(tmp_path, {})
    ws = await client.ws_connect("/ws")
    try:
        await rpc(ws, 1, "auth.login", {"token": ""})
        session = (await rpc(ws, 2, "session.create", {"workspace": str(tmp_path / "ws")}))[
            "result"
        ]
        await server.bus.publish(
            Event(
                type="task.created",
                session_id=session["id"],
                task_id="t-replay",
                payload={"title": "replayed"},
            )
        )
        subscribed, replayed_events = await rpc_with_events(
            ws, 3, "subscribe", {"session_id": session["id"], "from_seq": 0}
        )
        assert subscribed["result"]["replayed"] >= 2  # session.created + task.created
        assert any(event["type"] == "task.created" for event in replayed_events)
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_session_ownership_is_enforced(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data")
    config.auth = AuthConfig(
        required=True,
        tokens={"ta": "alice", "tb": "bob"},
    )
    server = AgentServer(config)
    await server.start()
    client = TestClient(TestServer(create_app(server)))
    await client.start_server()
    ws_a = await client.ws_connect("/ws")
    ws_b = await client.ws_connect("/ws")
    try:
        assert (await rpc(ws_a, 1, "auth.login", {"token": "ta"}))["ok"]
        assert (await rpc(ws_b, 1, "auth.login", {"token": "tb"}))["ok"]
        session = (
            await rpc(ws_a, 2, "session.create", {"workspace": str(tmp_path / "ws")})
        )["result"]

        for request_id, method, params in [
            (3, "session.resume", {"session_id": session["id"]}),
            (4, "task.list", {"session_id": session["id"]}),
            (5, "subscribe", {"session_id": session["id"]}),
            (6, "session.close", {"session_id": session["id"]}),
        ]:
            denied = await rpc(ws_b, request_id, method, params)
            assert not denied["ok"], method
            assert denied["error"]["code"] == "FORBIDDEN", method
    finally:
        await ws_a.close()
        await ws_b.close()
        await client.close()
        await server.close()


async def test_local_sandbox_cannot_be_exposed_on_non_loopback(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data")
    config.server.host = "0.0.0.0"
    config.sandbox.backend = "local"
    server = AgentServer(config)
    with pytest.raises(RuntimeError, match="local sandbox"):
        await server.start()


async def test_auth_off_does_not_trust_arbitrary_tokens(tmp_path: Path):
    server, client = await start_server(tmp_path, {}, auth_required=False)
    ws = await client.ws_connect("/ws")
    try:
        login = await rpc(ws, 1, "auth.login", {"token": "alice"})
        assert login["ok"]
        assert login["result"]["user_id"] == "local"
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_completed_run_is_cleaned_up_and_session_can_be_archived(tmp_path: Path):
    server, client = await start_server(tmp_path, ring_fakes())
    ws = await client.ws_connect("/ws")
    try:
        await rpc(ws, 1, "auth.login", {"token": ""})
        session = (await rpc(ws, 2, "session.create", {"workspace": str(tmp_path / "ws")}))[
            "result"
        ]
        session_id = session["id"]
        await rpc(ws, 3, "subscribe", {"session_id": session_id, "from_seq": 0})
        submitted = await rpc(
            ws,
            4,
            "task.submit",
            {"session_id": session_id, "goal": "create hello.py", "decompose": False},
        )
        assert submitted["ok"]

        for _ in range(200):
            if not any(run.session_id == session_id for run in server.runs.values()):
                break
            await asyncio.sleep(0.01)
        assert not any(run.session_id == session_id for run in server.runs.values())
        assert session_id not in server._active_sessions

        archived = await rpc(ws, 5, "session.archive", {"session_id": session_id})
        assert archived["ok"]
        assert archived["result"]["archive_path"]
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_workspace_root_is_enforced(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    config = AppConfig(data_dir=tmp_path / "data")
    config.guardrails.workspace_root = str(root)
    server = AgentServer(config)
    await server.start()
    client = TestClient(TestServer(create_app(server)))
    await client.start_server()
    ws = await client.ws_connect("/ws")
    try:
        await rpc(ws, 1, "auth.login", {"token": ""})
        denied = await rpc(
            ws, 2, "session.create", {"workspace": str(tmp_path / "outside")}
        )
        assert not denied["ok"] and denied["error"]["code"] == "FORBIDDEN"

        allowed = await rpc(
            ws, 3, "session.create", {"workspace": str(root / "inside")}
        )
        assert allowed["ok"]
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_permission_broker_approve_and_timeout(tmp_path: Path):
    db = Database(tmp_path / "perm.sqlite3")
    await db.connect()
    repo = Repo(db)
    bus = EventBus(sink=repo.append_event)
    requested: list[Event] = []

    async def handler(event: Event) -> None:
        requested.append(event)

    bus.subscribe(handler, types=["permission.requested"])
    broker = BusPermissionBroker(bus, repo, "ses1", timeout=1)

    task = asyncio.create_task(broker.request("network", {"url": "https://example.com"}))
    for _ in range(50):
        if requested:
            break
        await asyncio.sleep(0.01)
    assert requested
    permission_id = requested[0].payload["permission_id"]
    assert broker.resolve(permission_id, True)
    assert await task is True

    denied = await broker.request("network", {"url": "https://example.com"}, timeout=0.05)
    assert denied is False

    await broker.close()
    await bus.close()
    await db.close()
