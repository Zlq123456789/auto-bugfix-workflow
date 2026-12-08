"""Formatting, report rendering, and plan-choice helpers for LangGraph nodes."""

from __future__ import annotations

from bugfix_workflow.graph.types import WorkflowState
from bugfix_workflow.models import (
    BugInput,
    DeliverResult,
    FixPlan,
    PendingDecision,
    PlanOption,
    ReviewResult,
    VerifyResult,
    utc_now_iso,
)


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
