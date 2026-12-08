"""Domain models for the autonomous bugfix workflow."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat()


PIPELINE_STAGES: list[tuple[str, str]] = [
    ("intake", "拉取单据"),
    ("rules", "读取规范"),
    ("sandbox", "隔离分支"),
    ("locate", "定位根因"),
    ("patch", "编写修复"),
    ("verify", "代码校验"),
    ("review", "Diff 自检"),
    ("deliver", "提交交付"),
]

DEFAULT_STAGE_META: dict[str, dict[str, str]] = {
    "intake": {
        "description": "读取 Jira 单据与截图，或本地输入",
        "instruction": "读取单据标题、描述、评论及截图附件，提取复现路径与报错信息。",
    },
    "rules": {
        "description": "读取 GEMINI.md 与 .cursor/rules 规范",
        "instruction": "先读取目标仓库 GEMINI.md，再仅按本次任务涉及的组件/范围按需读取匹配的 .cursor/rules/*.mdc（不要全量读取无关规则）。",
    },
    "sandbox": {
        "description": "创建隔离 worktree，复用目标分支",
        "instruction": "基于选定的提交分支（默认 zlq-dev-bug）创建 detached git worktree 并软链 node_modules，不污染主工作区。",
    },
    "locate": {
        "description": "检索代码与路由，定位根因与方案",
        "instruction": "在 worktree 内精准检索相关组件/接口/NOTES.md，聚焦业务代码输出根因分析与最小改动计划（简单改动避免深挖 node_modules 源码）。",
    },
    "patch": {
        "description": "按方案修改目标文件",
        "instruction": "仅编辑最小必要文件，遵守 BasicTable/BasicForm/renderDictColor 及配置修改约束。",
    },
    "verify": {
        "description": "运行变更文件 ESLint 校验",
        "instruction": "遵循 60-testing-review.mdc：优先使用本地 node ./node_modules/eslint/bin/eslint.js --max-warnings 0 校验变更文件，默认不跑全量 vue-tsc；不通过则回到修改节点（最多重试 3 次）。",
    },
    "review": {
        "description": "复核 git diff 并生成 MR 说明",
        "instruction": "逐行审查 git diff 是否精确修好问题、无多余改动或规范违例，并生成清晰的 MR 说明。",
    },
    "deliver": {
        "description": "提交代码并按需创建 GitLab MR",
        "instruction": "按 commitlint 规范生成 fix(<scope>): <subject> 提交到本地或推送远程分支，按需创建 GitLab MR 并回写 Jira。",
    },
}


class StageProgress(BaseModel):
    """Execution status & editable rule/task config of a pipeline node."""

    key: str
    label: str
    status: Literal["pending", "waiting", "running", "retrying", "done", "failed", "skipped"] = "pending"
    detail: str = ""
    started_at: str = ""
    finished_at: str = ""
    description: str = ""
    instruction: str = ""
    action_type: Literal["ai_task", "git_push", "git_merge", "shell_cmd"] = "ai_task"
    trigger_mode: Literal["auto", "manual"] = "auto"
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    is_custom: bool = False
    output_log: str = ""


def default_pipeline_stages() -> list[StageProgress]:
    """Build an unstarted 8-stage pipeline list populated with default rules."""
    stages: list[StageProgress] = []
    for k, lbl in PIPELINE_STAGES:
        meta = DEFAULT_STAGE_META.get(k, {})
        stages.append(
            StageProgress(
                key=k,
                label=lbl,
                description=meta.get("description", ""),
                instruction=meta.get("instruction", ""),
            )
        )
    return stages


def feature_pipeline_stages() -> list[StageProgress]:
    """Build a 7-stage pipeline tailored for feature development & enhancements."""
    specs = [
        (
            "intake",
            "需求接收",
            "读取需求描述、原型图/截图或参考文档，明确功能边界",
            "读取任务标题、需求说明与所有附件图片，提炼页面路径、交互目标与验收边界。",
        ),
        (
            "rules",
            "规范加载",
            "按项目 GEMINI.md / .cursor/rules/*.mdc 加载编码与组件规范",
            "先读取目标仓库 GEMINI.md，再仅按涉及模块按需读取匹配的 .cursor/rules/*.mdc（非规范项目则读取 README/工程配置）。",
        ),
        (
            "sandbox",
            "隔离分支",
            "git fetch + 隔离 worktree 复用或新建开发分支",
            "基于选定分支创建 detached git worktree 并软链 node_modules，不污染主工作区。",
        ),
        (
            "locate",
            "方案设计",
            "检索既有模块/公共组件/接口契约 输出最小实现方案",
            "检索目标模块既有模式、API 定义与复用组件，输出清晰的实现方案与目标文件清单。",
        ),
        (
            "patch",
            "功能实现",
            "按方案编写代码与配套配置 严守项目开发约束",
            "编写清晰可维护的代码实现功能，不引入无关重构，严守项目组件、API 与安全约束。",
        ),
        (
            "verify",
            "校验测试",
            "运行定向 Lint / 类型检查或相关测试，失败回到实现重试",
            "运行变更文件定向 ESLint / 单元测试或对应工程校验；不通过则返回修改，最多重试 3 次。",
        ),
        (
            "deliver",
            "自检交付",
            "复核 git diff 并按约定提交分支或创建 GitLab MR",
            "逐行审查 git diff 是否满足全部需求、无遗漏边界，按配置提交到本地或创建 MR。",
        ),
    ]
    return [
        StageProgress(key=k, label=lbl, description=desc, instruction=inst)
        for k, lbl, desc, inst in specs
    ]


def minimal_pipeline_stages() -> list[StageProgress]:
    """Build a lightweight 4-stage pipeline for general engineering tasks."""
    specs = [
        (
            "intake",
            "任务输入",
            "读取任务描述与附件截图，确认目标与上下文",
            "读取任务说明与附件材料，明确核心目标与约束。",
        ),
        (
            "locate",
            "调研分析",
            "检索代码库上下文，确定最小改动或执行方案",
            "搜索目标仓库相关代码、配置与文档，确定明确执行方案。",
        ),
        (
            "patch",
            "执行修改",
            "完成代码改动、脚本编写或文档调整",
            "实施最小必要变更或任务操作，保持改动聚焦可控。",
        ),
        (
            "verify",
            "结果校验",
            "验证改动正确性并输出最终结果摘要",
            "运行必要检查确认改动无报错并输出执行摘要。",
        ),
    ]
    return [
        StageProgress(key=k, label=lbl, description=desc, instruction=inst)
        for k, lbl, desc, inst in specs
    ]


def blank_pipeline_stages() -> list[StageProgress]:
    """Build a single-node starter pipeline for custom templates."""
    return [
        StageProgress(
            key="step_1",
            label="任务执行",
            description="起始节点",
            instruction="根据任务说明完成目标操作，并在完成后上报执行结果。",
            action_type="ai_task",
            enabled=True,
            is_custom=True,
        )
    ]


AUTO_TEMPLATE_ID = "builtin_auto"


def auto_pipeline_stages() -> list[StageProgress]:
    """Build an empty pipeline placeholder; AI plans stages dynamically from the conversation."""
    return []


_VALID_STAGE_STATUSES = {"pending", "waiting", "running", "retrying", "done", "failed", "skipped"}
_VALID_ACTION_TYPES = {"ai_task", "git_push", "git_merge", "shell_cmd"}
_VALID_TRIGGER_MODES = {"auto", "manual"}


def normalize_dynamic_stages(raw_stages: list[StageProgress | dict[str, Any]]) -> list[StageProgress]:
    """Normalize AI-generated or API-supplied stage specs into unique StageProgress objects."""
    normalized: list[StageProgress] = []
    used_keys: set[str] = set()
    for idx, item in enumerate(raw_stages, start=1):
        if isinstance(item, StageProgress):
            data = item.model_dump()
        elif isinstance(item, dict):
            data = dict(item)
        else:
            raise ValueError(f"第 {idx} 个节点格式无效，必须为对象")

        label = str(data.get("label") or data.get("title") or data.get("name") or "").strip()
        raw_key = str(data.get("key") or data.get("id") or f"step_{idx}").strip()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_key).strip("_") or f"step_{idx}"
        key = slug
        suffix = 2
        while key in used_keys:
            key = f"{slug}_{suffix}"
            suffix += 1
        used_keys.add(key)

        if not label:
            label = key

        enabled = bool(data.get("enabled", True))
        raw_status = str(data.get("status") or "").strip()
        if raw_status not in _VALID_STAGE_STATUSES:
            raw_status = "pending" if enabled else "skipped"
        elif not enabled and raw_status == "pending":
            raw_status = "skipped"

        raw_action = str(data.get("action_type") or data.get("node_type") or "ai_task").strip()
        action_type = raw_action if raw_action in _VALID_ACTION_TYPES else "ai_task"
        raw_trigger = str(data.get("trigger_mode") or ("manual" if data.get("manual_trigger") else "auto")).strip()
        trigger_mode = raw_trigger if raw_trigger in _VALID_TRIGGER_MODES else "auto"

        description = str(data.get("description") or data.get("summary") or "").strip()
        instruction = str(data.get("instruction") or data.get("prompt") or "").strip()
        if not description and instruction:
            description = instruction.splitlines()[0][:44]

        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        now = utc_now_iso()
        started_at = str(data.get("started_at") or "")
        finished_at = str(data.get("finished_at") or "")
        if raw_status in ("running", "retrying") and not started_at:
            started_at = now
        elif raw_status in ("done", "failed", "skipped"):
            if not started_at:
                started_at = now
            if not finished_at:
                finished_at = now

        normalized.append(
            StageProgress(
                key=key,
                label=label,
                status=raw_status,  # type: ignore[arg-type]
                detail=str(data.get("detail") or ""),
                started_at=started_at,
                finished_at=finished_at,
                description=description,
                instruction=instruction,
                action_type=action_type,  # type: ignore[arg-type]
                trigger_mode=trigger_mode,  # type: ignore[arg-type]
                params=dict(params),
                enabled=enabled,
                is_custom=True,
                output_log=str(data.get("output_log") or ""),
            )
        )
    if not normalized:
        raise ValueError("流程节点列表不能为空，至少需要 1 个节点")
    return normalized


BUILTIN_TEMPLATE_SPECS: list[dict[str, Any]] = [
    {
        "id": "builtin_bugfix",
        "name": "Bug 修复流程",
        "description": "拉取单据、定位根因、修复校验并提交",
        "factory": default_pipeline_stages,
    },
    {
        "id": "builtin_feature",
        "name": "新需求 / 功能开发",
        "description": "需求确认、方案设计、实现校验并交付",
        "factory": feature_pipeline_stages,
    },
    {
        "id": "builtin_minimal",
        "name": "极简通用任务",
        "description": "任务输入、调研分析、修改并校验",
        "factory": minimal_pipeline_stages,
    },
    {
        "id": AUTO_TEMPLATE_ID,
        "name": "空模板（按对话自动生成）",
        "description": "不预设固定节点，发起对话后由 AI 按任务自动规划生成流程",
        "factory": auto_pipeline_stages,
    },
]


class WorkflowTemplate(BaseModel):
    """Named reusable workflow pipeline template."""

    id: str
    name: str
    description: str = ""
    is_builtin: bool = False
    is_default: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    stages: list[StageProgress] = Field(default_factory=default_pipeline_stages)


def get_builtin_templates() -> list[WorkflowTemplate]:
    """Return fresh copies of all built-in preset workflow templates."""
    return [
        WorkflowTemplate(
            id=spec["id"],
            name=spec["name"],
            description=spec["description"],
            is_builtin=True,
            is_default=False,
            created_at="",
            updated_at="",
            stages=spec["factory"](),
        )
        for spec in BUILTIN_TEMPLATE_SPECS
    ]


class ImageInput(BaseModel):
    """Base64-encoded image attachment or screenshot."""

    filename: str
    mime_type: str = "image/png"
    data_base64: str


class BugInput(BaseModel):
    """Normalized bug input from either Jira or manual submission."""

    source: Literal["jira", "manual"]
    issue_key: str | None = None
    title: str
    description: str = ""
    comments: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    images: list[ImageInput] = Field(default_factory=list)
    issue_url: str | None = None


class JiraIssueSummary(BaseModel):
    """Compact summary of a Jira issue for CLI/Web selection."""

    key: str
    summary: str
    status: str = ""
    priority: str = ""
    assignee: str = ""
    updated: str = ""
    issue_type: str = ""
    url: str = ""
    image_count: int = 0


class TriageResult(BaseModel):
    """Structured triage output produced by multimodal analysis."""

    bug_summary: str = Field(description="Concise summary of the bug and visible UI/error clues.")
    suspected_areas: list[str] = Field(
        default_factory=list,
        description="Keywords, routes, component names, or module areas to search.",
    )
    matched_rules: list[str] = Field(
        default_factory=list,
        description="Filenames from .cursor/rules/*.mdc relevant to this bug.",
    )
    risk_level: Literal["low", "medium", "high"] = "low"
    needs_high_risk_edit: bool = False


class PlanOption(BaseModel):
    """A candidate fix direction proposed by the model for user selection."""

    id: str = Field(description="Short unique option identifier such as 'opt_1'.")
    title: str = Field(description="Concise direction title.")
    summary: str = Field(description="What this approach changes and why.")
    target_files: list[str] = Field(default_factory=list, description="Relative repo paths touched by this option.")
    steps: list[str] = Field(default_factory=list, description="Concrete edit steps if this option is chosen.")
    pros_cons: str = Field(default="", description="Trade-offs, benefits, or side effects.")
    risk_level: Literal["low", "medium", "high"] = "low"
    recommended: bool = False
    commit_scope: str = Field(default="", description="Optional conventional commit scope override.")
    commit_subject: str = Field(default="", description="Optional conventional commit subject override.")


class FixPlan(BaseModel):
    """Root cause analysis and minimal edit plan."""

    root_cause: str = Field(description="Verified root cause grounded in observed code.")
    target_files: list[str] = Field(default_factory=list, description="Relative repo paths to edit.")
    steps: list[str] = Field(default_factory=list, description="Minimal concrete edit steps.")
    commit_scope: str = Field(default="bugfix", description="Conventional commit scope in Chinese or English.")
    commit_subject: str = Field(default="修复已知问题", description="Conventional commit subject.")
    needs_user_choice: bool = Field(
        default=False,
        description="Set true ONLY when multiple distinct fix directions exist, the change is high-risk, or requirements are ambiguous and user confirmation is needed before editing.",
    )
    choice_question: str = Field(
        default="",
        description="Concise question summarizing what the user should choose between.",
    )
    candidate_options: list[PlanOption] = Field(
        default_factory=list,
        description="2 to 4 candidate fix directions when needs_user_choice is true.",
    )


class PendingDecision(BaseModel):
    """Interactive choice awaiting user decision before proceeding with edits."""

    stage_key: str = "locate"
    question: str = "模型分析了多种修改方向，请选择后继续"
    options: list[PlanOption] = Field(default_factory=list)
    allow_custom: bool = True
    status: Literal["pending", "resolved"] = "pending"
    selected_option_id: str = ""
    selected_title: str = ""
    user_note: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    resolved_at: str = ""


class CommandCheckResult(BaseModel):
    """Result of a single verification command."""

    name: str
    command: str
    passed: bool
    return_code: int
    output_tail: str = ""


class VerifyResult(BaseModel):
    """Aggregated verification result across ESLint, vue-tsc, and optional unit tests."""

    passed: bool
    checks: list[CommandCheckResult] = Field(default_factory=list)
    summary: str = ""


class ReviewResult(BaseModel):
    """Self-review decision before committing and creating an MR."""

    approved: bool
    issues: list[str] = Field(default_factory=list)
    mr_title: str = ""
    mr_description: str = ""


class DeliverResult(BaseModel):
    """Final delivery metadata."""

    committed: bool = False
    pushed: bool = False
    dry_run: bool = True
    branch_name: str = ""
    commit_sha: str = ""
    commit_message: str = ""
    mr_url: str = ""
    mr_iid: int | None = None
    jira_commented: bool = False


class WorkflowEvent(BaseModel):
    """Streamable workflow progress event."""

    timestamp: str = Field(default_factory=utc_now_iso)
    node: str
    level: Literal["info", "success", "warning", "error"] = "info"
    message: str


class RunOptions(BaseModel):
    """Per-run execution options overriding defaults."""

    submit_mr: bool = False
    run_typecheck: bool = False
    run_unit_test: bool = False
    post_jira_comment: bool = False
    keep_worktree: bool = False
    auto_claim: bool = False
    confirm_plan: bool = False
    commit_branch: str = ""
    model: str = ""
    model_source: Literal["", "web", "client"] = ""
    model_label: str = ""


class RunRecord(BaseModel):
    """Persisted record of a workflow execution."""

    run_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    project_id: str = ""
    project_name: str = ""
    repo_path: str = ""
    template_id: str = ""
    template_name: str = ""
    status: Literal["queued", "ready", "running", "waiting_input", "completed", "handoff", "failed"] = "queued"
    current_node: str = "queued"
    bug: BugInput
    options: RunOptions = Field(default_factory=RunOptions)
    stages: list[StageProgress] = Field(default_factory=default_pipeline_stages)
    attachments: list[str] = Field(default_factory=list)
    triage: TriageResult | None = None
    plan: FixPlan | None = None
    pending_decision: PendingDecision | None = None
    worktree_path: str = ""
    branch_name: str = ""
    rules_context: str = ""
    loaded_rules: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    diff_text: str = ""
    verify_result: VerifyResult | None = None
    review_result: ReviewResult | None = None
    deliver_result: DeliverResult | None = None
    retry_count: int = 0
    error: str = ""
    report_markdown: str = ""
    antigravity_prompt: str = ""
    antigravity_conversation_id: str = ""
    events: list[WorkflowEvent] = Field(default_factory=list)
