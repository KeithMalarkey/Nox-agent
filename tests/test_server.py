import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from agentrt.config import AppConfig, AuthConfig, SandboxConfig
from agentrt.events import Event, EventBus
from agentrt.llm.base import Usage
from agentrt.llm.fake import FakeLLM, FakeTurn, fake_call
from agentrt.server.app import AgentServer, create_app
from agentrt.server.permissions import BusPermissionBroker
from agentrt.storage.db import Database
from agentrt.storage.repo import Repo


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
