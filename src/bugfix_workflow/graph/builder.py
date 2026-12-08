"""LangGraph assembly, execution streaming, run_workflow, and resume_workflow."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from bugfix_workflow.config import Settings
from bugfix_workflow.graph.helpers import _apply_user_decision_to_plan, _render_report
from bugfix_workflow.graph.nodes_execution import build_execution_nodes
from bugfix_workflow.graph.nodes_planning import build_planning_nodes
from bugfix_workflow.graph.types import (
    _DEFAULT_CHECKPOINTER,
    WorkflowDependencies,
    WorkflowState,
    _emit,
)
from bugfix_workflow.models import BugInput, RunOptions, RunRecord, WorkflowEvent, utc_now_iso
from bugfix_workflow.workspace.git_sandbox import GitSandbox, make_branch_name


def _build_compiled_graph(
    settings: Settings,
    sandbox: GitSandbox,
    active_deps: WorkflowDependencies,
    checkpointer: Any,
):
    """Build and compile the stateful LangGraph workflow with human-in-the-loop pause support."""
    planning = build_planning_nodes(settings, sandbox, active_deps)
    execution = build_execution_nodes(settings, sandbox, active_deps)

    builder = StateGraph(WorkflowState)
    builder.add_node("intake", planning["intake"])
    builder.add_node("triage", planning["triage"])
    builder.add_node("sandbox", planning["sandbox"])
    builder.add_node("locate_and_plan", planning["locate_and_plan"])
    builder.add_node("await_choice", planning["await_choice"])
    builder.add_node("patch", execution["patch"])
    builder.add_node("verify", execution["verify"])
    builder.add_node("self_review", execution["self_review"])
    builder.add_node("deliver", execution["deliver"])
    builder.add_node("handoff", execution["handoff"])

    builder.add_edge(START, "intake")
    builder.add_edge("intake", "triage")
    builder.add_edge("triage", "sandbox")
    builder.add_edge("sandbox", "locate_and_plan")
    builder.add_conditional_edges(
        "locate_and_plan",
        planning["route_after_locate"],
        {"await_choice": "await_choice", "patch": "patch"},
    )
    builder.add_edge("await_choice", "patch")
    builder.add_edge("patch", "verify")
    builder.add_conditional_edges(
        "verify",
        execution["route_after_verify"],
        {"self_review": "self_review", "patch": "patch", "handoff": "handoff"},
    )
    builder.add_conditional_edges(
        "self_review",
        execution["route_after_review"],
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
