from pathlib import Path

from nox.config import AppConfig, LLMConfig, load_config
from nox.models import Session
from nox.server.app import AgentServer


def test_api_key_prefers_environment(tmp_path: Path, monkeypatch):
    key_file = tmp_path / "key"
    key_file.write_text("sk-file\n", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env")
    config = LLMConfig(api_key_env="DEEPSEEK_API_KEY", api_key_file=str(key_file))
    assert config.api_key() == "sk-env"


def test_api_key_falls_back_to_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    key_file = tmp_path / "key"
    key_file.write_text("sk-file\n", encoding="utf-8")
    config = LLMConfig(api_key_env="DEEPSEEK_API_KEY", api_key_file=str(key_file))
    assert config.api_key() == "sk-file"


def test_missing_key_returns_empty(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    config = LLMConfig(
        api_key_env="DEEPSEEK_API_KEY",
        api_key_file=str(tmp_path / "missing"),
    )
    assert config.api_key() == ""


def test_deepseek_example_parses():
    config = load_config(Path("config.deepseek.example.toml"))
    assert config.llm.base_url == "https://api.deepseek.com"
    assert config.llm.api_key_env == "DEEPSEEK_API_KEY"
    assert config.llm.extra_body == {"thinking": {"type": "disabled"}}
    assert config.models.default == "deepseek-flash"


async def test_agent_config_is_wired_into_runtime_options(tmp_path: Path):
    config = AppConfig(data_dir=tmp_path / "data")
    config.agent.max_turns = 7
    config.agent.max_tool_calls_per_turn = 3
    config.agent.max_depth = 5
    server = AgentServer(config)
    session = Session(id="ses1", user_id="u1", workspace=str(tmp_path))
    deps = server._make_deps(session)
    try:
        assert deps.options.max_turns == 7
        assert deps.options.max_tool_calls_per_turn == 3
        assert deps.max_depth == 5
    finally:
        await deps.permissions.close()  # type: ignore[attr-defined]
