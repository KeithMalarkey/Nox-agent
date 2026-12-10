"""Configuration loading (TOML + environment)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8787


@dataclass(slots=True)
class LLMConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    api_key_file: str | None = None
    timeout_seconds: float = 120.0
    # provider-specific body fields, e.g. {"thinking": {"type": "disabled"}}
    extra_body: dict[str, Any] = field(default_factory=dict)

    def api_key(self) -> str:
        key = os.environ.get(self.api_key_env, "").strip()
        if key:
            return key
        if self.api_key_file:
            path = Path(self.api_key_file).expanduser()
            if path.is_file():
                return path.read_text(encoding="utf-8").strip()
        return ""


@dataclass(slots=True)
class ModelsConfig:
    default: str = "gpt-4o-mini"
    decomposer: str = "gpt-4o"
    specs: str = "gpt-4o-mini"
    executor: str = "gpt-4o-mini"
    verifier: str = "gpt-4o-mini"


@dataclass(slots=True)
class AgentDefaults:
    max_turns: int = 30
    max_tool_calls_per_turn: int = 10
    compact_threshold: float = 0.7
    keep_turns: int = 8
    max_tool_output_chars: int = 4000
    max_context_chars: int = 120_000
    max_output_tokens: int = 4096
    max_depth: int = 3


@dataclass(slots=True)
class SandboxConfig:
    backend: str = "local"  # local | docker
    default_image: str = "python:3.12-slim"
    network_default: bool = False
    pids_limit: int = 512
    cap_drop: bool = True
    no_new_privileges: bool = True
    snapshot_checker_workspace: bool = True
    memory_limit: str = "512m"
    cpu_limit: float = 1.0
    run_as_user: str = ""  # empty = host uid:gid on POSIX, root on Windows


@dataclass(slots=True)
class GuardrailsConfig:
    # 空字符串 = 不限制（本地开发）；服务端建议设置为专用目录
    workspace_root: str = ""
    allowed_images: list[str] = field(default_factory=lambda: ["python:3.12-slim"])
    protected_read: list[str] = field(
        default_factory=lambda: [
            ".env",
            "**/.env",
            "*.key",
            "**/*.key",
            "*.pem",
            "**/*.pem",
            ".ssh/**",
            "**/.ssh/**",
        ]
    )
    protected_write: list[str] = field(
        default_factory=lambda: [
            ".git/**",
            "**/.git/**",
            ".env",
            "**/.env",
            "*.key",
            "**/*.key",
            "*.pem",
            "**/*.pem",
            ".ssh/**",
            "**/.ssh/**",
        ]
    )
    deny_shell_patterns: list[str] = field(
        default_factory=lambda: [
            "rm -rf /",
            "rm -rf /*",
            "mkfs",
            "dd if=",
            "shutdown",
            "reboot",
            "poweroff",
            ":(){",
            "chmod -R 777 /",
        ]
    )
    max_ws_messages_per_sec: int = 20
    allow_private_urls: bool = False


@dataclass(slots=True)
class BudgetConfig:
    default_session_tokens: int = 500_000
    task_tokens: int = 90_000
    reservation_ttl_seconds: int = 600
    # Provider rate limiter. 0 disables it.
    rate_tokens_per_sec: float = 0.0
    rate_burst_tokens: int = 0


@dataclass(slots=True)
class HooksConfig:
    stall_seconds: int = 300
    message_blocked_seconds: int = 30
    permission_timeout_seconds: int = 60
    no_progress_turns: int = 6
    repeated_call_count: int = 3
    error_streak_count: int = 3


@dataclass(slots=True)
class AuthConfig:
    required: bool = False
    # token -> user_id; when required is false an unknown token maps to "local"
    tokens: dict[str, str] = field(default_factory=dict)
    # user_id -> tier ("vip" / "normal")
    tiers: dict[str, str] = field(default_factory=dict)
    quota_tokens: int = 500_000
    vip_quota_tokens: int = 2_000_000


@dataclass(slots=True)
class SchedulerConfig:
    max_concurrent: int = 4
    reserved_normal: int = 1


@dataclass(slots=True)
class RecoveryConfig:
    resume_on_start: bool = False
    archive_on_close: bool = False


@dataclass(slots=True)
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    agent: AgentDefaults = field(default_factory=AgentDefaults)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    recovery: RecoveryConfig = field(default_factory=RecoveryConfig)
    guardrails: GuardrailsConfig = field(default_factory=GuardrailsConfig)
    data_dir: Path = field(default_factory=lambda: Path("data"))

    def db_path(self) -> Path:
        return self.data_dir / "nox.sqlite3"

    def max_depth(self) -> int:
        return self.agent.max_depth


def _apply(target: Any, data: dict[str, Any]) -> None:
    for key, value in data.items():
        if not hasattr(target, key):
            continue
        current = getattr(target, key)
        if isinstance(value, dict) and hasattr(current, "__dataclass_fields__"):
            _apply(current, value)
        elif key == "data_dir":
            setattr(target, key, Path(value))
        else:
            setattr(target, key, value)


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg = AppConfig()
    if path is not None:
        p = Path(path)
        if p.exists():
            with p.open("rb") as fh:
                data = tomllib.load(fh)
            _apply(cfg, data)
            return cfg
    default = Path("config.toml")
    if default.exists():
        with default.open("rb") as fh:
            _apply(cfg, tomllib.load(fh))
    return cfg
