import uuid

import pytest

from agentrt.sandbox.docker import DockerSandbox, SandboxUnavailable


@pytest.mark.skipif(not DockerSandbox.available(), reason="docker CLI not installed")
async def test_docker_sandbox_roundtrip(tmp_path):
    sandbox = DockerSandbox(tmp_path, name=f"agentrt-test-{uuid.uuid4().hex[:8]}")
    try:
        try:
            await sandbox.start(
                image="python:3.12-slim",
                workspace=str(tmp_path),
                task_id="test",
                network=False,
            )
        except SandboxUnavailable as exc:
            pytest.skip(f"docker engine unavailable: {exc}")

        result = await sandbox.exec("python -c \"print(6 * 7)\"")
        assert result.exit_code == 0
        assert "42" in result.stdout

        result = await sandbox.exec(
            "python -c \"open('/workspace/out.txt', 'w').write('ok')\""
        )
        assert result.exit_code == 0
        assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "ok"

        result = await sandbox.exec(
            "python -c \"import urllib.request; urllib.request.urlopen('https://example.com', timeout=2)\""
        )
        assert result.exit_code != 0
    finally:
        await sandbox.stop()
