"""Configuration management using pydantic-settings and .env persistence."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


ANTIGRAVITY_MODEL_OPTIONS: list[dict[str, str]] = [
    {"id": "client_default", "label": "跟随客户端默认（不指定模型）"},
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon High（推荐 / 默认）"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon Low"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon High"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon Medium"},
    {"id": "gemini-4-argon-high", "label": "Gemini 4 Argon High"},
    {"id": "gemini-4-argon-medium", "label": "Gemini 4 Argon Medium"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen High（简单改动省 Token 推荐）"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen Medium"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 High"},
    {"id": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 Medium"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 High"},
    {"id": "claude-sonnet-5-5-medium", "label": "Claude Sonnet 5.5 Medium"},
    {"id": "gemini-3.8-flash-medium", "label": "Gemini 3.8 Flash Medium"},
    {"id": "pro", "label": "自动分级：Pro"},
    {"id": "flash", "label": "自动分级：Flash"},
]


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Antigravity direct dispatch model & target project (zero API key)
    antigravity_model: str = Field(default="gemini-4-neon-high")
    antigravity_target_project_id: str = Field(default="")

    # Gemini (optional standalone CLI/API mode)
    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-4-neon")
    gemini_fast_model: str = Field(default="gemini-4-hydrogen")

    # Target repo & workspace
    target_repo_path: Path = Field(default=Path("/Users/zlq/code/wqgk/ha-car-factory-web"))
    target_commit_branch: str = Field(default="zlq-dev-bug")
    target_base_branch: str = Field(default="dev")
    worktree_root: Path = Field(default=Path("/Users/zlq/code/wqgk/auto-bugfix-workflow/.worktrees"))
    runs_dir: Path = Field(default=Path("/Users/zlq/code/wqgk/auto-bugfix-workflow/.runs"))

    # Jira Server v2
    jira_base_url: str = Field(default="http://jira.imeshcloud.com")
    jira_auth_type: Literal["pat", "basic"] = Field(default="basic")
    jira_token: str = Field(default="")
    jira_username: str = Field(default="")
    jira_password: str = Field(default="")
    jira_project_key: str = Field(default="HAFACTORY")
    jira_board_id: int = Field(default=113)
    jira_quick_filter_id: int = Field(default=235)

    # GitLab v4
    gitlab_base_url: str = Field(default="http://172.16.252.110:8090")
    gitlab_project_path: str = Field(default="mes-car/ha-car-factory/ha-car-factory-web")
    gitlab_private_token: str = Field(default="")
    gitlab_mr_mode: Literal["auto", "push_options", "api"] = Field(default="auto")

    # Execution & safety guardrails
    max_fix_retries: int = Field(default=3, ge=1, le=10)
    max_agent_steps: int = Field(default=25, ge=5, le=80)
    run_typecheck: bool = Field(default=False)
    run_unit_test: bool = Field(default=False)
    dry_run: bool = Field(default=True)
    post_jira_comment: bool = Field(default=False)
    web_url: str = Field(default="http://127.0.0.1:8765")
    plugin_root: Path = Field(
        default_factory=lambda: Path.home() / ".gemini/config/plugins/ha-auto-bugfix"
    )

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @property
    def jira_configured(self) -> bool:
        if not self.jira_base_url.strip():
            return False
        if self.jira_auth_type == "pat":
            return bool(self.jira_token.strip())
        return bool(self.jira_username.strip() and self.jira_password.strip())

    @property
    def gitlab_configured(self) -> bool:
        return bool(
            self.gitlab_base_url.strip()
            and self.gitlab_project_path.strip()
            and self.gitlab_private_token.strip()
        )

    @property
    def gitlab_use_api(self) -> bool:
        if self.gitlab_mr_mode == "api":
            return True
        if self.gitlab_mr_mode == "push_options":
            return False
        return self.gitlab_configured

    @property
    def gitlab_project_encoded(self) -> str:
        return quote(self.gitlab_project_path.strip("/"), safe="")


def _format_env_value(value: str) -> str:
    clean = value.replace("\r", "").replace("\n", " ")
    if clean == "":
        return ""
    if any(ch in clean for ch in (" ", "\t", "#", '"', "'")):
        escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return clean


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Update or append keys in a .env file atomically and restrict permissions to 0o600."""
    env_path = env_path.resolve()
    env_path.parent.mkdir(parents=True, exist_ok=True)

    if env_path.is_file():
        raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    else:
        example_path = env_path.with_name(".env.example")
        raw_lines = example_path.read_text(encoding="utf-8").splitlines() if example_path.is_file() else []

    remaining = {k: _format_env_value(v) for k, v in updates.items()}
    new_lines: list[str] = []
    key_pattern = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for line in raw_lines:
        match = key_pattern.match(line)
        if match and match.group(1) in remaining:
            key = match.group(1)
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for key, val in remaining.items():
            new_lines.append(f"{key}={val}")

    tmp_path = env_path.with_suffix(".env.tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, env_path)
    os.chmod(env_path, 0o600)


def get_settings(env_file: Path | None = None) -> Settings:
    """Create a fresh Settings instance, optionally loading a specific .env file."""
    if env_file is not None:
        return Settings(_env_file=env_file)
    return Settings()
