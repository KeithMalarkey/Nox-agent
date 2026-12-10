from aiohttp import web
from aiohttp.test_utils import TestServer

from nox.config import GuardrailsConfig
from nox.guardrails.policy import PolicyEngine
from nox.tools.base import AllowAllPermissions, ToolContext
from nox.tools.builtin import web as web_tools


async def make_ctx(tmp_path, policy) -> ToolContext:
    return ToolContext(
        session_id="s",
        agent_id="a",
        role="executor",
        workspace=tmp_path,
        permissions=AllowAllPermissions(),
        policy=policy,
    )


async def test_fetch_truncates_large_bodies(tmp_path):
    async def big(_request: web.Request) -> web.Response:
        return web.Response(text="x" * (web_tools.MAX_BYTES + 1000))

    server = TestServer(web.Application())
    server.app.router.add_get("/big", big)
    await server.start_server()
    try:
        ctx = await make_ctx(
            tmp_path,
            PolicyEngine(GuardrailsConfig(allow_private_urls=True)),
        )
        result = await web_tools.web_fetch(
            {"url": str(server.make_url("/big"))},
            ctx,
        )
        assert result.ok, result.error
        assert result.truncated is True
        assert len(result.data["content"]) <= web_tools.MAX_CHARS + 20
    finally:
        await server.close()


async def test_fetch_rechecks_policy_on_redirect(tmp_path):
    class RedirectPolicy:
        def __init__(self) -> None:
            self.calls = 0

        def check_url(self, url: str) -> tuple[bool, str]:
            self.calls += 1
            if self.calls > 1:
                return False, "redirect target blocked"
            return True, ""

    async def redirect(_request: web.Request) -> web.Response:
        raise web.HTTPFound("/final")

    async def final(_request: web.Request) -> web.Response:
        return web.Response(text="should not be reached")

    policy = RedirectPolicy()
    server = TestServer(web.Application())
    server.app.router.add_get("/redirect", redirect)
    server.app.router.add_get("/final", final)
    await server.start_server()
    try:
        ctx = await make_ctx(tmp_path, policy)
        result = await web_tools.web_fetch(
            {"url": str(server.make_url("/redirect"))},
            ctx,
        )
        assert not result.ok
        assert "redirect target blocked" in (result.error or "")
        assert policy.calls >= 2
    finally:
        await server.close()
