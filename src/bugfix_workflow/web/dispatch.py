"""Zero-key run persistence and Antigravity conversation dispatch/reconciliation."""

from __future__ import annotations

import base64
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from bugfix_workflow.config import Settings
from bugfix_workflow.integrations.antigravity_client import (
    AntigravityClient,
    AntigravityClientError,
    AntigravityConversationNotFoundError,
)
from bugfix_workflow.models import (
    BugInput,
    RunOptions,
    RunRecord,
    StageProgress,
    WorkflowEvent,
    normalize_dynamic_stages,
    utc_now_iso,
)
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.prompt_builder import _build_antigravity_prompt, _resolve_model_label


def _persist_zero_key_task(
    cfg: Settings,
    runner: WorkflowRunner,
    bug: BugInput,
    opts: RunOptions,
    *,
    project_id: str = "",
    project_name: str = "",
    repo_path: str = "",
    template_key: str = "",
    template_id: str = "",
    initial_stages: list[StageProgress | dict[str, Any]] | None = None,
) -> RunRecord:
    run_id = uuid.uuid4().hex[:12]
    run_dir = (cfg.runs_dir / run_id).resolve()
    att_dir = run_dir / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)

    saved_images: list[str] = []
    saved_filenames: list[str] = []
    for idx, img in enumerate(bug.images, start=1):
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", img.filename).strip("_") or f"image_{idx}.png"
        fname = f"{idx}_{safe_name}"
        img_path = att_dir / fname
        img_path.write_bytes(base64.b64decode(img.data_base64))
        saved_images.append(str(img_path))
        saved_filenames.append(fname)

    (run_dir / "issue.json").write_text(bug.model_dump_json(indent=2), encoding="utf-8")

    eff_repo_path = repo_path or str(cfg.target_repo_path)
    eff_project_name = project_name or Path(eff_repo_path).name
    eff_project_id = project_id or cfg.antigravity_target_project_id

    commit_branch = (opts.commit_branch or cfg.target_commit_branch).strip()
    is_git_repo = (Path(eff_repo_path) / ".git").exists()
    branch_label = (
        "非 Git 仓库（直接工作区）"
        if not is_git_repo
        else ("每次新建独立分支" if commit_branch == "__new__" else (commit_branch or "当前分支"))
    )

    all_tpls, default_tpl_id = runner.list_workflow_templates(project_key=template_key)
    chosen_tpl_id = (template_id or "").strip() or default_tpl_id
    chosen_tpl = next((t for t in all_tpls if t.id == chosen_tpl_id), None)
    if template_id.strip() and chosen_tpl is None:
        raise HTTPException(status_code=404, detail=f"未找到流程模板: {template_id}")
    resolved_tpl_id = chosen_tpl.id if chosen_tpl else "builtin_bugfix"
    resolved_tpl_name = chosen_tpl.name if chosen_tpl else "Bug 修复流程"

    if initial_stages is not None:
        stages = normalize_dynamic_stages(initial_stages)
    else:
        stages = runner.load_workflow_template(project_key=template_key, template_id=resolved_tpl_id)
    now = utc_now_iso()
    first_node_key = "" if not stages else "intake"
    if stages:
        if stages[0].key == "intake" and stages[0].enabled and initial_stages is None:
            stages[0].status = "done"
            stages[0].started_at = now
            stages[0].finished_at = now
            stages[0].detail = f"任务信息与 {len(saved_images)} 张截图已就绪"
            next_waiting = next((st for st in stages[1:] if st.enabled), None)
            if next_waiting is not None:
                next_waiting.status = "waiting"
                next_waiting.detail = (
                    "已加入客户端自动认领队列，等待客户端自动接单..."
                    if opts.auto_claim and opts.model_source == "client"
                    else "等待 Antigravity 开始执行"
                )
        else:
            first_waiting = next((st for st in stages if st.enabled), None)
            if first_waiting is not None:
                first_node_key = first_waiting.key
                if first_waiting.status == "pending":
                    first_waiting.status = "waiting"
                if not first_waiting.detail:
                    first_waiting.detail = (
                        "已加入客户端自动认领队列，等待客户端自动接单..."
                        if opts.auto_claim and opts.model_source == "client"
                        else "等待 Antigravity 开始执行"
                    )

    md_lines = [
        f"# {bug.issue_key or run_id}: {bug.title}",
        "",
        f"- **运行 ID**: {run_id}",
        f"- **目标项目**: {eff_project_name}",
        f"- **仓库路径**: {eff_repo_path}",
        f"- **流程模板**: {resolved_tpl_name} ({resolved_tpl_id})",
        f"- **来源**: {bug.source}",
        f"- **目标提交分支**: {branch_label}",
        f"- **提交 GitLab MR**: {'是 (--submit-mr)' if opts.submit_mr else '否 (仅本地 Dry-Run 校验)'}",
        f"- **校验策略**: {'变更文件定向 ESLint + 全量 vue-tsc (--typecheck)' if opts.run_typecheck else '按 60-testing-review.mdc 仅跑变更文件定向 ESLint（不跑全量 vue-tsc）'}",
    ]
    if bug.issue_url:
        md_lines.append(f"- **Jira 链接**: {bug.issue_url}")
    md_lines.extend(["", "## 任务描述", bug.description or "(无描述)"])
    if bug.comments:
        md_lines.extend(["", "## 评论记录", *[f"- {c}" for c in bug.comments]])
    if saved_images:
        md_lines.extend(["", "## 本地截图路径", *[f"- {p}" for p in saved_images]])

    issue_md_path = run_dir / "issue.md"
    issue_md_path.write_text("\n".join(md_lines), encoding="utf-8")

    prompt = _build_antigravity_prompt(
        run_id,
        bug,
        issue_md_path,
        saved_images,
        opts,
        default_commit_branch=cfg.target_commit_branch,
        stages=stages,
        project_name=eff_project_name,
        target_repo_path=Path(eff_repo_path),
        template_id=resolved_tpl_id,
        template_name=resolved_tpl_name,
        plugin_root=cfg.plugin_root,
    )

    report = "\n".join(
        [
            f"# AutoFlow 任务记录 ({run_id})",
            "",
            "\n".join(md_lines),
        ]
    )

    rec = RunRecord(
        run_id=run_id,
        project_id=eff_project_id,
        project_name=eff_project_name,
        repo_path=eff_repo_path,
        template_id=resolved_tpl_id,
        template_name=resolved_tpl_name,
        status="ready",
        current_node=first_node_key,
        bug=bug,
        options=opts,
        stages=stages,
        attachments=saved_filenames,
        report_markdown=report,
        antigravity_prompt=prompt,
        events=[
            WorkflowEvent(
                node=first_node_key,
                level="success",
                message=f"已使用模板「{resolved_tpl_name}」创建任务（附件 {len(saved_images)} 张）。",
            )
        ],
    )
    runner.save_record(rec)
    return rec


def _reconcile_running_conversation(
    runner: WorkflowRunner,
    ag_client: AntigravityClient,
    rec: RunRecord,
) -> RunRecord:
    """Reconcile a running run with its Antigravity conversation state (deleted or idle)."""
    if rec.status != "running" or not rec.antigravity_conversation_id or not ag_client.is_available:
        return rec
    try:
        run_state = ag_client.get_conversation_run_state(rec.antigravity_conversation_id)
    except AntigravityConversationNotFoundError:
        active_stage = next((s for s in rec.stages if s.status in ("running", "retrying")), None)
        updated = runner.update_run_progress(
            rec.run_id,
            stage_key=active_stage.key if active_stage else None,
            stage_status="failed" if active_stage else None,
            run_status="handoff",
            level="warning",
            message="对应的 Antigravity 对话已不存在（可能已被删除），可点击「在目标项目重新发起对话」重新开始或删除此记录。",
            error="关联的 Antigravity 对话已不存在（可能已被删除）",
        )
        return updated or rec
    except AntigravityClientError:
        return rec

    if run_state == "RUN_STATE_IDLE":
        updated = runner.update_run_progress(
            rec.run_id,
            run_status="handoff",
            level="warning",
            message="Antigravity 会话已结束，但尚未收到最终交付状态，请检查对话或日志确认。",
        )
        return updated or rec
    return rec


def _start_conversation_monitor(
    runner: WorkflowRunner,
    ag_client: AntigravityClient,
    run_id: str,
    conv_id: str,
) -> None:
    """Poll Antigravity conversation state so UI never stays stuck in running if conversation stops."""

    def _watch() -> None:
        max_checks = 360  # 30 minutes at 5s interval
        for _ in range(max_checks):
            time.sleep(5)
            latest = runner.get_run(run_id)
            if not latest or latest.status not in ("running", "queued"):
                return
            try:
                run_state = ag_client.get_conversation_run_state(conv_id)
            except AntigravityConversationNotFoundError:
                _reconcile_running_conversation(runner, ag_client, latest)
                return
            except AntigravityClientError:
                continue
            if run_state == "RUN_STATE_IDLE":
                # Give any final step-update HTTP/disk write a brief grace period
                time.sleep(1.5)
                recheck = runner.get_run(run_id)
                if recheck and recheck.status == "running":
                    _reconcile_running_conversation(runner, ag_client, recheck)
                return

    threading.Thread(target=_watch, name=f"ag-watch-{run_id}", daemon=True).start()


def _dispatch_to_antigravity(
    runner: WorkflowRunner,
    ag_client: AntigravityClient,
    rec: RunRecord,
    model: str | None = None,
    project_id: str | None = None,
    target_repo_name: str = "",
) -> RunRecord:
    chosen_model = (model if model is not None else (rec.options.model or "gemini-4-neon-high")).strip()
    if chosen_model == "":
        chosen_model = "client_default"
    title_prefix = rec.bug.issue_key or rec.run_id
    conv_id = ag_client.create_conversation(
        title=f"AutoFlow {title_prefix}: {rec.bug.title[:40]}",
        prompt_text=rec.antigravity_prompt,
        tags=["auto-bugfix", f"run:{rec.run_id}"],
        model=None if chosen_model == "client_default" else chosen_model,
        project_id=project_id,
    )
    rec.antigravity_conversation_id = conv_id
    rec.options.model = "" if chosen_model == "client_default" else chosen_model
    rec.options.model_source = "web"
    rec.options.model_label = _resolve_model_label(chosen_model)
    runner.save_record(rec)

    active_key = next(
        (s.key for s in rec.stages if s.key == "rules" and s.enabled),
        next(
            (s.key for s in rec.stages if s.enabled and s.status in ("waiting", "pending")),
            rec.stages[0].key if rec.stages else "rules",
        ),
    )
    proj_hint = f"目标项目（{target_repo_name}）" if target_repo_name else "目标项目"
    updated = runner.update_run_progress(
        rec.run_id,
        stage_key=active_key,
        stage_status="running",
        run_status="running",
        level="info",
        message=f"已自动在{proj_hint}新建 Antigravity 对话（模型：{rec.options.model_label}，会话 {conv_id[:8]}），正在开始执行...",
    )
    _start_conversation_monitor(runner, ag_client, rec.run_id, conv_id)
    return updated or rec
