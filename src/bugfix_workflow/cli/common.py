"""Shared CLI helpers for image loading, output formatting, scope resolution, and progress reporting."""

from __future__ import annotations

import base64
import mimetypes
import os
from pathlib import Path

import httpx
import typer
from rich.panel import Panel

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings
from bugfix_workflow.models import DeliverResult, ImageInput, VerifyResult
from bugfix_workflow.project_context import ProjectContext, resolve_effective_settings
from bugfix_workflow.runner import WorkflowRunner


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
    cli_mod.console.print(Panel("\n".join(lines), title="执行结果", border_style=color))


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
    stage_label: str | None = None,
    stage_description: str | None = None,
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
        stage_label=stage_label,
        stage_description=stage_description,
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
        "stage_label": stage_label,
        "stage_description": stage_description,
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
        cli_mod.httpx.post(
            f"{web_base}/api/runs/{run_id}/progress",
            json=payload,
            timeout=1.0,
        )
    except httpx.HTTPError:
        pass
