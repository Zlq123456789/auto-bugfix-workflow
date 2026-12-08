"""Settings, branch discovery, watcher status, and Jira issue routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from bugfix_workflow.config import get_settings, update_env_file
from bugfix_workflow.integrations.jira_client import JiraClient, JiraClientError
from bugfix_workflow.project_context import (
    list_known_projects,
    resolve_effective_settings,
    save_project_profile_settings,
)
from bugfix_workflow.web.context import WebAppContext, safe_settings_view
from bugfix_workflow.web.schemas import SettingsUpdateRequest
from bugfix_workflow.workspace.git_sandbox import list_repo_branches


def build_settings_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/config")
    def get_config_status(request: Request) -> dict[str, object]:
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)
        return safe_settings_view(
            eff_cfg,
            ctx.make_ag_client().is_available,
            cur_runner.get_watcher_status(),
            active_ctx=resolved_ctx,
            known_projects=list_known_projects(base_cfg, cur_runner.runs_dir),
            is_default_project=is_default,
        )

    @router.get("/api/settings")
    def get_settings_view(request: Request) -> dict[str, object]:
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)
        return safe_settings_view(
            eff_cfg,
            ctx.make_ag_client().is_available,
            cur_runner.get_watcher_status(),
            active_ctx=resolved_ctx,
            known_projects=list_known_projects(base_cfg, cur_runner.runs_dir),
            is_default_project=is_default,
        )

    @router.get("/api/auto-claim/status")
    def get_auto_claim_status(request: Request) -> dict[str, object]:
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        eff_cfg, _resolved_ctx, _is_default = ctx.resolve_request_scope(request)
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

    @router.get("/api/branches")
    def get_repo_branches(request: Request) -> dict[str, object]:
        eff_cfg, _resolved_ctx, is_default = ctx.resolve_request_scope(request)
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

    @router.post("/api/settings")
    def save_settings(request: Request, payload: SettingsUpdateRequest) -> dict[str, object]:
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        _eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)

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
            shared_updates["JIRA_QUICK_FILTER_ID"] = str(
                payload.jira_quick_filter_id if payload.jira_quick_filter_id is not None else base_cfg.jira_quick_filter_id
            )
            shared_updates["GITLAB_PROJECT_PATH"] = payload.gitlab_project_path.strip() or base_cfg.gitlab_project_path
            if payload.antigravity_model.strip():
                shared_updates["ANTIGRAVITY_MODEL"] = payload.antigravity_model.strip()
            if payload.antigravity_target_project_id.strip() or not resolved_ctx.project_id:
                shared_updates["ANTIGRAVITY_TARGET_PROJECT_ID"] = payload.antigravity_target_project_id.strip()
            if payload.target_commit_branch.strip():
                shared_updates["TARGET_COMMIT_BRANCH"] = payload.target_commit_branch.strip()
            if payload.target_base_branch.strip():
                shared_updates["TARGET_BASE_BRANCH"] = payload.target_base_branch.strip()

        update_env_file(ctx.active_env_path, shared_updates)
        new_base_cfg = get_settings(env_file=ctx.active_env_path)
        ctx.base_settings = new_base_cfg
        cur_runner.update_settings(new_base_cfg)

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
                cur_runner.runs_dir,
                profile_updates,
            )

        new_eff_cfg, new_resolved_ctx, new_is_default = resolve_effective_settings(
            new_base_cfg,
            resolved_ctx,
            runs_dir=cur_runner.runs_dir,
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
            "settings": safe_settings_view(
                new_eff_cfg,
                ctx.make_ag_client().is_available,
                cur_runner.get_watcher_status(),
                active_ctx=new_resolved_ctx,
                known_projects=list_known_projects(new_base_cfg, cur_runner.runs_dir),
                is_default_project=new_is_default,
            ),
            "jira_test": jira_test,
        }

    @router.get("/api/jira/issues")
    def list_jira_issues(request: Request, limit: int = 30):
        eff_cfg, resolved_ctx, _is_default = ctx.resolve_request_scope(request)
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

    return router
