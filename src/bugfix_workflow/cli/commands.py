"""Top-level interactive CLI commands (`check-env`, `jira`, `manual`, `web`)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from rich.table import Table

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.cli.common import _load_image_file, _print_run_summary
from bugfix_workflow.models import BugInput, RunOptions
from bugfix_workflow.runner import WorkflowRunner


@cli_mod.app.command("check-env")
def check_env() -> None:
    """检查 Gemini、Jira、GitLab、目标仓库及 pnpm/git 环境配置。"""
    settings = cli_mod.get_settings()
    table = Table(title="AutoFlow 环境检查")
    table.add_column("检查项", style="cyan")
    table.add_column("状态")
    table.add_column("详情")

    def row(name: str, ok: bool, detail: str, warn: bool = False, optional_label: str = "") -> None:
        if ok:
            badge = "[green]OK[/green]"
        elif optional_label:
            badge = f"[yellow]{optional_label}[/yellow]"
        elif warn:
            badge = "[yellow]WARN[/yellow]"
        else:
            badge = "[red]MISSING[/red]"
        table.add_row(name, badge, detail)

    gemini_detail = (
        f"model={settings.gemini_model}, fast={settings.gemini_fast_model}"
        if settings.gemini_configured
        else "免 Key Skill 模式无需配置"
    )
    row("Gemini API", settings.gemini_configured, gemini_detail, optional_label="OPTIONAL")
    repo_ok = (settings.target_repo_path / ".git").exists()
    row("目标仓库", repo_ok, str(settings.target_repo_path))
    row("默认提交分支", True, settings.target_commit_branch or "自动新建 fix/... 分支")
    row("MR 目标分支", True, settings.target_base_branch)
    row(
        "Jira 配置",
        settings.jira_configured,
        f"{settings.jira_base_url} (project={settings.jira_project_key}, auth={settings.jira_auth_type})",
        warn=True,
    )
    gitlab_detail = (
        f"{settings.gitlab_base_url} ({settings.gitlab_project_path}) [API Token 模式]"
        if settings.gitlab_use_api
        else f"{settings.gitlab_base_url} ({settings.gitlab_project_path}) [Push Options 模式 · 复用本机 Git / VS Code 凭据]"
    )
    row("GitLab MR", True, gitlab_detail)

    git_bin = shutil.which("git")
    pnpm_bin = shutil.which("pnpm")
    node_bin = shutil.which("node")
    row("Git CLI", bool(git_bin), git_bin or "not found")
    row("Node / pnpm", bool(pnpm_bin and node_bin), f"node={node_bin or '-'}, pnpm={pnpm_bin or '-'}")

    if repo_ok and git_bin:
        proc = subprocess.run(
            ["git", "-C", str(settings.target_repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
        )
        branch = proc.stdout.strip() or "unknown"
        row("目标仓库当前分支", True, f"{branch}（修复将在隔离 worktree 中进行）")

    cli_mod.console.print(table)


@cli_mod.jira_app.command("list")
def jira_list(limit: int = typer.Option(20, "--limit", "-n", help="最多展示条数")) -> None:
    """列出 Jira 中“仅我的问题”待修复单据。"""
    settings = cli_mod.get_settings()
    if not settings.jira_configured:
        cli_mod.console.print("[red]未配置 Jira 凭据，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。[/red]")
        raise typer.Exit(code=1)

    with cli_mod.JiraClient(settings) as client:
        issues = client.list_my_issues(max_results=limit)

    table = Table(title=f"Jira 待处理问题 ({settings.jira_project_key})")
    table.add_column("单号", style="cyan")
    table.add_column("类型")
    table.add_column("状态")
    table.add_column("优先级")
    table.add_column("截图")
    table.add_column("标题")

    for iss in issues:
        table.add_row(
            iss.key,
            iss.issue_type,
            iss.status,
            iss.priority,
            str(iss.image_count),
            iss.summary[:70],
        )
    cli_mod.console.print(table)


@cli_mod.jira_app.command("run")
def jira_run(
    issue_key: str = typer.Argument(..., help="Jira 单号，例如 HAFACTORY-123"),
    commit_branch: Optional[str] = typer.Option(None, "--branch", help="修复提交分支，默认复用配置分支 zlq-dev-bug"),
    submit_mr: bool = typer.Option(False, "--submit-mr", help="推送分支并创建 GitLab MR"),
    typecheck: bool = typer.Option(False, "--typecheck/--no-typecheck", help="可选：运行全量 pnpm type:check（默认按开发规范关闭）"),
    unit_test: bool = typer.Option(False, "--unit-test", help="运行 pnpm test:unit"),
    post_jira_comment: bool = typer.Option(False, "--post-jira-comment", help="创建 MR 后回写 Jira 评论"),
    keep_worktree: bool = typer.Option(False, "--keep-worktree", help="保留临时 worktree 目录"),
) -> None:
    """拉取指定 Jira 单号（含截图附件）并运行自动修复工作流。"""
    settings = cli_mod.get_settings()
    if not settings.gemini_configured:
        cli_mod.console.print("[red]未配置 GEMINI_API_KEY，请在 .env 中填写后重试。[/red]")
        raise typer.Exit(code=1)
    if not settings.jira_configured:
        cli_mod.console.print("[red]未配置 Jira 凭据，请在 .env 中填写后重试。[/red]")
        raise typer.Exit(code=1)

    runner = WorkflowRunner(settings)
    bug = BugInput(source="jira", issue_key=issue_key.strip().upper(), title=issue_key.strip().upper())
    opts = RunOptions(
        submit_mr=submit_mr,
        run_typecheck=typecheck,
        run_unit_test=unit_test,
        post_jira_comment=post_jira_comment,
        keep_worktree=keep_worktree,
        commit_branch=(commit_branch or settings.target_commit_branch).strip(),
    )
    cli_mod.console.print(f"[cyan]开始处理 Jira 单号 {bug.issue_key} (submit_mr={submit_mr})...[/cyan]")
    record = runner.run_sync(bug, opts)
    _print_run_summary(record)
    cli_mod.console.print(f"详细报告已保存至: {settings.runs_dir / record.run_id / 'report.md'}")


@cli_mod.app.command("manual")
def manual_run(
    title: str = typer.Option(..., "--title", "-t", help="Bug 简要标题"),
    desc: str = typer.Option("", "--desc", "-d", help="Bug 详细描述或报错信息"),
    image: Optional[list[Path]] = typer.Option(None, "--image", "-i", help="本地截图路径（可多次传入）"),
    commit_branch: Optional[str] = typer.Option(None, "--branch", help="修复提交分支，默认复用配置分支 zlq-dev-bug"),
    submit_mr: bool = typer.Option(False, "--submit-mr", help="推送分支并创建 GitLab MR"),
    typecheck: bool = typer.Option(False, "--typecheck/--no-typecheck", help="可选：运行全量 pnpm type:check（默认按开发规范关闭）"),
    unit_test: bool = typer.Option(False, "--unit-test", help="运行 pnpm test:unit"),
    keep_worktree: bool = typer.Option(False, "--keep-worktree", help="保留临时 worktree 目录"),
) -> None:
    """手动输入 Bug 描述与本地截图并运行自动修复工作流。"""
    settings = cli_mod.get_settings()
    if not settings.gemini_configured:
        cli_mod.console.print("[red]未配置 GEMINI_API_KEY，请在 .env 中填写后重试。[/red]")
        raise typer.Exit(code=1)

    images = [_load_image_file(p) for p in (image or [])]
    bug = BugInput(source="manual", title=title.strip(), description=desc.strip(), images=images)
    opts = RunOptions(
        submit_mr=submit_mr,
        run_typecheck=typecheck,
        run_unit_test=unit_test,
        keep_worktree=keep_worktree,
        commit_branch=(commit_branch or settings.target_commit_branch).strip(),
    )
    runner = WorkflowRunner(settings)
    cli_mod.console.print(f"[cyan]开始处理手动录入 Bug: {bug.title} (截图 {len(images)} 张)...[/cyan]")
    record = runner.run_sync(bug, opts)
    _print_run_summary(record)
    cli_mod.console.print(f"详细报告已保存至: {settings.runs_dir / record.run_id / 'report.md'}")


@cli_mod.app.command("web")
def start_web(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址"),
    port: int = typer.Option(8765, "--port", help="监听端口"),
) -> None:
    """启动本地 Web 控制台（支持 Jira 列表勾选与手动粘贴 Bug 截图）。"""
    from bugfix_workflow.web.app import create_app

    cli_mod.console.print(f"[green]Web 控制台已启动: http://{host}:{port}[/green]")
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    os.environ.setdefault("BUGFIX_WEB_URL", f"http://{connect_host}:{port}")
    uvicorn.run(create_app(cli_mod.get_settings()), host=host, port=port)
