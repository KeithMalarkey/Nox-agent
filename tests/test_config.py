from pathlib import Path

from agentrt.config import LLMConfig, load_config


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
