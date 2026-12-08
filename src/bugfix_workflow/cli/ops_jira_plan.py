"""Ops subcommands for Jira fetching, dynamic stage planning, template updates, and step reporting."""

from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from typing import Optional

import httpx
import typer

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.cli.common import _report_progress, _resolve_cfg_for_ops
from bugfix_workflow.models import normalize_dynamic_stages
from bugfix_workflow.project_context import ProjectContext, make_profile_key, resolve_effective_settings
from bugfix_workflow.runner import WorkflowRunner


@cli_mod.ops_app.command("jira-list")
def ops_jira_list(
    limit: int = typer.Option(20, "--limit", "-n", help="最多展示条数"),
    json_out: bool = typer.Option(True, "--json-out/--no-json-out", help="以 JSON 格式输出"),
) -> None:
    """列出 Jira 中“仅我的问题”待修复单据（免 Key 模式）。"""
    settings = cli_mod.get_settings()
    if not settings.jira_configured:
        typer.echo(json.dumps({"error": "Jira 凭据未配置，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。"}, ensure_ascii=False))
        raise typer.Exit(code=1)

    with cli_mod.JiraClient(settings) as client:
        issues = client.list_my_issues(max_results=limit)

    if json_out:
        typer.echo(json.dumps({"issues": [i.model_dump() for i in issues]}, ensure_ascii=False, indent=2))
        return

    for iss in issues:
        typer.echo(f"{iss.key}\t{iss.status}\t{iss.priority}\t{iss.summary}")


@cli_mod.ops_app.command("jira-fetch")
def ops_jira_fetch(
    issue_key: str = typer.Argument(..., help="Jira 单号，例如 HAFACTORY-123"),
    out_dir: Optional[Path] = typer.Option(None, "--out-dir", help="输出目录，默认写入 .runs/jira-<key>"),
) -> None:
    """拉取指定 Jira 单号详情与图片附件到本地磁盘，输出 JSON。"""
    settings = cli_mod.get_settings()
    if not settings.jira_configured:
        typer.echo(json.dumps({"error": "Jira 凭据未配置，请先在 .env 中填写 JIRA_TOKEN 或用户名密码。"}, ensure_ascii=False))
        raise typer.Exit(code=1)

    clean_key = issue_key.strip().upper()
    with cli_mod.JiraClient(settings) as client:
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


@cli_mod.ops_app.command("plan-set")
def ops_plan_set(
    run_id: str = typer.Option(..., "--run-id", help="运行 ID"),
    stages_json: str = typer.Option(..., "--stages-json", help="流程节点 JSON 数组、@文件路径 或 -（标准输入）"),
    message: str = typer.Option("", "--message", help="规划说明"),
    run_status: Optional[str] = typer.Option(None, "--run-status", help="queued|ready|running|completed|handoff|failed"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    model_source: Optional[str] = typer.Option(None, "--model-source", help="web|client"),
    model_label: Optional[str] = typer.Option(None, "--model-label", help="模型展示名称"),
) -> None:
    """为当前任务动态设置/替换工作流节点列表（空模板自动规划模式使用）。"""
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    raw_text = stages_json.strip()
    if raw_text == "-":
        raw_text = typer.get_text_stream("stdin").read()
    elif raw_text.startswith("@"):
        raw_text = Path(raw_text[1:]).expanduser().read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    stage_items = parsed.get("stages") if isinstance(parsed, dict) else parsed
    if not isinstance(stage_items, list):
        raise typer.BadParameter("--stages-json 必须为节点对象数组或包含 stages 数组的对象")

    normalized = normalize_dynamic_stages(stage_items)
    runner = WorkflowRunner(settings)
    updated = runner.set_run_stages(
        run_id,
        normalized,
        message=message,
        run_status=run_status,
        model_source=model_source,
        model_label=model_label,
    )
    if not updated:
        raise typer.BadParameter(f"未找到运行记录: {run_id}")

    try:
        web_base = (os.environ.get("BUGFIX_WEB_URL") or settings.web_url).rstrip("/")
        cli_mod.httpx.put(
            f"{web_base}/api/runs/{run_id}/stages",
            json={
                "stages": [s.model_dump() for s in normalized],
                "message": message,
                "run_status": run_status,
                "model_source": model_source,
                "model_label": model_label,
            },
            timeout=1.0,
        )
    except httpx.HTTPError:
        pass

    typer.echo(
        json.dumps(
            {
                "updated": True,
                "run_id": run_id,
                "stage_count": len(updated.stages),
                "stages": [{"key": s.key, "label": s.label, "status": s.status} for s in updated.stages],
            },
            ensure_ascii=False,
        )
    )


@cli_mod.ops_app.command("template-update")
def ops_template_update(
    template_id: str = typer.Option(..., "--template-id", help="流程模板 ID"),
    stages_json: str = typer.Option(..., "--stages-json", help="流程节点 JSON 数组、@文件路径 或 -（标准输入）"),
    name: Optional[str] = typer.Option(None, "--name", help="可选：更新模板名称"),
    description: Optional[str] = typer.Option(None, "--description", help="可选：更新模板描述"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选：目标仓库路径"),
    project_id: Optional[str] = typer.Option(None, "--project-id", help="可选：项目 ID"),
) -> None:
    """更新自定义流程模板的节点列表（用于删除/调整节点后的自动化优化写回）。"""
    base_cfg = cli_mod.get_settings()
    ctx = ProjectContext(
        project_id=(project_id or "").strip(),
        repo_path=str(repo.resolve()) if repo is not None else "",
    )
    eff_cfg, _, is_default = resolve_effective_settings(base_cfg, ctx, runs_dir=base_cfg.runs_dir)
    tpl_key = "" if is_default else make_profile_key(eff_cfg.antigravity_target_project_id, eff_cfg.target_repo_path)

    raw_text = stages_json.strip()
    if raw_text == "-":
        raw_text = typer.get_text_stream("stdin").read()
    elif raw_text.startswith("@"):
        raw_text = Path(raw_text[1:]).expanduser().read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    stage_items = parsed.get("stages") if isinstance(parsed, dict) else parsed
    if not isinstance(stage_items, list):
        raise typer.BadParameter("--stages-json 必须为节点对象数组或包含 stages 数组的对象")

    normalized = normalize_dynamic_stages(stage_items)
    runner = WorkflowRunner(eff_cfg)
    try:
        updated_tpl = runner.update_workflow_template(
            template_id,
            name=name,
            description=description,
            stages=normalized,
            project_key=tpl_key,
        )
    except KeyError:
        if not tpl_key:
            raise typer.BadParameter(f"模板不存在: {template_id}")
        try:
            updated_tpl = runner.update_workflow_template(
                template_id,
                name=name,
                description=description,
                stages=normalized,
                project_key="",
            )
        except (KeyError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(
        json.dumps(
            {
                "updated": True,
                "template_id": updated_tpl.id,
                "name": updated_tpl.name,
                "stages": [
                    {"key": s.key, "label": s.label, "enabled": s.enabled}
                    for s in updated_tpl.stages
                ],
            },
            ensure_ascii=False,
        )
    )


@cli_mod.ops_app.command("step-update")
def ops_step_update(
    run_id: str = typer.Option(..., "--run-id", help="运行 ID"),
    stage: str = typer.Option(..., "--stage", help="阶段 key（内置或动态规划节点 key）"),
    stage_status: str = typer.Option("running", "--stage-status", help="pending|waiting|running|retrying|done|failed|skipped"),
    done_stages: Optional[str] = typer.Option(
        None,
        "--done-stages",
        help="可选：逗号分隔的前置已完成阶段 key（如 intake,rules），在更新当前阶段前批量标记为 done",
    ),
    label: Optional[str] = typer.Option(None, "--label", help="可选节点标题（动态新增或更新节点名称）"),
    description: Optional[str] = typer.Option(None, "--description", help="可选节点简短描述"),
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
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    done_keys: list[str] = []
    if done_stages:
        seen: set[str] = set()
        for raw_key in done_stages.split(","):
            key = raw_key.strip()
            if not key or key == stage or key in seen:
                continue
            seen.add(key)
            done_keys.append(key)
            _report_progress(
                settings,
                run_id,
                stage_key=key,
                stage_status="done",
                message=f"已完成前置阶段 {key}",
            )

    changed_files: list[str] | None = None
    diff_text: str | None = None
    if worktree and worktree.exists():
        sandbox = cli_mod.GitSandbox.from_existing_worktree(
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
        stage_label=label,
        stage_description=description,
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
    out: dict[str, object] = {"updated": True, "run_id": run_id, "stage": stage, "stage_status": stage_status}
    if done_keys:
        out["done_stages"] = done_keys
    typer.echo(json.dumps(out, ensure_ascii=False))
