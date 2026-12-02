"""LangGraph StateGraph orchestrating the autonomous bug-fixing workflow."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from bugfix_workflow.config import Settings
from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.llm import (
    build_multimodal_message,
    create_gemini_llm,
    invoke_structured,
    run_react_tool_loop,
)
from bugfix_workflow.models import (
    BugInput,
    DeliverResult,
    FixPlan,
    PendingDecision,
    PlanOption,
    ReviewResult,
    RunOptions,
    RunRecord,
    TriageResult,
    VerifyResult,
    WorkflowEvent,
    utc_now_iso,
)
from bugfix_workflow.workspace.git_sandbox import (
    GitSandbox,
    format_commit_message,
    make_branch_name,
)
from bugfix_workflow.workspace.repo_tools import build_repo_tools
from bugfix_workflow.workspace.rules_loader import discover_available_rules, load_project_rules
from bugfix_workflow.workspace.verifier import run_verification

def create_workflow_checkpointer() -> InMemorySaver:
    """Create an InMemorySaver permitting serialization of bugfix_workflow domain models."""
    allowed = [
        ("bugfix_workflow.models", name)
        for name in (
            "BugInput",
            "CommandCheckResult",
            "DeliverResult",
            "FixPlan",
            "ImageInput",
            "PendingDecision",
            "PlanOption",
            "ReviewResult",
            "RunOptions",
            "TriageResult",
            "VerifyResult",
            "WorkflowEvent",
        )
    ]
    return InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=allowed))


_DEFAULT_CHECKPOINTER = create_workflow_checkpointer()


class WorkflowState(TypedDict, total=False):
    run_id: str
    bug: BugInput
    options: RunOptions
    triage: TriageResult | None
    rules_context: str
    loaded_rules: list[str]
    worktree_path: str
    branch_name: str
    plan: FixPlan | None
    pending_decision: PendingDecision | None
    user_guidance: str
    changed_files: list[str]
    diff_text: str
    verify_result: VerifyResult | None
    review_result: ReviewResult | None
    deliver_result: DeliverResult | None
    retry_count: int
    max_retries: int
    status: str
    error: str
    report_markdown: str
    events: list[WorkflowEvent]


@dataclass
class WorkflowDependencies:
    """Injectable dependencies for running or testing the LangGraph pipeline."""

    llm_factory: Callable[[bool], Any] | None = None
    jira_client_factory: Callable[[], JiraClient] | None = None
    gitlab_client_factory: Callable[[], GitLabClient] | None = None
    sandbox_factory: Callable[[], GitSandbox] | None = None
    verifier_fn: Callable[[Path, list[str], bool, bool], VerifyResult] | None = None
    event_callback: Callable[[WorkflowEvent], None] | None = None
    checkpointer: Any | None = None
    state_callback: Callable[[WorkflowState], None] | None = None


def _emit(
    events: list[WorkflowEvent],
    node: str,
    message: str,
    level: str = "info",
    callback: Callable[[WorkflowEvent], None] | None = None,
) -> list[WorkflowEvent]:
    ev = WorkflowEvent(node=node, level=level, message=message)  # type: ignore[arg-type]
    if callback:
        callback(ev)
    return [*events, ev]


def _format_bug_context(bug: BugInput) -> str:
    parts = [f"标题: {bug.title}"]
    if bug.issue_key:
        parts.append(f"Jira 单号: {bug.issue_key}")
    if bug.issue_url:
        parts.append(f"链接: {bug.issue_url}")
    if bug.labels:
        parts.append(f"标签: {', '.join(bug.labels)}")
    if bug.description:
        parts.append(f"问题描述:\n{bug.description}")
    if bug.comments:
        parts.append("评论记录:\n" + "\n".join(bug.comments))
    if bug.images:
        parts.append(f"附件截图数量: {len(bug.images)} ({', '.join(i.filename for i in bug.images)})")
    return "\n\n".join(parts)


def _render_report(state: WorkflowState, succeeded: bool) -> str:
    bug: BugInput = state["bug"]
    plan: FixPlan | None = state.get("plan")
    verify: VerifyResult | None = state.get("verify_result")
    review: ReviewResult | None = state.get("review_result")
    deliver: DeliverResult | None = state.get("deliver_result")
    changed = state.get("changed_files") or []
    diff_text = state.get("diff_text") or ""

    lines = [
        f"# Bug 修复报告 - {bug.issue_key or state['run_id']}",
        "",
        f"- **状态**: {'成功交付' if succeeded else '需要人工接管'}",
        f"- **标题**: {bug.title}",
        f"- **来源**: {bug.source}",
        f"- **分支**: `{state.get('branch_name', '')}`",
        f"- **加载规则**: {', '.join(state.get('loaded_rules') or [])}",
    ]
    if deliver and deliver.mr_url:
        lines.append(f"- **GitLab MR**: {deliver.mr_url} (!{deliver.mr_iid})")
    elif deliver and deliver.dry_run:
        lines.append("- **交付模式**: Dry-Run（仅本地提交，未推送远程）")

    if plan:
        lines.extend(
            [
                "",
                "## 根因分析",
                plan.root_cause,
                "",
                "## 修改计划",
                *[f"- {s}" for s in plan.steps],
            ]
        )

    lines.extend(["", "## 变更文件", *([f"- `{f}`" for f in changed] or ["- 无"])])

    if verify:
        lines.extend(["", f"## 自动校验 ({'通过' if verify.passed else '失败'})", verify.summary])
        for chk in verify.checks:
            lines.append(f"### {chk.name} ({'PASS' if chk.passed else 'FAIL'})")
            if chk.output_tail:
                lines.append(f"```text\n{chk.output_tail}\n```")

    if review:
        lines.extend(["", f"## 自检 Review ({'通过' if review.approved else '未通过'})"])
        for issue in review.issues:
            lines.append(f"- {issue}")

    if state.get("error"):
        lines.extend(["", "## 错误信息", f"```text\n{state['error']}\n```"])

    if diff_text:
        lines.extend(["", "## Git Diff", f"```diff\n{diff_text[:12000]}\n```"])

    return "\n".join(lines)


def _normalize_candidate_options(plan: FixPlan, *, force_default: bool = False) -> list[PlanOption]:
    """Normalize LLM-proposed candidate directions and ensure at least one option if forced."""
    normalized: list[PlanOption] = []
    seen_ids: set[str] = set()
    for idx, opt in enumerate(plan.candidate_options, start=1):
        opt_id = (opt.id or f"opt_{idx}").strip() or f"opt_{idx}"
        while opt_id in seen_ids:
            opt_id = f"opt_{idx}_{len(seen_ids) + 1}"
        seen_ids.add(opt_id)
        normalized.append(
            opt.model_copy(
                update={
                    "id": opt_id,
                    "title": opt.title.strip() or f"方案 {idx}",
                    "summary": opt.summary.strip() or plan.root_cause,
                    "target_files": list(opt.target_files or plan.target_files),
                    "steps": list(opt.steps or plan.steps),
                }
            )
        )
    if force_default and not normalized:
        normalized.append(
            PlanOption(
                id="opt_1",
                title="默认推荐修复方案",
                summary=plan.root_cause,
                target_files=list(plan.target_files),
                steps=list(plan.steps),
                risk_level="low",
                recommended=True,
                commit_scope=plan.commit_scope,
                commit_subject=plan.commit_subject,
            )
        )
    if normalized and not any(o.recommended for o in normalized):
        normalized[0] = normalized[0].model_copy(update={"recommended": True})
    return normalized


def _apply_user_decision_to_plan(
    plan: FixPlan | None,
    pending: PendingDecision | None,
    option_id: str = "",
    user_note: str = "",
) -> tuple[FixPlan, PendingDecision]:
    """Merge the user's chosen option and optional guidance into an executable FixPlan."""
    base_plan = plan or FixPlan(root_cause="待根据用户选择实施修复")
    base_pd = pending or PendingDecision(stage_key="locate", options=[], status="pending")
    clean_id = (option_id or "").strip()
    clean_note = (user_note or "").strip()

    chosen: PlanOption | None = None
    if clean_id:
        chosen = next((o for o in base_pd.options if o.id == clean_id), None)
    if chosen is None and not clean_note and base_pd.options:
        chosen = next((o for o in base_pd.options if o.recommended), base_pd.options[0])

    next_files = list(chosen.target_files) if chosen and chosen.target_files else list(base_plan.target_files)
    next_steps = list(chosen.steps) if chosen and chosen.steps else list(base_plan.steps)
    if clean_note:
        guidance_line = f"用户补充要求：{clean_note}"
        if guidance_line not in next_steps:
            next_steps.append(guidance_line)

    updated_plan = base_plan.model_copy(
        update={
            "target_files": next_files,
            "steps": next_steps,
            "commit_scope": (chosen.commit_scope.strip() if chosen and chosen.commit_scope.strip() else base_plan.commit_scope),
            "commit_subject": (chosen.commit_subject.strip() if chosen and chosen.commit_subject.strip() else base_plan.commit_subject),
            "needs_user_choice": False,
        }
    )
    selected_title = chosen.title if chosen else ("自定义修改要求" if clean_note else "默认方案")
    resolved_pd = base_pd.model_copy(
        update={
            "status": "resolved",
            "selected_option_id": chosen.id if chosen else (clean_id or "custom"),
            "selected_title": selected_title,
            "user_note": clean_note,
            "resolved_at": utc_now_iso(),
        }
    )
    return updated_plan, resolved_pd


def _build_compiled_graph(
    settings: Settings,
    sandbox: GitSandbox,
    active_deps: WorkflowDependencies,
    checkpointer: Any,
):
    """Build and compile the stateful LangGraph workflow with human-in-the-loop pause support."""
    llm_factory = active_deps.llm_factory or (lambda fast: create_gemini_llm(settings, fast=fast))
    jira_factory = active_deps.jira_client_factory or (lambda: JiraClient(settings))
    gitlab_factory = active_deps.gitlab_client_factory or (lambda: GitLabClient(settings))
    verifier_fn = active_deps.verifier_fn or run_verification
    cb = active_deps.event_callback

    def intake_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "intake", "开始解析 Bug 输入信息", callback=cb)
        current_bug = state["bug"]
        if (
            current_bug.source == "jira"
            and current_bug.issue_key
            and not current_bug.description
            and not current_bug.images
        ):
            with jira_factory() as jira:
                current_bug = jira.get_issue_as_bug_input(current_bug.issue_key)
            events = _emit(
                events,
                "intake",
                f"已从 Jira 拉取 {current_bug.issue_key}（含 {len(current_bug.images)} 张截图）",
                "success",
                callback=cb,
            )
        return {"bug": current_bug, "events": events, "status": "running"}

    def triage_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "triage", "正在进行多模态问题分析与规则路由", callback=cb)
        current_bug = state["bug"]
        llm = llm_factory(True)
        available_rules = discover_available_rules(settings.target_repo_path)
        prompt = (
            f"你是目标项目（{settings.target_repo_path.name}）的资深排障工程师。请结合文字与截图（如有）分析 Bug，"
            "判断可能需要搜索的模块关键词，并从以下可选规则文件名中选择最相关的 `.cursor/rules/*.mdc`：\n"
            + "\n".join(f"- {r}" for r in available_rules)
        )
        msg = build_multimodal_message(
            f"{prompt}\n\n{_format_bug_context(current_bug)}",
            current_bug.images,
        )
        triage = invoke_structured(
            llm,
            TriageResult,
            [
                SystemMessage(content="请严格输出结构化的 TriageResult JSON。"),
                msg,
            ],
        )
        events = _emit(
            events,
            "triage",
            f"匹配规则: {', '.join(triage.matched_rules) or '默认规则'}；检索方向: {', '.join(triage.suspected_areas[:4])}",
            "success",
            callback=cb,
        )
        return {"triage": triage, "events": events}

    def sandbox_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "sandbox", "正在创建隔离 git worktree 并加载项目规则", callback=cb)
        current_bug = state["bug"]
        triage: TriageResult | None = state.get("triage")
        opts: RunOptions = state["options"]
        requested_branch = (opts.commit_branch or "").strip()
        if requested_branch == "__new__" or (not requested_branch and not settings.target_commit_branch.strip()):
            branch = make_branch_name(current_bug.issue_key, state["run_id"])
            reuse_existing = False
        else:
            branch = requested_branch or settings.target_commit_branch.strip()
            reuse_existing = True
        wt_path = sandbox.create_worktree(state["run_id"], branch, reuse_existing=reuse_existing)
        for warn in sandbox.warnings:
            events = _emit(events, "sandbox", warn, "warning", callback=cb)

        rules_ctx, loaded_rules = load_project_rules(
            wt_path,
            matched_rules=(triage.matched_rules if triage else []),
        )
        events = _emit(
            events,
            "sandbox",
            f"Worktree 就绪: {branch}（已加载 {len(loaded_rules)} 个规则文件）",
            "success",
            callback=cb,
        )
        return {
            "worktree_path": str(wt_path),
            "branch_name": branch,
            "rules_context": rules_ctx,
            "loaded_rules": loaded_rules,
            "events": events,
        }

    def locate_and_plan_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "locate_and_plan", "正在检索源码并定位根因", callback=cb)
        wt_path = Path(state["worktree_path"])
        current_bug = state["bug"]
        triage: TriageResult | None = state.get("triage")
        opts: RunOptions = state["options"]
        llm = llm_factory(False)
        read_tools = build_repo_tools(wt_path, allow_write=False)

        sys_prompt = (
            f"你是负责修复 {settings.target_repo_path.name} 的工程师。"
            "请先使用 search_code、list_files、read_file 工具定位与 Bug 相关的页面/组件/模块/API 文件，"
            "并注意检查同级目录下是否存在 NOTES.md。"
            "只基于实际读取到的代码给出根因分析与最小修改方案，禁止猜测字段或符号名。\n\n"
            "决策规则：\n"
            "- 若根因唯一明确且只有一种最小改法，请将 needs_user_choice 设为 false，直接填写 target_files 与 steps。\n"
            "- 若存在 2 种以上差异明显的修复方向（例如调整前端展示 vs 调整请求参数、局部兼容 vs 组件逻辑调整）、涉及高风险改动或需求存在歧义，请将 needs_user_choice 设为 true，填写 choice_question，并在 candidate_options 中提供 2~4 个候选方向供用户拍板。\n\n"
            f"项目规则摘要：\n{state.get('rules_context', '')[:12000]}"
        )
        user_text = (
            f"{_format_bug_context(current_bug)}\n\n"
            f"初步分诊：{triage.bug_summary if triage else ''}\n"
            f"建议搜索关键词：{', '.join(triage.suspected_areas) if triage else ''}\n"
            "请检索并阅读相关文件后，总结根因、涉及的文件路径以及精确的修改步骤；若存在多种可行方向请一并列出供用户选择。"
        )
        step_events: list[WorkflowEvent] = []

        def _on_locate_step(info: str) -> None:
            ev = WorkflowEvent(node="locate_and_plan", level="info", message=info)
            step_events.append(ev)
            if cb:
                cb(ev)

        investigation = run_react_tool_loop(
            llm,
            read_tools,
            sys_prompt,
            build_multimodal_message(user_text, current_bug.images),
            max_steps=settings.max_agent_steps,
            on_step=_on_locate_step,
        )
        events = [*events, *step_events]
        plan = invoke_structured(
            llm,
            FixPlan,
            [
                SystemMessage(content="根据已核实的调查结果提取结构化 FixPlan；仅当存在多种修改方向或需人工拍板时才将 needs_user_choice 设为 true。"),
                HumanMessage(content=f"Bug 标题: {current_bug.title}\n\n调查结论:\n{investigation}"),
            ],
        )

        normalized_options = _normalize_candidate_options(plan, force_default=opts.confirm_plan)
        should_pause = bool(plan.needs_user_choice and len(normalized_options) >= 2) or bool(opts.confirm_plan)
        plan = plan.model_copy(
            update={
                "needs_user_choice": should_pause,
                "candidate_options": normalized_options,
            }
        )

        if should_pause:
            pending = PendingDecision(
                stage_key="locate",
                question=plan.choice_question.strip() or "模型定位到多个可行修改方向，请选择后继续：",
                options=normalized_options,
                allow_custom=True,
                status="pending",
            )
            events = _emit(
                events,
                "locate_and_plan",
                f"定位完成，生成 {len(normalized_options)} 个修改方向，等待你选择",
                "info",
                callback=cb,
            )
            return {
                "plan": plan,
                "pending_decision": pending,
                "status": "waiting_input",
                "events": events,
            }

        events = _emit(
            events,
            "locate_and_plan",
            f"定位完成，目标文件: {', '.join(plan.target_files) or '待定'}",
            "success",
            callback=cb,
        )
        return {"plan": plan, "pending_decision": None, "events": events}

    def await_choice_node(state: WorkflowState) -> dict[str, Any]:
        pending: PendingDecision | None = state.get("pending_decision")
        plan: FixPlan | None = state.get("plan")
        decision = interrupt(
            {
                "run_id": state["run_id"],
                "stage_key": "locate",
                "question": pending.question if pending else "请选择修改方向",
                "options": [opt.model_dump() for opt in (pending.options if pending else [])],
            }
        )
        option_id = str((decision or {}).get("option_id") or "").strip() if isinstance(decision, dict) else ""
        user_note = str((decision or {}).get("user_note") or "").strip() if isinstance(decision, dict) else ""

        updated_plan, resolved_pd = _apply_user_decision_to_plan(plan, pending, option_id, user_note)
        note_suffix = f"（附带说明：{user_note}）" if user_note else ""
        events = _emit(
            state.get("events", []),
            "locate_and_plan",
            f"已确认修改方向：{resolved_pd.selected_title}{note_suffix}",
            "success",
            callback=cb,
        )
        return {
            "plan": updated_plan,
            "pending_decision": resolved_pd,
            "user_guidance": user_note,
            "status": "running",
            "events": events,
        }

    def route_after_locate(state: WorkflowState) -> str:
        pending = state.get("pending_decision")
        if pending and pending.status == "pending":
            return "await_choice"
        return "patch"

    def patch_node(state: WorkflowState) -> dict[str, Any]:
        retry_count = state.get("retry_count", 0)
        events = _emit(
            state.get("events", []),
            "patch",
            f"正在编写修复代码（第 {retry_count + 1} 次尝试）",
            callback=cb,
        )
        wt_path = Path(state["worktree_path"])
        current_bug = state["bug"]
        triage: TriageResult | None = state.get("triage")
        plan: FixPlan | None = state.get("plan")
        llm = llm_factory(False)
        write_tools = build_repo_tools(
            wt_path,
            allow_write=True,
            allow_high_risk=bool(triage and triage.needs_high_risk_edit),
        )

        feedback_parts: list[str] = []
        user_guidance = (state.get("user_guidance") or "").strip()
        pending_dec: PendingDecision | None = state.get("pending_decision")
        if pending_dec and pending_dec.status == "resolved":
            chosen_desc = f"用户已选定方向：{pending_dec.selected_title}"
            if user_guidance or pending_dec.user_note:
                chosen_desc += f"\n用户补充要求：{user_guidance or pending_dec.user_note}"
            feedback_parts.append(chosen_desc)
        elif user_guidance:
            feedback_parts.append(f"用户补充要求：{user_guidance}")

        if state.get("verify_result") and not state["verify_result"].passed:
            vr: VerifyResult = state["verify_result"]
            fail_logs = "\n\n".join(f"[{c.name}]\n{c.output_tail}" for c in vr.checks if not c.passed)
            feedback_parts.append(f"上次校验失败：{vr.summary}\n{fail_logs}")
        if state.get("review_result") and not state["review_result"].approved:
            rr: ReviewResult = state["review_result"]
            feedback_parts.append("上次自检 Review 未通过：\n" + "\n".join(f"- {i}" for i in rr.issues))

        feedback_text = ("\n\n".join(feedback_parts)) if feedback_parts else "首次修复，请严格按方案执行最小改动。"

        sys_prompt = (
            f"你是修复 {settings.target_repo_path.name} Bug 的工程师。请使用 read_file、edit_file、write_file 完成最小修改，"
            "严守 GEMINI.md 和 .cursor/rules 硬约束（不做无关重构，不伪造字段）。"
            "修改后可用 get_git_diff 复查。\n\n"
            f"项目规则：\n{state.get('rules_context', '')[:16000]}"
        )
        user_text = (
            f"{_format_bug_context(current_bug)}\n\n"
            f"根因：{plan.root_cause if plan else ''}\n"
            f"目标文件：{', '.join(plan.target_files) if plan else ''}\n"
            f"修改步骤：\n" + "\n".join(f"- {s}" for s in (plan.steps if plan else [])) + "\n\n"
            f"反馈与上下文：\n{feedback_text}"
        )
        patch_step_events: list[WorkflowEvent] = []

        def _on_patch_step(info: str) -> None:
            ev = WorkflowEvent(node="patch", level="info", message=info)
            patch_step_events.append(ev)
            if cb:
                cb(ev)

        run_react_tool_loop(
            llm,
            write_tools,
            sys_prompt,
            build_multimodal_message(user_text, current_bug.images),
            max_steps=settings.max_agent_steps,
            on_step=_on_patch_step,
        )
        events = [*events, *patch_step_events]
        changed = sandbox.get_changed_files()
        diff_text = sandbox.get_diff()
        events = _emit(
            events,
            "patch",
            f"补丁已写入，涉及 {len(changed)} 个文件",
            "success" if changed else "warning",
            callback=cb,
        )
        return {"changed_files": changed, "diff_text": diff_text, "events": events}

    def verify_node(state: WorkflowState) -> dict[str, Any]:
        wt_path = Path(state["worktree_path"])
        opts: RunOptions = state["options"]
        events = _emit(
            state.get("events", []),
            "verify",
            f"正在按开发规则定向校验变更文件（ESLint{' + 全量 vue-tsc' if opts.run_typecheck else ''}）",
            callback=cb,
        )
        changed = sandbox.get_changed_files()
        diff_text = sandbox.get_diff()
        vr = verifier_fn(wt_path, changed, opts.run_typecheck, opts.run_unit_test)

        retry_count = state.get("retry_count", 0)
        if not vr.passed:
            retry_count += 1
            events = _emit(events, "verify", f"校验失败：{vr.summary}", "warning", callback=cb)
        else:
            events = _emit(events, "verify", vr.summary, "success", callback=cb)

        return {
            "changed_files": changed,
            "diff_text": diff_text,
            "verify_result": vr,
            "retry_count": retry_count,
            "events": events,
        }

    def self_review_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "self_review", "正在对照项目规范执行 Diff 自检", callback=cb)
        current_bug = state["bug"]
        diff_text = state.get("diff_text") or ""
        llm = llm_factory(False)
        prompt = (
            "请作为高级前端 Code Reviewer 审查以下 git diff 是否准确修复了 Bug 且严格遵守 GEMINI.md 规范。\n"
            f"Bug 信息：\n{_format_bug_context(current_bug)}\n\n"
            f"规则参考：\n{state.get('rules_context', '')[:10000]}\n\n"
            f"Git Diff：\n```diff\n{diff_text[:15000]}\n```\n"
            "若通过请给出简洁中文 mr_title（如 fix(模块): 说明）与 mr_description。"
        )
        review = invoke_structured(
            llm,
            ReviewResult,
            [
                SystemMessage(content="输出结构化 ReviewResult。仅在存在明确规范违例、未修好或危险改动时拒绝。"),
                build_multimodal_message(prompt, current_bug.images),
            ],
        )
        retry_count = state.get("retry_count", 0)
        if not review.approved:
            retry_count += 1
            events = _emit(
                events,
                "self_review",
                f"自检未通过（{len(review.issues)} 个问题），准备重试",
                "warning",
                callback=cb,
            )
        else:
            events = _emit(events, "self_review", "自检 Review 通过", "success", callback=cb)

        return {"review_result": review, "retry_count": retry_count, "events": events}

    def deliver_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(state.get("events", []), "deliver", "正在提交补丁并处理交付", callback=cb)
        current_bug = state["bug"]
        opts: RunOptions = state["options"]
        plan: FixPlan | None = state.get("plan")
        review: ReviewResult | None = state.get("review_result")

        commit_msg = format_commit_message(
            scope=plan.commit_scope if plan else "bugfix",
            subject=plan.commit_subject if plan else current_bug.title,
            issue_key=current_bug.issue_key,
        )
        dry_run = not opts.submit_mr
        use_api = settings.gitlab_use_api
        mr_title = (review.mr_title if review and review.mr_title else commit_msg)[:108]
        mr_desc = (
            review.mr_description
            if review and review.mr_description
            else (plan.root_cause if plan else current_bug.title)
        )
        if current_bug.issue_url:
            mr_desc = f"Jira: {current_bug.issue_url}\n\n{mr_desc}"

        mr_push_options: dict[str, str] | None = None
        if not dry_run and not use_api and state["branch_name"] != settings.target_base_branch:
            mr_push_options = {
                "target": settings.target_base_branch,
                "title": mr_title,
                "description": mr_desc,
            }

        committed, pushed, sha = sandbox.commit_and_push(
            commit_msg,
            dry_run=dry_run,
            mr_push_options=mr_push_options,
            reuse_existing=sandbox.reuse_existing_branch,
        )

        mr_url = ""
        mr_iid: int | None = None
        jira_commented = False

        if not dry_run and pushed:
            if use_api and state["branch_name"] != settings.target_base_branch:
                with gitlab_factory() as gl:
                    mr_url, mr_iid = gl.create_or_update_merge_request(
                        source_branch=state["branch_name"],
                        target_branch=settings.target_base_branch,
                        title=mr_title,
                        description=mr_desc,
                        remove_source_branch=not sandbox.reuse_existing_branch,
                    )
            else:
                mr_url = sandbox.last_push_mr_url
                mr_iid = sandbox.last_push_mr_iid
            if opts.post_jira_comment and current_bug.issue_key and mr_url:
                with jira_factory() as jira:
                    jira.add_comment(
                        current_bug.issue_key,
                        f"AI 自动修复工作流已生成补丁并创建 MR：{mr_url}（分支 `{state['branch_name']}`，提交 `{sha}`），请人工 Review。",
                    )
                jira_commented = True

        deliver_res = DeliverResult(
            committed=committed,
            pushed=pushed,
            dry_run=dry_run,
            branch_name=state.get("branch_name", ""),
            commit_sha=sha,
            commit_message=commit_msg,
            mr_url=mr_url,
            mr_iid=mr_iid,
            jira_commented=jira_commented,
        )
        next_state: WorkflowState = {**state, "deliver_result": deliver_res}
        report = _render_report(next_state, succeeded=True)
        events = _emit(
            events,
            "deliver",
            f"交付完成：{mr_url}" if mr_url else f"Dry-Run 本地提交完成 ({sha})",
            "success",
            callback=cb,
        )
        return {
            "deliver_result": deliver_res,
            "status": "completed",
            "report_markdown": report,
            "events": events,
        }

    def handoff_node(state: WorkflowState) -> dict[str, Any]:
        events = _emit(
            state.get("events", []),
            "handoff",
            "达到最大重试次数，生成人工接管报告",
            "warning",
            callback=cb,
        )
        report = _render_report(state, succeeded=False)
        return {"status": "handoff", "report_markdown": report, "events": events}

    def route_after_verify(state: WorkflowState) -> str:
        vr = state.get("verify_result")
        if vr and vr.passed:
            return "self_review"
        if state.get("retry_count", 0) < state.get("max_retries", settings.max_fix_retries):
            return "patch"
        return "handoff"

    def route_after_review(state: WorkflowState) -> str:
        rr = state.get("review_result")
        if rr and rr.approved:
            return "deliver"
        if state.get("retry_count", 0) < state.get("max_retries", settings.max_fix_retries):
            return "patch"
        return "handoff"

    builder = StateGraph(WorkflowState)
    builder.add_node("intake", intake_node)
    builder.add_node("triage", triage_node)
    builder.add_node("sandbox", sandbox_node)
    builder.add_node("locate_and_plan", locate_and_plan_node)
    builder.add_node("await_choice", await_choice_node)
    builder.add_node("patch", patch_node)
    builder.add_node("verify", verify_node)
    builder.add_node("self_review", self_review_node)
    builder.add_node("deliver", deliver_node)
    builder.add_node("handoff", handoff_node)

    builder.add_edge(START, "intake")
    builder.add_edge("intake", "triage")
    builder.add_edge("triage", "sandbox")
    builder.add_edge("sandbox", "locate_and_plan")
    builder.add_conditional_edges(
        "locate_and_plan",
        route_after_locate,
        {"await_choice": "await_choice", "patch": "patch"},
    )
    builder.add_edge("await_choice", "patch")
    builder.add_edge("patch", "verify")
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {"self_review": "self_review", "patch": "patch", "handoff": "handoff"},
    )
    builder.add_conditional_edges(
        "self_review",
        route_after_review,
        {"deliver": "deliver", "patch": "patch", "handoff": "handoff"},
    )
    builder.add_edge("deliver", END)
    builder.add_edge("handoff", END)

    return builder.compile(checkpointer=checkpointer)


def _execute_compiled_graph(
    graph: Any,
    input_or_cmd: Any,
    config: dict[str, Any],
    initial_state: WorkflowState,
    sandbox: GitSandbox,
    opts: RunOptions,
    cb: Callable[[WorkflowEvent], None] | None,
    state_cb: Callable[[WorkflowState], None] | None,
) -> RunRecord:
    """Stream graph execution, detect human-in-the-loop interrupts, and preserve worktree while paused."""
    rid = initial_state["run_id"]
    bug = initial_state["bug"]
    final_state: WorkflowState = dict(initial_state)  # type: ignore[assignment]
    is_interrupted = False

    try:
        for chunk in graph.stream(input_or_cmd, config=config, stream_mode="values"):
            if isinstance(chunk, dict):
                final_state = dict(chunk)  # type: ignore[assignment]
                if "__interrupt__" in final_state:
                    final_state["status"] = "waiting_input"
                if state_cb:
                    state_cb(final_state)

        snapshot = graph.get_state(config)
        is_interrupted = bool("__interrupt__" in final_state or (snapshot and snapshot.next))
        if is_interrupted:
            final_state["status"] = "waiting_input"
            if state_cb:
                state_cb(final_state)
    except Exception as exc:  # noqa: BLE001
        err_events = _emit(final_state.get("events", []), "workflow", f"工作流异常中止: {exc}", "error", cb)
        final_state = {
            **final_state,
            "status": "failed",
            "error": str(exc),
            "events": err_events,
        }
        final_state["report_markdown"] = _render_report(final_state, succeeded=False)
    finally:
        if not is_interrupted and not opts.keep_worktree:
            sandbox.cleanup()

    current_node = (
        "locate"
        if is_interrupted
        else (final_state.get("events") or [WorkflowEvent(node="done", message="")])[-1].node
    )
    return RunRecord(
        run_id=rid,
        updated_at=utc_now_iso(),
        status=final_state.get("status", "failed"),  # type: ignore[arg-type]
        current_node=current_node,
        bug=final_state.get("bug", bug),
        options=opts,
        triage=final_state.get("triage"),
        plan=final_state.get("plan"),
        pending_decision=final_state.get("pending_decision"),
        worktree_path=final_state.get("worktree_path", ""),
        branch_name=final_state.get("branch_name", ""),
        rules_context=final_state.get("rules_context", ""),
        loaded_rules=final_state.get("loaded_rules") or [],
        changed_files=final_state.get("changed_files") or [],
        diff_text=final_state.get("diff_text") or "",
        verify_result=final_state.get("verify_result"),
        review_result=final_state.get("review_result"),
        deliver_result=final_state.get("deliver_result"),
        retry_count=final_state.get("retry_count", 0),
        error=final_state.get("error", ""),
        report_markdown=final_state.get("report_markdown", ""),
        events=final_state.get("events") or [],
    )


def run_workflow(
    settings: Settings,
    bug: BugInput,
    options: RunOptions | None = None,
    deps: WorkflowDependencies | None = None,
    run_id: str | None = None,
) -> RunRecord:
    """Compile and execute the LangGraph autonomous bugfix workflow."""
    opts = options or RunOptions(
        submit_mr=not settings.dry_run,
        run_typecheck=settings.run_typecheck,
        run_unit_test=settings.run_unit_test,
        post_jira_comment=settings.post_jira_comment,
    )
    active_deps = deps or WorkflowDependencies()
    rid = run_id or uuid.uuid4().hex[:12]

    sandbox = (
        active_deps.sandbox_factory()
        if active_deps.sandbox_factory
        else GitSandbox(settings.target_repo_path, settings.worktree_root, settings.target_base_branch)
    )
    checkpointer = active_deps.checkpointer if active_deps.checkpointer is not None else _DEFAULT_CHECKPOINTER
    graph = _build_compiled_graph(settings, sandbox, active_deps, checkpointer)
    config: dict[str, Any] = {"configurable": {"thread_id": rid}}

    initial_state: WorkflowState = {
        "run_id": rid,
        "bug": bug,
        "options": opts,
        "retry_count": 0,
        "max_retries": settings.max_fix_retries,
        "status": "running",
        "events": [],
    }
    return _execute_compiled_graph(
        graph,
        initial_state,
        config,
        initial_state,
        sandbox,
        opts,
        active_deps.event_callback,
        active_deps.state_callback,
    )


def resume_workflow(
    settings: Settings,
    record: RunRecord,
    *,
    option_id: str = "",
    user_note: str = "",
    deps: WorkflowDependencies | None = None,
) -> RunRecord:
    """Resume a paused LangGraph workflow after the user chooses a fix direction."""
    active_deps = deps or WorkflowDependencies()
    opts = record.options
    rid = record.run_id
    cb = active_deps.event_callback

    if active_deps.sandbox_factory:
        sandbox = active_deps.sandbox_factory()
    elif record.worktree_path and Path(record.worktree_path).exists():
        sandbox = GitSandbox.from_existing_worktree(
            settings.target_repo_path,
            Path(record.worktree_path),
            branch_name=record.branch_name,
            base_branch=settings.target_base_branch,
        )
    else:
        sandbox = GitSandbox(settings.target_repo_path, settings.worktree_root, settings.target_base_branch)
        branch = record.branch_name or opts.commit_branch or make_branch_name(record.bug.issue_key, rid)
        reuse_existing = bool(record.branch_name and not record.branch_name.startswith("fix/"))
        wt_path = sandbox.create_worktree(rid, branch, reuse_existing=reuse_existing)
        record.worktree_path = str(wt_path)
        record.branch_name = branch

    checkpointer = active_deps.checkpointer if active_deps.checkpointer is not None else _DEFAULT_CHECKPOINTER
    graph = _build_compiled_graph(settings, sandbox, active_deps, checkpointer)
    config: dict[str, Any] = {"configurable": {"thread_id": rid}}
    snapshot = graph.get_state(config)

    seed_state: WorkflowState = {
        "run_id": rid,
        "bug": record.bug,
        "options": opts,
        "triage": record.triage,
        "rules_context": record.rules_context,
        "loaded_rules": list(record.loaded_rules),
        "worktree_path": record.worktree_path,
        "branch_name": record.branch_name,
        "plan": record.plan,
        "pending_decision": record.pending_decision,
        "user_guidance": user_note,
        "retry_count": record.retry_count,
        "max_retries": settings.max_fix_retries,
        "status": "running",
        "events": list(record.events),
    }

    if snapshot and snapshot.next:
        input_or_cmd: Any = Command(resume={"option_id": option_id, "user_note": user_note})
    else:
        # Fallback when in-memory checkpointer lost the thread (e.g. process restarted while waiting)
        updated_plan, resolved_pd = _apply_user_decision_to_plan(
            record.plan,
            record.pending_decision,
            option_id,
            user_note,
        )
        note_suffix = f"（附带说明：{user_note}）" if user_note else ""
        events = _emit(
            list(record.events),
            "locate_and_plan",
            f"已确认修改方向：{resolved_pd.selected_title}{note_suffix}",
            "success",
            callback=cb,
        )
        seed_state["plan"] = updated_plan
        seed_state["pending_decision"] = resolved_pd
        seed_state["events"] = events
        graph.update_state(config, seed_state, as_node="await_choice")
        input_or_cmd = None

    resumed_rec = _execute_compiled_graph(
        graph,
        input_or_cmd,
        config,
        seed_state,
        sandbox,
        opts,
        cb,
        active_deps.state_callback,
    )
    resumed_rec.created_at = record.created_at
    resumed_rec.project_id = record.project_id
    resumed_rec.project_name = record.project_name
    resumed_rec.repo_path = record.repo_path
    resumed_rec.template_id = record.template_id
    resumed_rec.template_name = record.template_name
    resumed_rec.attachments = list(record.attachments)
    return resumed_rec
