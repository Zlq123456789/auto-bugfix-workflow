"""Execution-phase LangGraph nodes (patch, verify, self_review, deliver, handoff)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import SystemMessage

from bugfix_workflow.config import Settings
from bugfix_workflow.graph.helpers import _format_bug_context, _render_report
from bugfix_workflow.graph.types import WorkflowDependencies, WorkflowState, _emit
from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.llm import (
    build_multimodal_message,
    create_gemini_llm,
    invoke_structured,
    run_react_tool_loop,
)
from bugfix_workflow.models import (
    DeliverResult,
    FixPlan,
    PendingDecision,
    ReviewResult,
    RunOptions,
    TriageResult,
    VerifyResult,
    WorkflowEvent,
)
from bugfix_workflow.workspace.git_sandbox import GitSandbox, format_commit_message
from bugfix_workflow.workspace.repo_tools import build_repo_tools
from bugfix_workflow.workspace.verifier import run_verification


def build_execution_nodes(
    settings: Settings,
    sandbox: GitSandbox,
    active_deps: WorkflowDependencies,
) -> dict[str, Callable[[WorkflowState], Any]]:
    """Construct patch, verify, self_review, deliver, handoff, and routing callables."""
    llm_factory = active_deps.llm_factory or (lambda fast: create_gemini_llm(settings, fast=fast))
    jira_factory = active_deps.jira_client_factory or (lambda: JiraClient(settings))
    gitlab_factory = active_deps.gitlab_client_factory or (lambda: GitLabClient(settings))
    verifier_fn = active_deps.verifier_fn or run_verification
    cb = active_deps.event_callback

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

    return {
        "patch": patch_node,
        "verify": verify_node,
        "self_review": self_review_node,
        "deliver": deliver_node,
        "handoff": handoff_node,
        "route_after_verify": route_after_verify,
        "route_after_review": route_after_review,
    }
