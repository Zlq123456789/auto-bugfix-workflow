"""FastAPI application exposing settings, one-click Antigravity dispatch, and live 8-stage UI."""

from __future__ import annotations

import base64
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from bugfix_workflow.config import ANTIGRAVITY_MODEL_OPTIONS, Settings, get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import (
    AntigravityClient,
    AntigravityClientError,
    AntigravityConversationNotFoundError,
)
from bugfix_workflow.integrations.jira_client import JiraClient, JiraClientError
from bugfix_workflow.models import (
    DEFAULT_STAGE_META,
    BugInput,
    DeliverResult,
    ImageInput,
    RunOptions,
    RunRecord,
    StageProgress,
    VerifyResult,
    WorkflowEvent,
    utc_now_iso,
)
from bugfix_workflow.node_executor import run_node_chain
from bugfix_workflow.project_context import (
    ProjectContext,
    enrich_project_context,
    is_default_project_context,
    list_known_projects,
    make_profile_key,
    parse_project_context_header,
    resolve_effective_settings,
    save_project_profile_settings,
)
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.workspace.git_sandbox import list_repo_branches

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


class JiraRunRequest(BaseModel):
    issue_key: str
    submit_mr: bool = False
    run_typecheck: bool = False
    run_unit_test: bool = False
    post_jira_comment: bool = False
    keep_worktree: bool = False
    auto_claim: bool = True
    confirm_plan: bool = False
    commit_branch: str = ""
    model: str = ""
    execution_mode: Literal["web", "client"] = "web"
    template_id: str = ""


class DecisionSubmitRequest(BaseModel):
    option_id: str = ""
    user_note: str = ""


class DispatchRequest(BaseModel):
    model: str = ""
    commit_branch: str = ""


class ClaimRunRequest(BaseModel):
    run_id: str = ""
    model_source: str = "client"
    model_label: str = ""
    require_auto_claim: bool = True
    project_id: str = ""
    repo_path: str = ""


class SettingsUpdateRequest(BaseModel):
    antigravity_model: str = ""
    antigravity_target_project_id: str = ""
    target_commit_branch: str = ""
    target_base_branch: str = ""
    jira_base_url: str = "http://jira.imeshcloud.com"
    jira_auth_type: Literal["pat", "basic"] = "basic"
    jira_username: str = ""
    jira_password: str = ""
    jira_token: str = ""
    jira_project_key: str = ""
    jira_board_id: int | None = None
    jira_quick_filter_id: int | None = None
    gitlab_base_url: str = "http://172.16.252.110:8090"
    gitlab_project_path: str = ""
    gitlab_private_token: str = ""
    gitlab_mr_mode: Literal["auto", "push_options", "api"] = "auto"
    test_jira: bool = False


class ProgressUpdateRequest(BaseModel):
    stage_key: str | None = None
    stage_status: str | None = None
    message: str = ""
    level: Literal["info", "success", "warning", "error"] = "info"
    run_status: Literal["queued", "ready", "running", "waiting_input", "completed", "handoff", "failed"] | None = None
    changed_files: list[str] | None = None
    diff_text: str | None = None
    verify_result: dict[str, Any] | None = None
    deliver_result: dict[str, Any] | None = None
    report_markdown: str | None = None
    error: str | None = None
    model_source: Literal["", "web", "client"] | None = None
    model_label: str | None = None
    output_log: str | None = None


class NodeCreateRequest(BaseModel):
    after_key: str = "deliver"
    label: str
    description: str = ""
    instruction: str = ""
    action_type: Literal["ai_task", "git_push", "git_merge", "shell_cmd"] = "ai_task"
    params: dict[str, Any] = {}
    enabled: bool = True


class NodeUpdateRequest(BaseModel):
    label: str | None = None
    description: str | None = None
    instruction: str | None = None
    action_type: Literal["ai_task", "git_push", "git_merge", "shell_cmd"] | None = None
    params: dict[str, Any] | None = None
    enabled: bool | None = None
    status: Literal["pending", "waiting", "running", "retrying", "done", "failed", "skipped"] | None = None
    detail: str | None = None


class NodeExecuteRequest(BaseModel):
    model: str = ""
    execution_mode: Literal["web", "client"] = "web"
    continue_after: bool = False


class WorkflowTemplateRequest(BaseModel):
    run_id: str | None = None
    stages: list[StageProgress] | None = None


class TemplateCreateRequest(BaseModel):
    name: str
    description: str = ""
    base_template_id: str = ""
    run_id: str | None = None
    stages: list[StageProgress] | None = None
    set_default: bool = False


class TemplateUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    stages: list[StageProgress] | None = None
    set_default: bool | None = None


def _resolve_model_label(model_id: str) -> str:
    if not model_id or model_id == "client_default":
        return "跟随客户端默认"
    for opt in ANTIGRAVITY_MODEL_OPTIONS:
        if opt["id"] == model_id:
            return opt["label"].replace("（推荐 / 默认）", "")
    return model_id


def _safe_settings_view(
    cfg: Settings,
    ag_connected: bool,
    watcher_status: dict[str, object] | None = None,
    *,
    active_ctx: ProjectContext | None = None,
    known_projects: list[dict[str, str]] | None = None,
    is_default_project: bool = True,
) -> dict[str, object]:
    repo_name = (active_ctx.project_name if active_ctx and active_ctx.project_name else "") or cfg.target_repo_path.name
    is_git_repo = (cfg.target_repo_path / ".git").exists()
    return {
        "gemini_configured": cfg.gemini_configured,
        "gemini_model": cfg.gemini_model,
        "antigravity_connected": ag_connected,
        "auto_claim_watcher": watcher_status or {"active": False, "pid": None, "model_label": "", "mode": "", "updated_at": ""},
        "antigravity_model": cfg.antigravity_model,
        "antigravity_target_project_id": cfg.antigravity_target_project_id,
        "antigravity_model_options": ANTIGRAVITY_MODEL_OPTIONS,
        "jira_configured": cfg.jira_configured,
        "jira_project_configured": bool(cfg.jira_configured and cfg.jira_project_key.strip()),
        "jira_base_url": cfg.jira_base_url,
        "jira_auth_type": cfg.jira_auth_type,
        "jira_username": cfg.jira_username,
        "jira_has_password": bool(cfg.jira_password.strip()),
        "jira_has_token": bool(cfg.jira_token.strip()),
        "jira_project_key": cfg.jira_project_key,
        "jira_board_id": cfg.jira_board_id,
        "jira_quick_filter_id": cfg.jira_quick_filter_id,
        "gitlab_configured": cfg.gitlab_configured,
        "gitlab_base_url": cfg.gitlab_base_url,
        "gitlab_project_path": cfg.gitlab_project_path,
        "gitlab_has_token": bool(cfg.gitlab_private_token.strip()),
        "gitlab_mr_mode": cfg.gitlab_mr_mode,
        "gitlab_use_api": cfg.gitlab_use_api,
        "target_repo_path": str(cfg.target_repo_path),
        "target_repo_name": repo_name,
        "target_commit_branch": cfg.target_commit_branch,
        "target_base_branch": cfg.target_base_branch,
        "dry_run_default": cfg.dry_run,
        "active_project_id": cfg.antigravity_target_project_id,
        "active_project_name": repo_name,
        "active_repo_path": str(cfg.target_repo_path),
        "active_view_mode": (active_ctx.view_mode if active_ctx and active_ctx.view_mode else "standalone"),
        "is_default_project": is_default_project,
        "is_git_repo": is_git_repo,
        "known_projects": known_projects or [],
    }


def _build_antigravity_prompt(
    run_id: str,
    bug: BugInput,
    issue_md_path: Path,
    saved_images: list[str],
    opts: RunOptions,
    default_commit_branch: str = "",
    stages: list[StageProgress] | None = None,
    *,
    project_name: str = "",
    target_repo_path: Path | None = None,
    template_id: str = "",
    template_name: str = "",
    plugin_root: Path | None = None,
) -> str:
    submit_flag = "--submit-mr" if opts.submit_mr else "不传 --submit-mr（仅本地提交和校验）"
    tc_flag = (
        "verify 时加 --typecheck 运行全量类型检查"
        if opts.run_typecheck
        else "按 60-testing-review.mdc 仅跑变更文件定向 ESLint（verify 默认不跑全量 vue-tsc；非前端项目则跑对应测试/检查）"
    )
    jira_comment_flag = "并在提 MR 后加 --post-jira-comment" if opts.post_jira_comment else ""
    is_git_repo = bool(target_repo_path and (target_repo_path / ".git").exists()) if target_repo_path is not None else True
    branch_choice = (opts.commit_branch or default_commit_branch).strip()
    if not is_git_repo:
        branch_hint = f"当前目标目录（{target_repo_path}）暂未初始化 Git 仓库，请直接在项目目录内排查执行并调用 step-update 上报进度（无需 worktree-create）"
    elif branch_choice == "__new__" or not branch_choice:
        branch_hint = "worktree-create 时加 --new-branch 创建独立分支，deliver 时传入对应 --branch 且加 --new-branch"
    else:
        branch_hint = f"worktree-create 时传 --branch {branch_choice} 直接复用已有分支（不要新建 fix/... 分支），deliver 时同样传 --branch {branch_choice}"
    img_hint = (
        "请用 read_file 查看以下截图：\n" + "\n".join(f"- {p}" for p in saved_images)
        if saved_images
        else "无附件截图。"
    )

    is_default_bugfix = (not template_id or template_id == "builtin_bugfix") and bug.source == "jira"
    custom_notes: list[str] = []
    for st in stages or []:
        if not st.enabled:
            custom_notes.append(f"- [跳过节点 {st.key} ({st.label})]")
            continue
        default_inst = DEFAULT_STAGE_META.get(st.key, {}).get("instruction", "")
        if not is_default_bugfix or st.is_custom or (st.instruction and st.instruction != default_inst):
            extra = st.instruction.strip() or st.description.strip()
            custom_notes.append(f"- [{st.key} / {st.label} ({st.action_type})]: {extra}")
    rules_block = ""
    if custom_notes:
        heading = "流程节点清单与规则（请严格按所选模板阶段推进并上报）：" if not is_default_bugfix else "流程节点附加规则（以用户在视图中配置的为准）："
        rules_block = f"\n6. {heading}\n" + "\n".join(custom_notes)

    proj_desc = project_name or (target_repo_path.name if target_repo_path else "")
    repo_line = f"（目标项目：{proj_desc}，仓库路径：{target_repo_path}）" if target_repo_path else (f"（目标项目：{proj_desc}）" if proj_desc else "")
    tpl_line = f"（流程模板：{template_name}）" if template_name else ""
    skill_md = (plugin_root or (Path.home() / ".gemini/config/plugins/ha-auto-bugfix")) / "skills/ha-auto-bugfix/SKILL.md"

    return (
        f"请立即执行 AutoFlow 工作流任务（run_id={run_id}）{repo_line}{tpl_line}：\n"
        f"1. 首先用 read_file 读取 {skill_md} 了解工作流脚本规范，并按所选流程模板的节点步骤执行。\n"
        f"2. 读取任务详情文件：{issue_md_path}（若目标项目存在 GEMINI.md 或 .cursor/rules/*.mdc，请优先阅读目标项目规范）。\n"
        f"3. {img_hint}\n"
        f"4. 执行过程中务必在每一步（step-update、worktree-create、verify、deliver）传入 `--run-id {run_id}`，"
        f"让 AutoFlow 流程图实时更新当前进度与 Diff。\n"
        f"5. 分支要求：{branch_hint}；交付要求：{submit_flag}，{tc_flag}{jira_comment_flag}。{rules_block}\n"
        f"7. 任务标题：{bug.issue_key + ' - ' if bug.issue_key else ''}{bug.title}"
    )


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

    stages = runner.load_workflow_template(project_key=template_key, template_id=resolved_tpl_id)
    now = utc_now_iso()
    first_node_key = "intake"
    if stages:
        if stages[0].key == "intake" and stages[0].enabled:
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
                first_waiting.status = "waiting"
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


def create_app(
    settings: Settings | None = None,
    runner: WorkflowRunner | None = None,
    env_path: Path | None = None,
    ag_client_factory: Callable[[], AntigravityClient] | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    wf_runner = runner or WorkflowRunner(cfg)
    active_env_path = (env_path or (Path.cwd() / ".env")).resolve()
    state: dict[str, object] = {"settings": cfg, "runner": wf_runner, "reconcile_ts": {}}
    make_ag_client = ag_client_factory or (
        lambda: AntigravityClient(project_id=(state["settings"].antigravity_target_project_id or None))  # type: ignore[union-attr]
    )

    def _resolve_request_scope(
        request: Request,
        *,
        explicit_project_id: str = "",
        explicit_repo_path: str = "",
    ) -> tuple[Settings, ProjectContext, bool]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        ctx = parse_project_context_header(request.headers.get("x-bugfix-context"))
        qp_pid = (explicit_project_id or request.query_params.get("project_id") or "").strip()
        qp_repo = (explicit_repo_path or request.query_params.get("repo_path") or "").strip()
        qp_name = (request.query_params.get("project_name") or "").strip()
        if qp_pid:
            ctx.project_id = qp_pid
        if qp_repo:
            ctx.repo_path = qp_repo
        if qp_name:
            ctx.project_name = qp_name
        ctx = enrich_project_context(ctx, runs_dir=cur_runner.runs_dir, make_ag_client=make_ag_client)
        return resolve_effective_settings(base_cfg, ctx, runs_dir=cur_runner.runs_dir)

    def _resolve_run_settings(rec: RunRecord) -> tuple[Settings, ProjectContext, bool]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        ctx = ProjectContext(
            project_id=rec.project_id,
            project_name=rec.project_name,
            repo_path=rec.repo_path,
        )
        return resolve_effective_settings(base_cfg, ctx, runs_dir=cur_runner.runs_dir)

    def _template_key_for_scope(eff_cfg: Settings, is_default: bool) -> str:
        if is_default:
            return ""
        return make_profile_key(eff_cfg.antigravity_target_project_id, eff_cfg.target_repo_path)

    def _maybe_reconcile_run(cur_runner: WorkflowRunner, rec: RunRecord) -> RunRecord:
        if rec.status != "running" or not rec.antigravity_conversation_id:
            return rec
        ts_map: dict[str, float] = state["reconcile_ts"]  # type: ignore[assignment]
        now_mono = time.monotonic()
        if len(ts_map) > 100:
            stale = [k for k, ts in ts_map.items() if now_mono - ts >= 60.0]
            for k in stale:
                ts_map.pop(k, None)
        if now_mono - ts_map.get(rec.run_id, 0.0) < 3.0:
            return rec
        ts_map[rec.run_id] = now_mono
        return _reconcile_running_conversation(cur_runner, make_ag_client(), rec)

    app = FastAPI(title="AutoFlow", version="0.1.0")

    _trusted_hosts = {"127.0.0.1", "localhost", "::1", "testserver", "bugfix.local"}

    @app.middleware("http")
    async def _local_origin_guard(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = (request.headers.get("origin") or "").strip()
            if origin and origin != "null":
                parsed = urlparse(origin)
                host = (parsed.hostname or "").lower()
                if host not in _trusted_hosts and parsed.netloc != request.url.netloc:
                    return JSONResponse({"detail": f"Untrusted Origin: {origin}"}, status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return STATIC_INDEX.read_text(encoding="utf-8")

    @app.get("/api/config")
    def get_config_status(request: Request) -> dict[str, object]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, resolved_ctx, is_default = _resolve_request_scope(request)
        return _safe_settings_view(
            eff_cfg,
            make_ag_client().is_available,
            cur_runner.get_watcher_status(),
            active_ctx=resolved_ctx,
            known_projects=list_known_projects(base_cfg, cur_runner.runs_dir),
            is_default_project=is_default,
        )

    @app.get("/api/settings")
    def get_settings_view(request: Request) -> dict[str, object]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, resolved_ctx, is_default = _resolve_request_scope(request)
        return _safe_settings_view(
            eff_cfg,
            make_ag_client().is_available,
            cur_runner.get_watcher_status(),
            active_ctx=resolved_ctx,
            known_projects=list_known_projects(base_cfg, cur_runner.runs_dir),
            is_default_project=is_default,
        )

    @app.get("/api/auto-claim/status")
    def get_auto_claim_status(request: Request) -> dict[str, object]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _resolved_ctx, _is_default = _resolve_request_scope(request)
        status = cur_runner.get_watcher_status()
        queue = cur_runner.list_claimable_ready_runs(
            model_source="client",
            require_auto_claim=True,
            project_id=eff_cfg.antigravity_target_project_id,
            repo_path=eff_cfg.target_repo_path,
            default_project_id=base_cfg.antigravity_target_project_id,
            default_repo_path=base_cfg.target_repo_path,
        )
        return {**status, "ready_queue_count": len(queue)}

    @app.get("/api/branches")
    def get_repo_branches(request: Request) -> dict[str, object]:
        eff_cfg, _resolved_ctx, is_default = _resolve_request_scope(request)
        is_git_repo = (eff_cfg.target_repo_path / ".git").exists()
        branches, current_branch = list_repo_branches(eff_cfg.target_repo_path)
        default_commit = (eff_cfg.target_commit_branch or "").strip() if is_git_repo else ""
        if is_git_repo and default_commit and default_commit not in branches and (is_default or current_branch):
            branches = [default_commit, *branches]
        return {
            "branches": branches,
            "current_branch": current_branch,
            "default_commit_branch": default_commit,
            "target_base_branch": eff_cfg.target_base_branch if is_git_repo else "",
            "is_git_repo": is_git_repo,
        }

    @app.post("/api/settings")
    def save_settings(request: Request, payload: SettingsUpdateRequest) -> dict[str, object]:
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, resolved_ctx, is_default = _resolve_request_scope(request)

        shared_updates: dict[str, str] = {
            "JIRA_BASE_URL": payload.jira_base_url.strip(),
            "JIRA_AUTH_TYPE": payload.jira_auth_type,
            "JIRA_USERNAME": payload.jira_username.strip(),
            "GITLAB_BASE_URL": payload.gitlab_base_url.strip(),
            "GITLAB_MR_MODE": payload.gitlab_mr_mode,
        }
        if payload.jira_password:
            shared_updates["JIRA_PASSWORD"] = payload.jira_password
        if payload.jira_token:
            shared_updates["JIRA_TOKEN"] = payload.jira_token
        if payload.gitlab_private_token:
            shared_updates["GITLAB_PRIVATE_TOKEN"] = payload.gitlab_private_token

        if is_default:
            shared_updates["JIRA_PROJECT_KEY"] = payload.jira_project_key.strip() or base_cfg.jira_project_key or "HAFACTORY"
            shared_updates["JIRA_BOARD_ID"] = str(payload.jira_board_id if payload.jira_board_id is not None else base_cfg.jira_board_id)
            shared_updates["JIRA_QUICK_FILTER_ID"] = str(payload.jira_quick_filter_id if payload.jira_quick_filter_id is not None else base_cfg.jira_quick_filter_id)
            shared_updates["GITLAB_PROJECT_PATH"] = payload.gitlab_project_path.strip() or base_cfg.gitlab_project_path
            if payload.antigravity_model.strip():
                shared_updates["ANTIGRAVITY_MODEL"] = payload.antigravity_model.strip()
            if payload.antigravity_target_project_id.strip() or not resolved_ctx.project_id:
                shared_updates["ANTIGRAVITY_TARGET_PROJECT_ID"] = payload.antigravity_target_project_id.strip()
            if payload.target_commit_branch.strip():
                shared_updates["TARGET_COMMIT_BRANCH"] = payload.target_commit_branch.strip()
            if payload.target_base_branch.strip():
                shared_updates["TARGET_BASE_BRANCH"] = payload.target_base_branch.strip()

        update_env_file(active_env_path, shared_updates)
        new_base_cfg = get_settings(env_file=active_env_path)
        state["settings"] = new_base_cfg
        cur_runner.update_settings(new_base_cfg)
        cur_runner_after: WorkflowRunner = cur_runner

        profile_updates: dict[str, Any] = {
            "antigravity_model": payload.antigravity_model.strip(),
            "target_commit_branch": payload.target_commit_branch.strip(),
            "target_base_branch": payload.target_base_branch.strip(),
            "jira_project_key": payload.jira_project_key.strip(),
            "jira_board_id": payload.jira_board_id,
            "jira_quick_filter_id": payload.jira_quick_filter_id,
            "gitlab_project_path": payload.gitlab_project_path.strip(),
        }
        if not is_default or resolved_ctx.project_id or resolved_ctx.repo_path:
            save_project_profile_settings(
                new_base_cfg,
                resolved_ctx,
                cur_runner_after.runs_dir,
                profile_updates,
            )

        new_eff_cfg, new_resolved_ctx, new_is_default = resolve_effective_settings(
            new_base_cfg,
            resolved_ctx,
            runs_dir=cur_runner_after.runs_dir,
        )

        jira_test = None
        if payload.test_jira:
            if not new_eff_cfg.jira_configured:
                jira_test = {"ok": False, "user": None, "error": "请填写完整的 Jira 账号密码或 PAT Token"}
            else:
                try:
                    with JiraClient(new_eff_cfg) as client:
                        user_info = client.test_connection()
                    jira_test = {"ok": True, "user": user_info, "error": ""}
                except JiraClientError as exc:
                    jira_test = {"ok": False, "user": None, "error": str(exc)}

        return {
            "saved": True,
            "settings": _safe_settings_view(
                new_eff_cfg,
                make_ag_client().is_available,
                cur_runner_after.get_watcher_status(),
                active_ctx=new_resolved_ctx,
                known_projects=list_known_projects(new_base_cfg, cur_runner_after.runs_dir),
                is_default_project=new_is_default,
            ),
            "jira_test": jira_test,
        }

    @app.get("/api/jira/issues")
    def list_jira_issues(request: Request, limit: int = 30):
        eff_cfg, resolved_ctx, _is_default = _resolve_request_scope(request)
        if not eff_cfg.jira_configured:
            raise HTTPException(status_code=400, detail="Jira 凭据未配置，请先在页面上方填写账号密码并保存")
        if not eff_cfg.jira_project_key.strip():
            proj_label = resolved_ctx.project_name or eff_cfg.target_repo_path.name
            raise HTTPException(
                status_code=400,
                detail=f"当前项目（{proj_label}）尚未绑定 Jira 项目 Key，请在「连接配置」中填写后保存，或直接使用「手动描述 + 截图」",
            )
        try:
            with JiraClient(eff_cfg) as client:
                issues = client.list_my_issues(max_results=limit)
            return {"issues": [i.model_dump() for i in issues]}
        except JiraClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    def _build_run_options(
        eff_cfg: Settings,
        *,
        execution_mode: str,
        model: str,
        commit_branch: str,
        submit_mr: bool,
        run_typecheck: bool,
        run_unit_test: bool,
        post_jira_comment: bool,
        keep_worktree: bool,
        auto_claim: bool,
        confirm_plan: bool,
    ) -> tuple[RunOptions, bool, str]:
        is_client_mode = execution_mode == "client"
        chosen_model = "" if is_client_mode else (model.strip() or eff_cfg.antigravity_model)
        chosen_branch = (commit_branch.strip() or eff_cfg.target_commit_branch).strip()
        opts = RunOptions(
            submit_mr=submit_mr,
            run_typecheck=run_typecheck,
            run_unit_test=run_unit_test,
            post_jira_comment=post_jira_comment,
            keep_worktree=keep_worktree,
            auto_claim=auto_claim if is_client_mode else False,
            confirm_plan=confirm_plan,
            commit_branch=chosen_branch,
            model=chosen_model,
            model_source="client" if is_client_mode else "web",
            model_label="跟随客户端当前模型" if is_client_mode else _resolve_model_label(chosen_model),
        )
        return opts, is_client_mode, chosen_model

    def _create_zero_key_and_maybe_dispatch(
        cur_runner: WorkflowRunner,
        eff_cfg: Settings,
        resolved_ctx: ProjectContext,
        is_default: bool,
        bug: BugInput,
        opts: RunOptions,
        *,
        is_client_mode: bool,
        auto_claim: bool,
        chosen_model: str,
        template_id: str,
    ) -> RunRecord:
        proj_id = eff_cfg.antigravity_target_project_id
        proj_name = resolved_ctx.project_name or eff_cfg.target_repo_path.name
        repo_path = str(eff_cfg.target_repo_path)
        rec = _persist_zero_key_task(
            eff_cfg,
            cur_runner,
            bug,
            opts,
            project_id=proj_id,
            project_name=proj_name,
            repo_path=repo_path,
            template_key=_template_key_for_scope(eff_cfg, is_default),
            template_id=template_id,
        )
        if not is_client_mode and auto_claim:
            ag_client = make_ag_client()
            if ag_client.is_available:
                try:
                    rec = _dispatch_to_antigravity(
                        cur_runner,
                        ag_client,
                        rec,
                        model=chosen_model,
                        project_id=proj_id or None,
                        target_repo_name=proj_name,
                    )
                except AntigravityClientError as exc:
                    cur_runner.update_run_progress(
                        rec.run_id,
                        level="warning",
                        message=f"自动派发 Antigravity 失败（可点击手动重试或复制指令）：{exc}",
                    )
                    rec = cur_runner.get_run(rec.run_id) or rec
        return rec

    @app.post("/api/runs/jira")
    def start_jira_run(request: Request, payload: JiraRunRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, resolved_ctx, is_default = _resolve_request_scope(request)
        clean_key = payload.issue_key.strip().upper()
        opts, is_client_mode, chosen_model = _build_run_options(
            eff_cfg,
            execution_mode=payload.execution_mode,
            model=payload.model,
            commit_branch=payload.commit_branch,
            submit_mr=payload.submit_mr,
            run_typecheck=payload.run_typecheck,
            run_unit_test=payload.run_unit_test,
            post_jira_comment=payload.post_jira_comment,
            keep_worktree=payload.keep_worktree,
            auto_claim=payload.auto_claim,
            confirm_plan=payload.confirm_plan,
        )

        if not eff_cfg.gemini_configured:
            if not eff_cfg.jira_configured:
                raise HTTPException(status_code=400, detail="Jira 凭据未配置，请先在页面上方填写账号密码并保存")
            try:
                with JiraClient(eff_cfg) as client:
                    bug = client.get_issue_as_bug_input(clean_key)
            except JiraClientError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            rec = _create_zero_key_and_maybe_dispatch(
                cur_runner,
                eff_cfg,
                resolved_ctx,
                is_default,
                bug,
                opts,
                is_client_mode=is_client_mode,
                auto_claim=payload.auto_claim,
                chosen_model=chosen_model,
                template_id=payload.template_id,
            )
            return rec.model_dump()

        bug = BugInput(source="jira", issue_key=clean_key, title=clean_key)
        rec = cur_runner.start_run_background(
            bug,
            opts,
            project_id=eff_cfg.antigravity_target_project_id,
            project_name=resolved_ctx.project_name or eff_cfg.target_repo_path.name,
            repo_path=str(eff_cfg.target_repo_path),
            settings_override=eff_cfg,
        )
        return rec.model_dump()

    @app.post("/api/runs/manual")
    async def start_manual_run(
        request: Request,
        title: str = Form(...),
        description: str = Form(""),
        submit_mr: bool = Form(False),
        run_typecheck: bool = Form(False),
        run_unit_test: bool = Form(False),
        keep_worktree: bool = Form(False),
        auto_claim: bool = Form(True),
        confirm_plan: bool = Form(False),
        commit_branch: str = Form(""),
        model: str = Form(""),
        execution_mode: str = Form("web"),
        template_id: str = Form(""),
        images: Optional[list[UploadFile]] = File(default=None),
    ):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        img_inputs: list[ImageInput] = []
        for idx, file in enumerate(images or []):
            raw = await file.read()
            if not raw:
                continue
            img_inputs.append(
                ImageInput(
                    filename=file.filename or f"screenshot_{idx + 1}.png",
                    mime_type=file.content_type or "image/png",
                    data_base64=base64.b64encode(raw).decode("ascii"),
                )
            )

        def _create_sync() -> dict[str, Any]:
            eff_cfg, resolved_ctx, is_default = _resolve_request_scope(request)
            bug = BugInput(
                source="manual",
                title=title.strip(),
                description=description.strip(),
                images=img_inputs,
            )
            opts, is_client_mode, chosen_model = _build_run_options(
                eff_cfg,
                execution_mode=execution_mode,
                model=model,
                commit_branch=commit_branch,
                submit_mr=submit_mr,
                run_typecheck=run_typecheck,
                run_unit_test=run_unit_test,
                post_jira_comment=False,
                keep_worktree=keep_worktree,
                auto_claim=auto_claim,
                confirm_plan=confirm_plan,
            )
            if not eff_cfg.gemini_configured:
                rec = _create_zero_key_and_maybe_dispatch(
                    cur_runner,
                    eff_cfg,
                    resolved_ctx,
                    is_default,
                    bug,
                    opts,
                    is_client_mode=is_client_mode,
                    auto_claim=auto_claim,
                    chosen_model=chosen_model,
                    template_id=template_id,
                )
                return rec.model_dump()

            rec = cur_runner.start_run_background(
                bug,
                opts,
                project_id=eff_cfg.antigravity_target_project_id,
                project_name=resolved_ctx.project_name or eff_cfg.target_repo_path.name,
                repo_path=str(eff_cfg.target_repo_path),
                settings_override=eff_cfg,
            )
            return rec.model_dump()

        return await run_in_threadpool(_create_sync)

    @app.post("/api/runs/{run_id}/dispatch")
    def dispatch_existing_run(run_id: str, payload: DispatchRequest | None = None):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")

        run_cfg, run_ctx, _ = _resolve_run_settings(rec)
        ag_client = make_ag_client()
        if not ag_client.is_available:
            raise HTTPException(status_code=503, detail="当前未检测到 Antigravity 本地会话环境变量")

        chosen_model = (payload.model.strip() if payload and payload.model.strip() else rec.options.model or run_cfg.antigravity_model)
        if payload and payload.commit_branch.strip():
            rec.options.commit_branch = payload.commit_branch.strip()
        elif not rec.options.commit_branch.strip():
            rec.options.commit_branch = run_cfg.target_commit_branch
        # Ensure prompt reflects the newest format with --run-id and --branch instructions
        run_dir = (run_cfg.runs_dir / run_id).resolve()
        issue_md_path = run_dir / "issue.md"
        saved_images = [str(run_dir / "attachments" / name) for name in rec.attachments]
        proj_name = run_ctx.project_name or run_cfg.target_repo_path.name
        rec.antigravity_prompt = _build_antigravity_prompt(
            run_id,
            rec.bug,
            issue_md_path,
            saved_images,
            rec.options,
            default_commit_branch=run_cfg.target_commit_branch,
            stages=rec.stages,
            project_name=proj_name,
            target_repo_path=run_cfg.target_repo_path,
            template_id=rec.template_id,
            template_name=rec.template_name,
            plugin_root=run_cfg.plugin_root,
        )
        try:
            updated = _dispatch_to_antigravity(
                cur_runner,
                ag_client,
                rec,
                model=chosen_model,
                project_id=run_cfg.antigravity_target_project_id or None,
                target_repo_name=proj_name,
            )
        except AntigravityClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return updated.model_dump()

    @app.get("/api/runs")
    def list_runs(request: Request, limit: int = 30, summary: bool = False):
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _resolved_ctx, _is_default = _resolve_request_scope(request)
        raw_runs = cur_runner.list_runs(
            limit=limit,
            project_id=eff_cfg.antigravity_target_project_id,
            repo_path=eff_cfg.target_repo_path,
            default_project_id=base_cfg.antigravity_target_project_id,
            default_repo_path=base_cfg.target_repo_path,
        )
        runs = [_maybe_reconcile_run(cur_runner, r) for r in raw_runs]
        if not summary:
            return {"runs": [r.model_dump() for r in runs]}
        return {
            "runs": [
                {
                    "run_id": r.run_id,
                    "project_id": r.project_id,
                    "project_name": r.project_name,
                    "repo_path": r.repo_path,
                    "template_id": r.template_id,
                    "template_name": r.template_name,
                    "status": r.status,
                    "current_node": r.current_node,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                    "antigravity_conversation_id": r.antigravity_conversation_id,
                    "bug": {
                        "issue_key": r.bug.issue_key,
                        "title": r.bug.title,
                    },
                    "options": {
                        "model_source": r.options.model_source,
                        "model_label": r.options.model_label,
                        "model": r.options.model,
                        "auto_claim": r.options.auto_claim,
                    },
                    "changed_files": list(r.changed_files),
                    "has_pending_decision": bool(r.pending_decision and r.pending_decision.status == "pending"),
                    "stages": [
                        {"key": s.key, "label": s.label, "status": s.status}
                        for s in r.stages
                        if s.status in ("running", "retrying", "waiting")
                    ],
                }
                for r in runs
            ]
        }

    @app.get("/api/runs/ready")
    def list_ready_runs(request: Request, model_source: str | None = None, include_manual: bool = False):
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        raw_ctx = request.headers.get("x-bugfix-context")
        qp_pid = (request.query_params.get("project_id") or "").strip()
        qp_repo = (request.query_params.get("repo_path") or "").strip()
        if raw_ctx or qp_pid or qp_repo:
            eff_cfg, _, _ = _resolve_request_scope(request)
            ready_runs = cur_runner.list_claimable_ready_runs(
                model_source=model_source,
                require_auto_claim=not include_manual,
                project_id=eff_cfg.antigravity_target_project_id,
                repo_path=eff_cfg.target_repo_path,
                default_project_id=base_cfg.antigravity_target_project_id,
                default_repo_path=base_cfg.target_repo_path,
            )
        else:
            ready_runs = cur_runner.list_claimable_ready_runs(
                model_source=model_source,
                require_auto_claim=not include_manual,
            )
        return {"runs": [r.model_dump() for r in ready_runs]}

    @app.post("/api/runs/claim")
    def claim_ready_run(request: Request, payload: ClaimRunRequest | None = None):
        base_cfg: Settings = state["settings"]  # type: ignore[assignment]
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        req = payload or ClaimRunRequest()
        raw_ctx = request.headers.get("x-bugfix-context")
        if raw_ctx or req.project_id.strip() or req.repo_path.strip():
            eff_cfg, _, _ = _resolve_request_scope(
                request,
                explicit_project_id=req.project_id,
                explicit_repo_path=req.repo_path,
            )
            rec = cur_runner.claim_next_ready_run(
                model_source=req.model_source or None,
                model_label=req.model_label,
                run_id=req.run_id or None,
                require_auto_claim=req.require_auto_claim,
                project_id=eff_cfg.antigravity_target_project_id,
                repo_path=eff_cfg.target_repo_path,
                default_project_id=base_cfg.antigravity_target_project_id,
                default_repo_path=base_cfg.target_repo_path,
            )
        else:
            rec = cur_runner.claim_next_ready_run(
                model_source=req.model_source or None,
                model_label=req.model_label,
                run_id=req.run_id or None,
                require_auto_claim=req.require_auto_claim,
            )
        if not rec:
            return {"claimed": False, "run": None}
        return {"claimed": True, "run": rec.model_dump()}

    @app.post("/api/runs/{run_id}/queue-claim")
    def queue_run_for_claim(run_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.mark_run_auto_claim(run_id, enabled=True)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        rec = _maybe_reconcile_run(cur_runner, rec)
        return rec.model_dump()

    @app.post("/api/runs/{run_id}/decision")
    def submit_run_decision(run_id: str, payload: DecisionSubmitRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        if rec.status != "waiting_input":
            raise HTTPException(status_code=409, detail=f"当前任务状态为 {rec.status}，暂无需提交方向选择")
        opt_id = payload.option_id.strip()
        note = payload.user_note.strip()
        if not opt_id and not note:
            raise HTTPException(status_code=400, detail="请选择一个修改方向或填写补充要求")
        if opt_id and opt_id != "custom" and rec.pending_decision and rec.pending_decision.options:
            valid_ids = {o.id for o in rec.pending_decision.options}
            if opt_id not in valid_ids:
                raise HTTPException(status_code=400, detail=f"无效的方案选项: {opt_id}")
        run_cfg, _, _ = _resolve_run_settings(rec)
        try:
            updated = cur_runner.resume_run_background(
                run_id,
                option_id=opt_id,
                user_note=note,
                settings_override=run_cfg,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return updated.model_dump()

    @app.post("/api/runs/{run_id}/progress")
    def update_run_progress_api(run_id: str, payload: ProgressUpdateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        vr = VerifyResult.model_validate(payload.verify_result) if payload.verify_result else None
        dr = DeliverResult.model_validate(payload.deliver_result) if payload.deliver_result else None
        rec = cur_runner.update_run_progress(
            run_id,
            stage_key=payload.stage_key,
            stage_status=payload.stage_status,
            message=payload.message,
            level=payload.level,
            run_status=payload.run_status,
            changed_files=payload.changed_files,
            diff_text=payload.diff_text,
            verify_result=vr,
            deliver_result=dr,
            report_markdown=payload.report_markdown,
            error=payload.error,
            model_source=payload.model_source,
            model_label=payload.model_label,
            output_log=payload.output_log,
        )
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    def _rebuild_prompt(rec: RunRecord) -> None:
        run_cfg, run_ctx, _ = _resolve_run_settings(rec)
        run_dir = (run_cfg.runs_dir / rec.run_id).resolve()
        issue_md_path = run_dir / "issue.md"
        saved_images = [str(run_dir / "attachments" / name) for name in rec.attachments]
        rec.antigravity_prompt = _build_antigravity_prompt(
            rec.run_id,
            rec.bug,
            issue_md_path,
            saved_images,
            rec.options,
            default_commit_branch=run_cfg.target_commit_branch,
            stages=rec.stages,
            project_name=run_ctx.project_name or run_cfg.target_repo_path.name,
            target_repo_path=run_cfg.target_repo_path,
            template_id=rec.template_id,
            template_name=rec.template_name,
            plugin_root=run_cfg.plugin_root,
        )

    def _derive_node_description(
        action_type: str,
        params: dict[str, Any],
        instruction: str,
        rec: RunRecord,
        run_cfg: Settings,
        fallback: str = "自定义规则 / 任务",
    ) -> str:
        inst_line = (instruction or "").strip().splitlines()[0] if (instruction or "").strip() else ""
        if action_type == "git_push":
            br = str(params.get("branch") or rec.options.commit_branch or run_cfg.target_commit_branch)
            return f"推送分支 {br} 到 origin"
        if action_type == "git_merge":
            src = str(params.get("source_branch") or rec.options.commit_branch or run_cfg.target_commit_branch)
            tgt = str(params.get("target_branch") or "")
            return f"合并 {src} → {tgt or '目标分支'}"
        if action_type == "shell_cmd":
            cmd = str(params.get("command") or inst_line)
            return f"命令: {cmd[:36]}" if cmd else "执行自定义命令"
        return inst_line[:44] if inst_line else fallback

    @app.post("/api/runs/{run_id}/nodes")
    def add_custom_node(run_id: str, payload: NodeCreateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        clean_label = payload.label.strip()
        if not clean_label:
            raise HTTPException(status_code=400, detail="节点名称不能为空")

        created_key = ""

        def _apply(rec: RunRecord) -> RunRecord:
            nonlocal created_key
            run_cfg, _, _ = _resolve_run_settings(rec)
            existing_keys = {s.key for s in rec.stages}
            key = f"custom_{uuid.uuid4().hex[:6]}"
            while key in existing_keys:
                key = f"custom_{uuid.uuid4().hex[:6]}"
            created_key = key

            desc = payload.description.strip() or _derive_node_description(
                payload.action_type,
                payload.params,
                payload.instruction,
                rec,
                run_cfg,
            )
            new_stage = StageProgress(
                key=key,
                label=clean_label,
                status="pending" if payload.enabled else "skipped",
                detail=f"已添加节点：{clean_label}",
                description=desc,
                instruction=payload.instruction.strip(),
                action_type=payload.action_type,
                params=dict(payload.params),
                enabled=payload.enabled,
                is_custom=True,
            )

            insert_idx = len(rec.stages)
            for idx, st in enumerate(rec.stages):
                if st.key == payload.after_key:
                    insert_idx = idx + 1
                    break
            rec.stages.insert(insert_idx, new_stage)
            rec.updated_at = utc_now_iso()
            rec.events.append(
                WorkflowEvent(
                    node=key,
                    level="info",
                    message=f"新增自定义节点「{clean_label}」({payload.action_type})",
                )
            )
            _rebuild_prompt(rec)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"created_key": created_key, "run": rec.model_dump()}

    @app.patch("/api/runs/{run_id}/nodes/{node_key}")
    def update_node_config(run_id: str, node_key: str, payload: NodeUpdateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]

        def _apply(rec: RunRecord) -> RunRecord:
            run_cfg, _, _ = _resolve_run_settings(rec)
            target = next((s for s in rec.stages if s.key == node_key), None)
            if not target:
                raise HTTPException(status_code=404, detail="Node not found")

            if payload.label is not None and payload.label.strip():
                target.label = payload.label.strip()
            if payload.description is not None:
                target.description = payload.description.strip()
            if payload.instruction is not None:
                target.instruction = payload.instruction.strip()
            if payload.action_type is not None:
                target.action_type = payload.action_type
            if payload.params is not None:
                target.params = dict(payload.params)
            if payload.enabled is not None:
                target.enabled = payload.enabled
                if not payload.enabled and target.status == "pending":
                    target.status = "skipped"
                elif payload.enabled and target.status == "skipped":
                    target.status = "pending"
            if payload.status is not None:
                target.status = payload.status
            if payload.detail is not None:
                target.detail = payload.detail

            if target.is_custom and payload.description is None:
                target.description = _derive_node_description(
                    target.action_type,
                    target.params,
                    target.instruction,
                    rec,
                    run_cfg,
                    fallback=target.description,
                )

            rec.updated_at = utc_now_iso()
            rec.events.append(WorkflowEvent(node=node_key, level="info", message=f"已更新节点「{target.label}」配置"))
            _rebuild_prompt(rec)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @app.delete("/api/runs/{run_id}/nodes/{node_key}")
    def delete_custom_node(run_id: str, node_key: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]

        def _apply(rec: RunRecord) -> RunRecord:
            target = next((s for s in rec.stages if s.key == node_key), None)
            if not target:
                raise HTTPException(status_code=404, detail="Node not found")
            if not target.is_custom:
                raise HTTPException(status_code=400, detail="内置流程节点不支持删除，可取消启用以跳过")

            rec.stages = [s for s in rec.stages if s.key != node_key]
            rec.updated_at = utc_now_iso()
            rec.events.append(WorkflowEvent(node=node_key, level="info", message=f"已删除自定义节点「{target.label}」"))
            _rebuild_prompt(rec)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @app.post("/api/runs/{run_id}/nodes/{node_key}/execute")
    def execute_single_node(run_id: str, node_key: str, payload: NodeExecuteRequest | None = None):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        run_cfg, _, _ = _resolve_run_settings(rec)
        req = payload or NodeExecuteRequest()
        try:
            updated = run_node_chain(
                run_cfg,
                cur_runner,
                run_id,
                node_key,
                continue_after=req.continue_after,
                execution_mode=req.execution_mode,
                model=req.model,
                make_ag_client=make_ag_client,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return updated.model_dump()

    @app.get("/api/workflow-templates")
    def list_workflow_templates_api(request: Request):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @app.post("/api/workflow-templates")
    def create_workflow_template_api(request: Request, payload: TemplateCreateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        stages = payload.stages
        if payload.run_id:
            rec = cur_runner.get_run(payload.run_id)
            if not rec:
                raise HTTPException(status_code=404, detail="Run not found")
            stages = rec.stages
            run_cfg, _, run_is_default = _resolve_run_settings(rec)
            tpl_key = _template_key_for_scope(run_cfg, run_is_default)
        try:
            created = cur_runner.create_workflow_template(
                name=payload.name,
                description=payload.description,
                stages=stages,
                base_template_id=payload.base_template_id,
                set_default=payload.set_default,
                project_key=tpl_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": created.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @app.put("/api/workflow-templates/{template_id}")
    def update_workflow_template_api(request: Request, template_id: str, payload: TemplateUpdateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        try:
            updated = cur_runner.update_workflow_template(
                template_id,
                name=payload.name,
                description=payload.description,
                stages=payload.stages,
                set_default=payload.set_default,
                project_key=tpl_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": updated.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @app.delete("/api/workflow-templates/{template_id}")
    def delete_workflow_template_by_id_api(request: Request, template_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        try:
            default_id = cur_runner.delete_workflow_template_by_id(template_id, project_key=tpl_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "deleted": True,
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @app.post("/api/workflow-templates/{template_id}/default")
    def set_default_workflow_template_api(request: Request, template_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        try:
            tpl = cur_runner.set_default_workflow_template(template_id, project_key=tpl_key)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": tpl.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @app.get("/api/workflow-template")
    def get_workflow_template(request: Request):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        stages = cur_runner.load_workflow_template(project_key=_template_key_for_scope(eff_cfg, is_default))
        return {"stages": [s.model_dump() for s in stages]}

    @app.post("/api/workflow-template")
    def save_workflow_template(request: Request, payload: WorkflowTemplateRequest):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        stages_to_save: list[StageProgress] | None = payload.stages
        tpl_key = _template_key_for_scope(eff_cfg, is_default)
        if payload.run_id:
            rec = cur_runner.get_run(payload.run_id)
            if not rec:
                raise HTTPException(status_code=404, detail="Run not found")
            stages_to_save = rec.stages
            run_cfg, _, run_is_default = _resolve_run_settings(rec)
            tpl_key = _template_key_for_scope(run_cfg, run_is_default)
        if not stages_to_save:
            raise HTTPException(status_code=400, detail="请提供 run_id 或 stages 列表")
        saved = cur_runner.save_workflow_template(stages_to_save, project_key=tpl_key)
        return {"saved": True, "stages": [s.model_dump() for s in saved]}

    @app.delete("/api/workflow-template")
    def delete_workflow_template(request: Request):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        eff_cfg, _, is_default = _resolve_request_scope(request)
        stages = cur_runner.reset_workflow_template(project_key=_template_key_for_scope(eff_cfg, is_default))
        return {"reset": True, "stages": [s.model_dump() for s in stages]}

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        if not cur_runner.delete_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True, "run_id": run_id}

    @app.get("/api/runs/{run_id}/attachments/{filename}")
    def get_attachment(run_id: str, filename: str):
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        att_root = (cur_runner.runs_dir / run_id / "attachments").resolve()
        target = (att_root / filename).resolve()
        try:
            target.relative_to(att_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid attachment path") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Attachment not found")
        return FileResponse(target)

    @app.get("/api/runs/{run_id}/events")
    async def stream_run_events(run_id: str):
        cur_runner: WorkflowRunner = state["runner"]  # type: ignore[assignment]
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return StreamingResponse(
            cur_runner.subscribe_events(run_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
