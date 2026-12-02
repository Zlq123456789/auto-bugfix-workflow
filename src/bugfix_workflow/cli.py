"""Typer CLI entrypoint for the autonomous bugfix workflow."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import typer
import uvicorn
import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from bugfix_workflow.config import Settings, get_settings
from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.models import BugInput, DeliverResult, ImageInput, RunOptions, VerifyResult
from bugfix_workflow.project_context import ProjectContext, resolve_effective_settings
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.workspace.git_sandbox import (
    GitSandbox,
    format_commit_message,
    make_branch_name,
)
from bugfix_workflow.workspace.verifier import run_verification

app = typer.Typer(name="bugfix", help="AutoFlow 智能研发与任务自动化工作流")
jira_app = typer.Typer(help="Jira (HAFACTORY) 任务查询与自动修复")
ops_app = typer.Typer(help="免 Key 工具命令（供 Antigravity Skill 直接调用）")
app.add_typer(jira_app, name="jira")
app.add_typer(ops_app, name="ops")
console = Console()


def _load_image_file(path: Path) -> ImageInput:
    if not path.is_file():
        raise typer.BadParameter(f"图片文件不存在: {path}")
    mime, _ = mimetypes.guess_type(str(path))
    mime_type = mime or "image/png"
    raw = path.read_bytes()
    return ImageInput(
        filename=path.name,
        mime_type=mime_type,
        data_base64=base64.b64encode(raw).decode("ascii"),
    )


def _print_run_summary(record) -> None:
    color = "green" if record.status == "completed" else ("yellow" if record.status == "handoff" else "red")
    lines = [
        f"[bold]Run ID:[/bold] {record.run_id}",
        f"[bold]状态:[/bold] [{color}]{record.status}[/{color}]",
        f"[bold]标题:[/bold] {record.bug.title}",
        f"[bold]变更文件:[/bold] {', '.join(record.changed_files) or '无'}",
    ]
    if record.deliver_result:
        d = record.deliver_result
        lines.append(f"[bold]分支:[/bold] {d.branch_name}")
        if d.commit_sha:
            lines.append(f"[bold]提交:[/bold] {d.commit_sha} ({d.commit_message})")
        if d.mr_url:
            lines.append(f"[bold]GitLab MR:[/bold] {d.mr_url}")
        elif d.dry_run:
            lines.append("[bold]模式:[/bold] Dry-Run（未推送远程）")
    if record.error:
        lines.append(f"[bold red]错误:[/bold red] {record.error}")
    console.print(Panel("\n".join(lines), title="执行结果", border_style=color))


@app.command("check-env")
def check_env() -> None:
    """检查 Gemini、Jira、GitLab、目标仓库及 pnpm/git 环境配置。"""
    settings = get_settings()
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
    row("Jira 配置", settings.jira_configured, f"{settings.jira_base_url} (project={settings.jira_project_key}, auth={settings.jira_auth_type})", warn=True)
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

    console.print(table)


@jira_app.command("list")
def jira_list(limit: int = typer.Option(20, "--limit", "-n", help="最多展示条数")) -> None:
    """列出 Jira 中“仅我的问题”待修复单据。"""
    settings = get_settings()
    if not settings.jira_configured:
        console.print("[red]未配置 Jira 凭据，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。[/red]")
        raise typer.Exit(code=1)

    with JiraClient(settings) as client:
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
    console.print(table)


@jira_app.command("run")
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
    settings = get_settings()
    if not settings.gemini_configured:
        console.print("[red]未配置 GEMINI_API_KEY，请在 .env 中填写后重试。[/red]")
        raise typer.Exit(code=1)
    if not settings.jira_configured:
        console.print("[red]未配置 Jira 凭据，请在 .env 中填写后重试。[/red]")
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
    console.print(f"[cyan]开始处理 Jira 单号 {bug.issue_key} (submit_mr={submit_mr})...[/cyan]")
    record = runner.run_sync(bug, opts)
    _print_run_summary(record)
    console.print(f"详细报告已保存至: {settings.runs_dir / record.run_id / 'report.md'}")


@app.command("manual")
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
    settings = get_settings()
    if not settings.gemini_configured:
        console.print("[red]未配置 GEMINI_API_KEY，请在 .env 中填写后重试。[/red]")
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
    console.print(f"[cyan]开始处理手动录入 Bug: {bug.title} (截图 {len(images)} 张)...[/cyan]")
    record = runner.run_sync(bug, opts)
    _print_run_summary(record)
    console.print(f"详细报告已保存至: {settings.runs_dir / record.run_id / 'report.md'}")


@app.command("web")
def start_web(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址"),
    port: int = typer.Option(8765, "--port", help="监听端口"),
) -> None:
    """启动本地 Web 控制台（支持 Jira 列表勾选与手动粘贴 Bug 截图）。"""
    from bugfix_workflow.web.app import create_app

    console.print(f"[green]Web 控制台已启动: http://{host}:{port}[/green]")
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    os.environ.setdefault("BUGFIX_WEB_URL", f"http://{connect_host}:{port}")
    uvicorn.run(create_app(get_settings()), host=host, port=port)


@ops_app.command("jira-list")
def ops_jira_list(
    limit: int = typer.Option(20, "--limit", "-n", help="最多展示条数"),
    json_out: bool = typer.Option(True, "--json-out/--no-json-out", help="以 JSON 格式输出"),
) -> None:
    """列出 Jira 中“仅我的问题”待修复单据（免 Key 模式）。"""
    settings = get_settings()
    if not settings.jira_configured:
        typer.echo(json.dumps({"error": "Jira 凭据未配置，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。"}, ensure_ascii=False))
        raise typer.Exit(code=1)

    with JiraClient(settings) as client:
        issues = client.list_my_issues(max_results=limit)

    if json_out:
        typer.echo(json.dumps({"issues": [i.model_dump() for i in issues]}, ensure_ascii=False, indent=2))
        return

    for iss in issues:
        typer.echo(f"{iss.key}\t{iss.status}\t{iss.priority}\t{iss.summary}")


@ops_app.command("jira-fetch")
def ops_jira_fetch(
    issue_key: str = typer.Argument(..., help="Jira 单号，例如 HAFACTORY-123"),
    out_dir: Optional[Path] = typer.Option(None, "--out-dir", help="输出目录，默认写入 .runs/jira-<key>"),
) -> None:
    """拉取指定 Jira 单号详情与图片附件到本地磁盘，输出 JSON。"""
    settings = get_settings()
    if not settings.jira_configured:
        typer.echo(json.dumps({"error": "Jira 凭据未配置，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。"}, ensure_ascii=False))
        raise typer.Exit(code=1)

    clean_key = issue_key.strip().upper()
    with JiraClient(settings) as client:
        bug = client.get_issue_as_bug_input(clean_key)

    target_dir = (out_dir or (settings.runs_dir / f"jira-{clean_key}")).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    att_dir = target_dir / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)

    saved_images: list[str] = []
    for idx, img in enumerate(bug.images, start=1):
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", img.filename).strip("_") or f"image_{idx}.png"
        img_path = att_dir / f"{idx}_{safe_name}"
        img_path.write_bytes(base64.b64decode(img.data_base64))
        saved_images.append(str(img_path))

    issue_json_path = target_dir / "issue.json"
    issue_json_path.write_text(bug.model_dump_json(indent=2), encoding="utf-8")

    md_lines = [
        f"# {bug.issue_key}: {bug.title}",
        "",
        f"- **链接**: {bug.issue_url or '-'}",
        f"- **标签**: {', '.join(bug.labels) or '-'}",
        "",
        "## 问题描述",
        bug.description or "(无描述)",
    ]
    if bug.comments:
        md_lines.extend(["", "## 评论记录", *[f"- {c}" for c in bug.comments]])
    if saved_images:
        md_lines.extend(["", "## 本地截图附件", *[f"- {p}" for p in saved_images]])

    issue_md_path = target_dir / "issue.md"
    issue_md_path.write_text("\n".join(md_lines), encoding="utf-8")

    typer.echo(
        json.dumps(
            {
                "issue_key": bug.issue_key,
                "title": bug.title,
                "issue_url": bug.issue_url,
                "issue_json": str(issue_json_path),
                "issue_md": str(issue_md_path),
                "attachments": saved_images,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _resolve_cfg_for_ops(
    base_cfg: Settings,
    *,
    run_id: str | None = None,
    repo: Path | None = None,
    project_id: str | None = None,
) -> Settings:
    """Resolve effective project Settings for an ops command from run_id / --repo / --project-id."""
    pid = (project_id or "").strip()
    rpath = str(repo.resolve()) if repo is not None else ""
    pname = ""
    if run_id:
        rec = WorkflowRunner(base_cfg).get_run(run_id)
        if rec:
            if not pid and rec.project_id:
                pid = rec.project_id
            if not rpath and rec.repo_path:
                rpath = rec.repo_path
            if rec.project_name:
                pname = rec.project_name
    if not pid and not rpath:
        return base_cfg
    eff_cfg, _, _ = resolve_effective_settings(
        base_cfg,
        ProjectContext(project_id=pid, project_name=pname, repo_path=rpath),
        runs_dir=base_cfg.runs_dir,
    )
    return eff_cfg


def _report_progress(
    settings: Settings,
    run_id: str | None,
    *,
    stage_key: str | None = None,
    stage_status: str | None = None,
    message: str = "",
    level: str = "info",
    run_status: str | None = None,
    changed_files: list[str] | None = None,
    diff_text: str | None = None,
    verify_result: VerifyResult | None = None,
    deliver_result: DeliverResult | None = None,
    report_markdown: str | None = None,
    error: str | None = None,
    model_source: str | None = None,
    model_label: str | None = None,
    output_log: str | None = None,
) -> None:
    """Persist stage progress to .runs/<run_id>/state.json and notify local Web UI if running."""
    if not run_id:
        return
    runner = WorkflowRunner(settings)
    runner.update_run_progress(
        run_id,
        stage_key=stage_key,
        stage_status=stage_status,
        message=message,
        level=level,
        run_status=run_status,
        changed_files=changed_files,
        diff_text=diff_text,
        verify_result=verify_result,
        deliver_result=deliver_result,
        report_markdown=report_markdown,
        error=error,
        model_source=model_source,
        model_label=model_label,
        output_log=output_log,
    )
    payload: dict[str, object] = {
        "stage_key": stage_key,
        "stage_status": stage_status,
        "message": message,
        "level": level,
        "run_status": run_status,
        "changed_files": changed_files,
        "diff_text": diff_text,
        "verify_result": verify_result.model_dump() if verify_result else None,
        "deliver_result": deliver_result.model_dump() if deliver_result else None,
        "report_markdown": report_markdown,
        "error": error,
        "model_source": model_source,
        "model_label": model_label,
        "output_log": output_log,
    }
    try:
        web_base = (os.environ.get("BUGFIX_WEB_URL") or settings.web_url).rstrip("/")
        httpx.post(
            f"{web_base}/api/runs/{run_id}/progress",
            json=payload,
            timeout=1.0,
        )
    except httpx.HTTPError:
        pass


@ops_app.command("step-update")
def ops_step_update(
    run_id: str = typer.Option(..., "--run-id", help="运行 ID"),
    stage: str = typer.Option(..., "--stage", help="阶段 key: intake|rules|sandbox|locate|patch|verify|review|deliver"),
    stage_status: str = typer.Option("running", "--stage-status", help="pending|waiting|running|retrying|done|failed|skipped"),
    message: str = typer.Option("", "--message", help="当前步骤状态说明"),
    level: str = typer.Option("info", "--level", help="info|success|warning|error"),
    run_status: Optional[str] = typer.Option(None, "--run-status", help="queued|ready|running|completed|handoff|failed"),
    worktree: Optional[Path] = typer.Option(None, "--worktree", help="可选 worktree 路径，用于同步当前 Diff"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    report_file: Optional[Path] = typer.Option(None, "--report-file", help="可选报告文件路径"),
    model_source: Optional[str] = typer.Option(None, "--model-source", help="web|client"),
    model_label: Optional[str] = typer.Option(None, "--model-label", help="模型展示名称"),
    output_log: Optional[str] = typer.Option(None, "--output-log", help="可选节点执行输出日志"),
) -> None:
    """更新任务流程图阶段状态与 Diff，供免 Key Antigravity Skill 实时同步到 Web 面板。"""
    settings = _resolve_cfg_for_ops(get_settings(), run_id=run_id, repo=repo)
    changed_files: list[str] | None = None
    diff_text: str | None = None
    if worktree and worktree.exists():
        sandbox = GitSandbox.from_existing_worktree(
            settings.target_repo_path,
            worktree,
            base_branch=settings.target_base_branch,
        )
        changed_files = sandbox.get_changed_files()
        diff_text = sandbox.get_diff()

    report_md: str | None = None
    if report_file and report_file.is_file():
        report_md = report_file.read_text(encoding="utf-8")

    _report_progress(
        settings,
        run_id,
        stage_key=stage,
        stage_status=stage_status,
        message=message,
        level=level,
        run_status=run_status,
        changed_files=changed_files,
        diff_text=diff_text,
        report_markdown=report_md,
        model_source=model_source,
        model_label=model_label,
        output_log=output_log,
    )
    typer.echo(json.dumps({"updated": True, "run_id": run_id, "stage": stage, "stage_status": stage_status}, ensure_ascii=False))


@ops_app.command("worktree-create")
def ops_worktree_create(
    run_id: Optional[str] = typer.Option(None, "--run-id", help="运行 ID，默认随机生成"),
    issue_key: Optional[str] = typer.Option(None, "--issue-key", help="Jira 单号，用于生成分支名"),
    branch: Optional[str] = typer.Option(None, "--branch", help="要复用的提交分支名；传 __new__ 或 --new-branch 则新建独立分支"),
    new_branch: bool = typer.Option(False, "--new-branch", help="强制基于基准分支新建独立 fix/... 分支"),
    base_branch: Optional[str] = typer.Option(None, "--base-branch", help="基准分支，默认读取配置"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="目标仓库路径（默认按 run_id 自动识别）"),
) -> None:
    """在隔离目录中创建 git worktree 并软链 node_modules（默认直接复用目标分支，不新建分支）。"""
    settings = _resolve_cfg_for_ops(get_settings(), run_id=run_id, repo=repo)
    rid = run_id or uuid.uuid4().hex[:12]
    requested = (branch or "").strip()
    if new_branch or requested == "__new__" or (not requested and not settings.target_commit_branch.strip()):
        target_branch = make_branch_name(issue_key, rid)
        reuse_existing = False
    else:
        target_branch = requested or settings.target_commit_branch.strip()
        reuse_existing = True

    base = base_branch or settings.target_base_branch
    action_text = f"基于已有分支 {target_branch} 创建隔离 worktree" if reuse_existing else f"正在创建隔离分支 {target_branch}"
    _report_progress(
        settings,
        run_id,
        stage_key="sandbox",
        stage_status="running",
        run_status="running",
        message=action_text,
    )
    sandbox = GitSandbox(settings.target_repo_path, settings.worktree_root, base)
    wt_path = sandbox.create_worktree(rid, target_branch, reuse_existing=reuse_existing)
    done_text = f"已基于 {target_branch} 创建隔离 worktree（复用分支）" if reuse_existing else f"已就绪隔离分支 {target_branch}"
    _report_progress(
        settings,
        run_id,
        stage_key="sandbox",
        stage_status="done",
        message=done_text,
        level="success",
    )

    typer.echo(
        json.dumps(
            {
                "run_id": rid,
                "worktree_path": str(wt_path),
                "branch_name": target_branch,
                "reuse_existing": reuse_existing,
                "base_branch": base,
                "warnings": sandbox.warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@ops_app.command("verify")
def ops_verify(
    worktree: Path = typer.Option(..., "--worktree", help="worktree 路径"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于同步流程图状态"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    typecheck: bool = typer.Option(
        False,
        "--typecheck/--no-typecheck",
        help="可选：运行全量 pnpm type:check（默认按 60-testing-review.mdc 关闭，仅跑变更文件定向 ESLint）",
    ),
    unit_test: bool = typer.Option(False, "--unit-test", help="运行 pnpm test:unit"),
) -> None:
    """按 60-testing-review.mdc 规则检查 worktree 变更文件（默认定向 ESLint，不跑全量 vue-tsc）。"""
    settings = _resolve_cfg_for_ops(get_settings(), run_id=run_id, repo=repo)
    sandbox = GitSandbox.from_existing_worktree(settings.target_repo_path, worktree, base_branch=settings.target_base_branch)
    changed = sandbox.get_changed_files()
    diff_text = sandbox.get_diff()
    _report_progress(
        settings,
        run_id,
        stage_key="verify",
        stage_status="running",
        run_status="running",
        changed_files=changed,
        diff_text=diff_text,
        message=f"正在按开发规则定向校验 {len(changed)} 个变更文件（ESLint{' + 全量 vue-tsc' if typecheck else ''}）",
    )
    vr = run_verification(
        worktree.resolve(),
        changed,
        run_typecheck=typecheck,
        run_unit_test=unit_test,
    )
    _report_progress(
        settings,
        run_id,
        stage_key="verify",
        stage_status="done" if vr.passed else "failed",
        message=vr.summary,
        level="success" if vr.passed else "warning",
        changed_files=changed,
        diff_text=diff_text,
        verify_result=vr,
    )
    payload = {
        "passed": vr.passed,
        "changed_files": changed,
        "summary": vr.summary,
        "checks": [c.model_dump() for c in vr.checks],
    }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    if not vr.passed:
        raise typer.Exit(code=1)


@ops_app.command("deliver")
def ops_deliver(
    worktree: Path = typer.Option(..., "--worktree", help="worktree 路径"),
    branch: str = typer.Option(..., "--branch", help="当前 worktree 分支名"),
    scope: str = typer.Option(..., "--scope", help="Conventional Commit 作用域，如 订单开票"),
    subject: str = typer.Option(..., "--subject", help="Conventional Commit 简要描述"),
    issue_key: Optional[str] = typer.Option(None, "--issue-key", help="可选 Jira 单号"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于同步流程图状态"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    mr_title: Optional[str] = typer.Option(None, "--mr-title", help="可选 GitLab MR 标题"),
    mr_desc_file: Optional[Path] = typer.Option(None, "--mr-desc-file", help="可选 MR 描述文件路径"),
    submit_mr: bool = typer.Option(False, "--submit-mr", help="推送分支并创建 GitLab MR"),
    post_jira_comment: bool = typer.Option(False, "--post-jira-comment", help="创建 MR 后回写 Jira 评论"),
    new_branch: bool = typer.Option(False, "--new-branch", help="标记当前为新建临时分支（MR 合并后允许删除源分支）"),
) -> None:
    """执行规范化提交，并根据 --submit-mr 决定仅本地提交或推送创建 GitLab MR。"""
    settings = _resolve_cfg_for_ops(get_settings(), run_id=run_id, repo=repo)
    sandbox = GitSandbox.from_existing_worktree(
        settings.target_repo_path,
        worktree,
        branch_name=branch,
        base_branch=settings.target_base_branch,
        reuse_existing=(False if new_branch else None),
    )
    reuse_existing = sandbox.reuse_existing_branch
    changed = sandbox.get_changed_files()
    diff_text = sandbox.get_diff()
    _report_progress(
        settings,
        run_id,
        stage_key="deliver",
        stage_status="running",
        run_status="running",
        changed_files=changed,
        diff_text=diff_text,
        message=f"正在提交到本地分支 {branch} 并准备交付" if not submit_mr else f"正在提交并推送 {branch}",
    )
    commit_msg = format_commit_message(scope=scope, subject=subject, issue_key=issue_key)
    dry_run = not submit_mr
    use_api = settings.gitlab_use_api

    desc = subject
    if mr_desc_file and mr_desc_file.is_file():
        desc = mr_desc_file.read_text(encoding="utf-8")
    if issue_key:
        desc = f"Jira: {settings.jira_base_url.rstrip('/')}/browse/{issue_key}\n\n{desc}"
    final_title = (mr_title or commit_msg)[:108]

    mr_push_options: dict[str, str] | None = None
    if not dry_run and not use_api and branch != settings.target_base_branch:
        mr_push_options = {
            "target": settings.target_base_branch,
            "title": final_title,
            "description": desc,
        }

    committed, pushed, sha = sandbox.commit_and_push(
        commit_msg,
        dry_run=dry_run,
        mr_push_options=mr_push_options,
        reuse_existing=reuse_existing,
    )

    mr_url = ""
    mr_iid: int | None = None
    jira_commented = False

    if not dry_run and pushed:
        if use_api:
            if branch != settings.target_base_branch:
                if not settings.gitlab_configured:
                    typer.echo(json.dumps({"error": "当前设置为 GitLab API 模式，但未配置 GITLAB_PRIVATE_TOKEN。"}, ensure_ascii=False))
                    raise typer.Exit(code=1)
                with GitLabClient(settings) as gl:
                    mr_url, mr_iid = gl.create_or_update_merge_request(
                        source_branch=branch,
                        target_branch=settings.target_base_branch,
                        title=final_title,
                        description=desc,
                        remove_source_branch=not reuse_existing,
                    )
        else:
            mr_url = sandbox.last_push_mr_url
            mr_iid = sandbox.last_push_mr_iid

        if post_jira_comment and issue_key and mr_url and settings.jira_configured:
            with JiraClient(settings) as jira:
                jira.add_comment(
                    issue_key,
                    f"Antigravity 自动修复工作流已提交补丁并创建 MR：{mr_url}（分支 `{branch}`，提交 `{sha}`），请人工 Review。",
                )
            jira_commented = True

    res = DeliverResult(
        committed=committed,
        pushed=pushed,
        dry_run=dry_run,
        branch_name=branch,
        commit_sha=sha,
        commit_message=commit_msg,
        mr_url=mr_url,
        mr_iid=mr_iid,
        jira_commented=jira_commented,
    )
    _report_progress(
        settings,
        run_id,
        stage_key="deliver",
        stage_status="done",
        run_status="completed",
        level="success",
        changed_files=changed,
        diff_text=diff_text,
        deliver_result=res,
        message=f"已完成交付：{mr_url}" if mr_url else f"已完成本地提交到 {branch} ({sha}，Dry-Run 未推送)",
    )
    typer.echo(res.model_dump_json(indent=2))


@ops_app.command("worktree-cleanup")
def ops_worktree_cleanup(
    worktree: Path = typer.Option(..., "--worktree", help="要清理的 worktree 路径"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于识别目标仓库"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径"),
) -> None:
    """安全清理临时 worktree 及其 node_modules 软链。"""
    settings = _resolve_cfg_for_ops(get_settings(), run_id=run_id, repo=repo)
    sandbox = GitSandbox.from_existing_worktree(settings.target_repo_path, worktree, base_branch=settings.target_base_branch)
    sandbox.cleanup()
    typer.echo(json.dumps({"cleaned": str(worktree.resolve())}, ensure_ascii=False))


def _format_claimed_payload(settings: Settings, rec_dict: dict[str, object]) -> dict[str, object]:
    run_id = str(rec_dict.get("run_id") or "")
    bug = rec_dict.get("bug") or {}
    opts = rec_dict.get("options") or {}
    if not isinstance(bug, dict):
        bug = {}
    if not isinstance(opts, dict):
        opts = {}
    run_dir = (settings.runs_dir / run_id).resolve()
    atts = [str(run_dir / "attachments" / str(name)) for name in (rec_dict.get("attachments") or [])]
    return {
        "claimed": True,
        "run_id": run_id,
        "project_id": rec_dict.get("project_id") or settings.antigravity_target_project_id,
        "project_name": rec_dict.get("project_name") or settings.target_repo_path.name,
        "repo_path": rec_dict.get("repo_path") or str(settings.target_repo_path),
        "issue_key": bug.get("issue_key"),
        "title": bug.get("title"),
        "issue_md": str(run_dir / "issue.md"),
        "attachments": atts,
        "commit_branch": opts.get("commit_branch") or settings.target_commit_branch,
        "submit_mr": bool(opts.get("submit_mr", False)),
        "run_typecheck": bool(opts.get("run_typecheck", False)),
        "post_jira_comment": bool(opts.get("post_jira_comment", False)),
        "antigravity_prompt": rec_dict.get("antigravity_prompt") or "",
    }


def _claim_via_api_or_disk(
    settings: Settings,
    *,
    run_id: str | None = None,
    model_source: str = "client",
    model_label: str = "",
    require_auto_claim: bool = True,
    project_id: str = "",
    repo_path: str = "",
) -> dict[str, object] | None:
    payload = {
        "run_id": run_id or "",
        "model_source": model_source,
        "model_label": model_label,
        "require_auto_claim": require_auto_claim,
        "project_id": project_id,
        "repo_path": repo_path,
    }
    try:
        web_base = (os.environ.get("BUGFIX_WEB_URL") or settings.web_url).rstrip("/")
        resp = httpx.post(f"{web_base}/api/runs/claim", json=payload, timeout=1.5)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("claimed") and isinstance(data.get("run"), dict):
                return _format_claimed_payload(settings, data["run"])
            return None
    except httpx.HTTPError:
        pass

    runner = WorkflowRunner(settings)
    rec = runner.claim_next_ready_run(
        model_source=model_source,
        model_label=model_label,
        run_id=run_id,
        require_auto_claim=require_auto_claim,
        project_id=project_id,
        repo_path=repo_path,
        default_project_id=settings.antigravity_target_project_id,
        default_repo_path=settings.target_repo_path,
    )
    if not rec:
        return None
    return _format_claimed_payload(settings, rec.model_dump())


@ops_app.command("claim-ready")
def ops_claim_ready(
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选指定要认领的 run_id"),
    model_source: str = typer.Option("client", "--model-source", help="认领模型来源标记: client|web"),
    model_label: str = typer.Option("Orchestrator Gemini 4 Neon High", "--model-label", help="客户端模型名称"),
    include_manual: bool = typer.Option(False, "--include-manual", help="同时认领未勾选自动认领的 ready 任务"),
    project_id: Optional[str] = typer.Option(None, "--project-id", help="可选按 Antigravity 项目 ID 过滤"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选按目标仓库路径过滤"),
) -> None:
    """认领一个待执行的 ready 任务并切换为 running 状态。"""
    settings = get_settings()
    claimed = _claim_via_api_or_disk(
        settings,
        run_id=run_id,
        model_source=model_source,
        model_label=model_label,
        require_auto_claim=not include_manual,
        project_id=(project_id or "").strip(),
        repo_path=str(repo.resolve()) if repo is not None else "",
    )
    if not claimed:
        typer.echo(json.dumps({"claimed": False, "run_id": None}, ensure_ascii=False, indent=2))
        return
    typer.echo(json.dumps(claimed, ensure_ascii=False, indent=2))


@ops_app.command("wait-ready")
def ops_wait_ready(
    poll_interval: float = typer.Option(1.0, "--poll-interval", help="轮询间隔（秒）"),
    timeout: float = typer.Option(0.0, "--timeout", help="超时时间（秒），0 表示持续等待直到命中"),
    claim: bool = typer.Option(True, "--claim/--no-claim", help="命中后是否原子认领该任务"),
    model_source: str = typer.Option("client", "--model-source", help="认领模型来源标记"),
    model_label: str = typer.Option("Orchestrator Gemini 4 Neon High", "--model-label", help="客户端模型名称"),
    include_manual: bool = typer.Option(False, "--include-manual", help="同时监听未开启自动认领的 ready 任务"),
    project_id: Optional[str] = typer.Option(None, "--project-id", help="可选按 Antigravity 项目 ID 过滤"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选按目标仓库路径过滤"),
) -> None:
    """零 Token 阻塞监听 Web 队列中的 ready 任务；一旦发现立即认领并输出任务 JSON 退出。"""
    settings = get_settings()
    runner = WorkflowRunner(settings)
    filter_pid = (project_id or "").strip()
    filter_repo = str(repo.resolve()) if repo is not None else ""
    pid = os.getpid()
    stop_requested = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_term = signal.signal(signal.SIGTERM, _on_signal) if is_main_thread else None
    prev_int = signal.signal(signal.SIGINT, _on_signal) if is_main_thread else None

    start_ts = time.monotonic()
    last_hb = 0.0
    try:
        runner.write_watcher_heartbeat(pid, model_label=model_label, mode=model_source)
        last_hb = time.monotonic()

        while not stop_requested:
            now_mono = time.monotonic()
            if now_mono - last_hb >= 3.0:
                runner.write_watcher_heartbeat(pid, model_label=model_label, mode=model_source)
                last_hb = now_mono

            if claim:
                claimed = _claim_via_api_or_disk(
                    settings,
                    model_source=model_source,
                    model_label=model_label,
                    require_auto_claim=not include_manual,
                    project_id=filter_pid,
                    repo_path=filter_repo,
                )
                if claimed:
                    typer.echo(json.dumps(claimed, ensure_ascii=False, indent=2))
                    return
            else:
                ready_list = runner.list_claimable_ready_runs(
                    model_source=model_source,
                    require_auto_claim=not include_manual,
                    project_id=filter_pid,
                    repo_path=filter_repo,
                    default_project_id=settings.antigravity_target_project_id,
                    default_repo_path=settings.target_repo_path,
                )
                if ready_list:
                    typer.echo(json.dumps(_format_claimed_payload(settings, ready_list[0].model_dump()), ensure_ascii=False, indent=2))
                    return

            if timeout > 0 and (time.monotonic() - start_ts) >= timeout:
                typer.echo(json.dumps({"claimed": False, "timed_out": True}, ensure_ascii=False, indent=2))
                return

            time.sleep(max(0.05, poll_interval))

        typer.echo(json.dumps({"claimed": False, "interrupted": True}, ensure_ascii=False, indent=2))
    finally:
        runner.clear_watcher_heartbeat(pid)
        if is_main_thread:
            if prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
            if prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)
