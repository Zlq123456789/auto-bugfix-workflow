"""Shared application context and scope resolution for FastAPI route modules."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from fastapi import Request

from bugfix_workflow.config import ANTIGRAVITY_MODEL_OPTIONS, Settings
from bugfix_workflow.integrations.antigravity_client import AntigravityClient, AntigravityClientError
from bugfix_workflow.models import BugInput, RunOptions, RunRecord
from bugfix_workflow.project_context import (
    ProjectContext,
    enrich_project_context,
    make_profile_key,
    parse_project_context_header,
    resolve_effective_settings,
)
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.dispatch import (
    _dispatch_to_antigravity,
    _persist_zero_key_task,
    _reconcile_running_conversation,
)
from bugfix_workflow.web.prompt_builder import _resolve_model_label


def safe_settings_view(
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


class WebAppContext:
    """Mutable runtime state and scope-resolution helpers shared by FastAPI routers."""

    def __init__(
        self,
        settings: Settings,
        runner: WorkflowRunner,
        active_env_path: Path,
        ag_client_factory: Callable[[], AntigravityClient] | None = None,
    ) -> None:
        self.state: dict[str, object] = {
            "settings": settings,
            "runner": runner,
            "reconcile_ts": {},
        }
        self.active_env_path = active_env_path
        self.make_ag_client: Callable[[], AntigravityClient] = ag_client_factory or (
            lambda: AntigravityClient(
                project_id=(self.base_settings.antigravity_target_project_id or None)
            )
        )

    @property
    def base_settings(self) -> Settings:
        return self.state["settings"]  # type: ignore[return-value]

    @base_settings.setter
    def base_settings(self, value: Settings) -> None:
        self.state["settings"] = value

    @property
    def runner(self) -> WorkflowRunner:
        return self.state["runner"]  # type: ignore[return-value]

    def resolve_request_scope(
        self,
        request: Request,
        *,
        explicit_project_id: str = "",
        explicit_repo_path: str = "",
    ) -> tuple[Settings, ProjectContext, bool]:
        base_cfg = self.base_settings
        cur_runner = self.runner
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
        ctx = enrich_project_context(ctx, runs_dir=cur_runner.runs_dir, make_ag_client=self.make_ag_client)
        return resolve_effective_settings(base_cfg, ctx, runs_dir=cur_runner.runs_dir)

    def resolve_run_settings(self, rec: RunRecord) -> tuple[Settings, ProjectContext, bool]:
        base_cfg = self.base_settings
        cur_runner = self.runner
        ctx = ProjectContext(
            project_id=rec.project_id,
            project_name=rec.project_name,
            repo_path=rec.repo_path,
        )
        return resolve_effective_settings(base_cfg, ctx, runs_dir=cur_runner.runs_dir)

    @staticmethod
    def template_key_for_scope(eff_cfg: Settings, is_default: bool) -> str:
        if is_default:
            return ""
        return make_profile_key(eff_cfg.antigravity_target_project_id, eff_cfg.target_repo_path)

    def maybe_reconcile_run(self, rec: RunRecord) -> RunRecord:
        if rec.status != "running" or not rec.antigravity_conversation_id:
            return rec
        ts_map: dict[str, float] = self.state["reconcile_ts"]  # type: ignore[assignment]
        now_mono = time.monotonic()
        if len(ts_map) > 100:
            stale = [k for k, ts in ts_map.items() if now_mono - ts >= 60.0]
            for k in stale:
                ts_map.pop(k, None)
        if now_mono - ts_map.get(rec.run_id, 0.0) < 3.0:
            return rec
        ts_map[rec.run_id] = now_mono
        return _reconcile_running_conversation(self.runner, self.make_ag_client(), rec)

    @staticmethod
    def build_run_options(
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

    def create_zero_key_and_maybe_dispatch(
        self,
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
        cur_runner = self.runner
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
            template_key=self.template_key_for_scope(eff_cfg, is_default),
            template_id=template_id,
        )
        if not is_client_mode and auto_claim:
            ag_client = self.make_ag_client()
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
