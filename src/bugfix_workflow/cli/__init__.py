"""Typer CLI entrypoint for the autonomous bugfix workflow."""

from __future__ import annotations

import httpx
import typer
from rich.console import Console

from bugfix_workflow.config import Settings, get_settings
from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.workspace.git_sandbox import GitSandbox
from bugfix_workflow.workspace.verifier import run_verification

app = typer.Typer(name="bugfix", help="AutoFlow 智能研发与任务自动化工作流")
jira_app = typer.Typer(help="Jira (HAFACTORY) 任务查询与自动修复")
ops_app = typer.Typer(help="免 Key 工具命令（供 Antigravity Skill 直接调用）")
app.add_typer(jira_app, name="jira")
app.add_typer(ops_app, name="ops")
console = Console()

# Register all CLI & ops subcommands after Typer apps and patchable symbols exist.
from bugfix_workflow.cli import commands as _commands  # noqa: E402, F401
from bugfix_workflow.cli import ops_claim as _ops_claim  # noqa: E402, F401
from bugfix_workflow.cli import ops_jira_plan as _ops_jira_plan  # noqa: E402, F401
from bugfix_workflow.cli import ops_workspace as _ops_workspace  # noqa: E402, F401
from bugfix_workflow.cli.common import (  # noqa: E402
    _load_image_file,
    _print_run_summary,
    _report_progress,
    _resolve_cfg_for_ops,
)
from bugfix_workflow.cli.ops_claim import (  # noqa: E402
    _claim_via_api_or_disk,
    _format_claimed_payload,
)

__all__ = [
    "GitLabClient",
    "GitSandbox",
    "JiraClient",
    "Settings",
    "_claim_via_api_or_disk",
    "_format_claimed_payload",
    "_load_image_file",
    "_print_run_summary",
    "_report_progress",
    "_resolve_cfg_for_ops",
    "app",
    "console",
    "get_settings",
    "httpx",
    "jira_app",
    "ops_app",
    "run_verification",
]
