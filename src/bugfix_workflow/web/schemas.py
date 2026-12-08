"""Pydantic request schemas for AutoFlow FastAPI endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from bugfix_workflow.models import StageProgress
from bugfix_workflow.template_analyzer import RemovedStageRef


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
    jira_password_present: bool | None = None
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
    stage_label: str | None = None
    stage_description: str | None = None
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


class StagesSetRequest(BaseModel):
    stages: list[dict[str, Any]]
    message: str = ""
    run_status: Literal["queued", "ready", "running", "waiting_input", "completed", "handoff", "failed"] | None = None
    model_source: Literal["", "web", "client"] | None = None
    model_label: str | None = None


class AutoRunRequest(BaseModel):
    title: str
    description: str = ""
    stages: list[dict[str, Any]] | None = None
    commit_branch: str = ""
    submit_mr: bool = False
    run_typecheck: bool = False
    run_unit_test: bool = False
    model_label: str = ""


class NodeCreateRequest(BaseModel):
    after_key: str = "deliver"
    label: str
    description: str = ""
    instruction: str = ""
    action_type: Literal["ai_task", "git_push", "git_merge", "shell_cmd"] = "ai_task"
    trigger_mode: Literal["auto", "manual"] = "auto"
    params: dict[str, Any] = {}
    enabled: bool = True


class NodeUpdateRequest(BaseModel):
    label: str | None = None
    description: str | None = None
    instruction: str | None = None
    action_type: Literal["ai_task", "git_push", "git_merge", "shell_cmd"] | None = None
    trigger_mode: Literal["auto", "manual"] | None = None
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


class TemplateImpactRequest(BaseModel):
    stages: list[StageProgress] | None = None
    removed_stages: list[RemovedStageRef] = Field(default_factory=list)
