"""Ops subcommands for claiming ready runs and running the zero-token watcher."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Optional

import httpx
import typer

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings
from bugfix_workflow.runner import WorkflowRunner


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
        resp = cli_mod.httpx.post(f"{web_base}/api/runs/claim", json=payload, timeout=1.5)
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


@cli_mod.ops_app.command("claim-ready")
def ops_claim_ready(
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选指定要认领的 run_id"),
    model_source: str = typer.Option("client", "--model-source", help="认领模型来源标记: client|web"),
    model_label: str = typer.Option("Orchestrator Gemini 4 Neon High", "--model-label", help="客户端模型名称"),
    include_manual: bool = typer.Option(False, "--include-manual", help="同时认领未勾选自动认领的 ready 任务"),
    project_id: Optional[str] = typer.Option(None, "--project-id", help="可选按 Antigravity 项目 ID 过滤"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选按目标仓库路径过滤"),
) -> None:
    """认领一个待执行的 ready 任务并切换为 running 状态。"""
    settings = cli_mod.get_settings()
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


@cli_mod.ops_app.command("wait-ready")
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
    settings = cli_mod.get_settings()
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
