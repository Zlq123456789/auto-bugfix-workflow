"""Planning-phase LangGraph nodes (intake, triage, sandbox, locate_and_plan, await_choice)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import interrupt

from bugfix_workflow.config import Settings
from bugfix_workflow.graph.helpers import (
    _apply_user_decision_to_plan,
    _format_bug_context,
    _normalize_candidate_options,
)
from bugfix_workflow.graph.types import WorkflowDependencies, WorkflowState, _emit
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.llm import (
    build_multimodal_message,
    create_gemini_llm,
    invoke_structured,
    run_react_tool_loop,
)
from bugfix_workflow.models import (
    FixPlan,
    PendingDecision,
    RunOptions,
    TriageResult,
    WorkflowEvent,
)
from bugfix_workflow.workspace.git_sandbox import GitSandbox, make_branch_name
from bugfix_workflow.workspace.repo_tools import build_repo_tools
from bugfix_workflow.workspace.rules_loader import discover_available_rules, load_project_rules


def build_planning_nodes(
    settings: Settings,
    sandbox: GitSandbox,
    active_deps: WorkflowDependencies,
) -> dict[str, Callable[[WorkflowState], Any]]:
    """Construct intake, triage, sandbox, locate_and_plan, await_choice, and routing callables."""
    llm_factory = active_deps.llm_factory or (lambda fast: create_gemini_llm(settings, fast=fast))
    jira_factory = active_deps.jira_client_factory or (lambda: JiraClient(settings))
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

    return {
        "intake": intake_node,
        "triage": triage_node,
        "sandbox": sandbox_node,
        "locate_and_plan": locate_and_plan_node,
        "await_choice": await_choice_node,
        "route_after_locate": route_after_locate,
    }
