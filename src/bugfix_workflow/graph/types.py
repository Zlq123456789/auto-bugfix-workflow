"""Core LangGraph state definitions, dependency container, and checkpointer factory."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from bugfix_workflow.integrations.gitlab_client import GitLabClient
from bugfix_workflow.integrations.jira_client import JiraClient
from bugfix_workflow.models import (
    BugInput,
    DeliverResult,
    FixPlan,
    PendingDecision,
    ReviewResult,
    RunOptions,
    TriageResult,
    VerifyResult,
    WorkflowEvent,
)
from bugfix_workflow.workspace.git_sandbox import GitSandbox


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
