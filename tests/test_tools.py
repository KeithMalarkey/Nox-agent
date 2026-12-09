from pathlib import Path

from agentrt.tools.base import AllowAllPermissions, ToolContext
from agentrt.tools.builtin import build_registry


def make_ctx(workspace: Path) -> ToolContext:
    return ToolContext(
        session_id="s",
        agent_id="a",
        role="verifier",
        workspace=workspace,
        permissions=AllowAllPermissions(),
    )


async def test_checks_pass(tmp_path: Path):
    (tmp_path / "app.py").write_text("print('hello')\n", encoding="utf-8")
    registry = build_registry()
    result = await registry.execute(
        "assert.run",
        {
            "checks": [
                {"id": "exists", "kind": "file_exists", "path": "app.py"},
                {"id": "contains", "kind": "file_contains", "path": "app.py", "pattern": "hello"},
                {"id": "regex", "kind": "regex", "path": "app.py", "pattern": "hel+o"},
                {"id": "shell", "kind": "shell", "cmd": "echo hello", "expect": {"exit_code": 0}},
            ]
        },
        make_ctx(tmp_path),
    )
    assert result.ok, result.error
    assert result.data["passed"] is True


async def test_failing_checks_reported(tmp_path: Path):
    registry = build_registry()
    result = await registry.execute(
        "assert.run",
        {
            "checks": [
                {"id": "missing", "kind": "file_exists", "path": "nope.txt"},
                {"id": "shell", "kind": "shell", "cmd": "echo hello", "expect": {"exit_code": 1}},
            ]
        },
        make_ctx(tmp_path),
    )
    assert not result.ok
    assert result.data["passed"] is False
    failed_ids = [item["id"] for item in result.data["results"] if not item["ok"]]
    assert set(failed_ids) == {"missing", "shell"}


async def test_path_escape_is_rejected(tmp_path: Path):
    registry = build_registry()
    result = await registry.execute(
        "fs.read", {"path": "../outside.txt"}, make_ctx(tmp_path)
    )
    assert not result.ok
    assert "escapes workspace" in (result.error or "")
