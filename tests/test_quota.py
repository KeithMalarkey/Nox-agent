from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from agentrt.config import AppConfig, AuthConfig
from agentrt.models import Session
from agentrt.server.app import AgentServer, create_app


async def rpc(ws, request_id: int, method: str, params: dict | None = None) -> dict:
    await ws.send_json({"id": str(request_id), "method": method, "params": params or {}})
    while True:
        message = await ws.receive_json(timeout=10)
        if message.get("id") == str(request_id):
            return message


async def start(tmp_path: Path) -> tuple[AgentServer, TestClient]:
    config = AppConfig(data_dir=tmp_path / "data")
    config.auth = AuthConfig(
        required=True,
        tokens={"t": "alice"},
        tiers={"alice": "vip"},
        quota_tokens=50,
        vip_quota_tokens=100,
    )
    server = AgentServer(config)
    await server.start()
    client = TestClient(TestServer(create_app(server)))
    await client.start_server()
    return server, client


async def test_login_reports_tier_and_quota(tmp_path: Path):
    server, client = await start(tmp_path)
    ws = await client.ws_connect("/ws")
    try:
        login = await rpc(ws, 1, "auth.login", {"token": "t"})
        assert login["ok"]
        result = login["result"]
        assert result["tier"] == "vip"
        assert result["quota_tokens"] == 100
        assert result["used_tokens"] == 0
    finally:
        await ws.close()
        await client.close()
        await server.close()


async def test_session_budget_is_capped_by_remaining_quota(tmp_path: Path):
    server, client = await start(tmp_path)
    ws = await client.ws_connect("/ws")
    try:
        await rpc(ws, 1, "auth.login", {"token": "t"})
        await server.repo.upsert_session(
            Session(
                id="old",
                user_id="alice",
                workspace=str(tmp_path),
                budget_total=100,
                budget_used=60,
            )
        )
        created = await rpc(
            ws, 2, "session.create", {"workspace": str(tmp_path / "ws"), "budget": 80}
        )
        assert created["ok"]
        assert created["result"]["budget_total"] == 40
        assert created["result"]["tier"] == "vip"

        await server.repo.add_session_usage("old", 40)
        denied = await rpc(ws, 3, "session.create", {"workspace": str(tmp_path / "ws2")})
        assert not denied["ok"]
        assert denied["error"]["code"] == "QUOTA_EXCEEDED"
    finally:
        await ws.close()
        await client.close()
        await server.close()
