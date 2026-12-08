"""Stage updates, background LangGraph execution, and SSE event streaming."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable

from bugfix_workflow.config import Settings
from bugfix_workflow.models import (
    AUTO_TEMPLATE_ID,
    BugInput,
    DeliverResult,
    RunOptions,
    RunRecord,
    StageProgress,
    VerifyResult,
    WorkflowEvent,
    default_pipeline_stages,
    normalize_dynamic_stages,
    utc_now_iso,
)
from bugfix_workflow.runner.storage import _apply_stage_update

if TYPE_CHECKING:
    from bugfix_workflow.graph import WorkflowDependencies, WorkflowState

NODE_TO_STAGE = {
    "intake": "intake",
    "triage": "rules",
    "rules": "rules",
    "sandbox": "sandbox",
    "locate_and_plan": "locate",
    "await_choice": "locate",
    "locate": "locate",
    "patch": "patch",
    "verify": "verify",
    "self_review": "review",
    "review": "review",
    "deliver": "deliver",
}


class RunExecutionMixin:
    """Progress updates, background workers, and SSE streaming for WorkflowRunner."""

    def set_run_stages(
        self,
        run_id: str,
        stages: list[StageProgress | dict[str, Any]],
        *,
        message: str = "",
        run_status: str | None = None,
        model_source: str | None = None,
        model_label: str | None = None,
    ) -> RunRecord | None:
        """Replace a run's workflow stages with dynamically planned steps and notify SSE subscribers."""
        normalized = normalize_dynamic_stages(stages)
        ev: WorkflowEvent | None = None

        def _apply(rec: RunRecord) -> RunRecord:
            nonlocal ev
            now = utc_now_iso()
            rec.updated_at = now
            rec.stages = normalized
            active_stage = next((s for s in normalized if s.status in ("running", "retrying")), None)
            if active_stage is None:
                active_stage = next((s for s in normalized if s.enabled), None)
            rec.current_node = active_stage.key if active_stage else ""

            if model_source is not None:
                rec.options.model_source = model_source  # type: ignore[assignment]
            if model_label is not None:
                rec.options.model_label = model_label
            if run_status:
                rec.status = run_status  # type: ignore[assignment]
            elif rec.status in ("queued", "ready"):
                rec.status = "running"

            summary = message.strip() or f"已按对话任务自动生成 {len(normalized)} 个流程节点"
            ev = WorkflowEvent(
                timestamp=now,
                node=rec.current_node or "plan",
                level="info",
                message=summary,
            )
            rec.events.append(ev)
            return rec

        rec = self.mutate_run(run_id, _apply)
        if not rec:
            return None
        if ev is not None:
            self._publish(run_id, ev)
        if rec.status in ("completed", "handoff", "failed"):
            self._publish(run_id, None)
        return rec

    def update_run_progress(
        self,
        run_id: str,
        *,
        stage_key: str | None = None,
        stage_status: str | None = None,
        stage_label: str | None = None,
        stage_description: str | None = None,
        message: str = "",
        level: str = "info",
        run_status: str | None = None,
        changed_files: list[str] | None = None,
        diff_text: str | None = None,
        verify_result: VerifyResult | None = None,
        deliver_result: DeliverResult | None = None,
        report_markdown: str | None = None,
        error: str | None = None,
        model_source: str | None = None,
        model_label: str | None = None,
        output_log: str | None = None,
    ) -> RunRecord | None:
        """Update stage status, run status, diff, and broadcast SSE event."""
        ev: WorkflowEvent | None = None

        def _apply(rec: RunRecord) -> RunRecord:
            nonlocal ev
            now = utc_now_iso()
            rec.updated_at = now

            if model_source is not None:
                rec.options.model_source = model_source  # type: ignore[assignment]
            if model_label is not None:
                rec.options.model_label = model_label

            if stage_key and stage_status:
                rec.current_node = stage_key
                existing = next((s for s in rec.stages if s.key == stage_key), None)
                if existing is None and (rec.template_id == AUTO_TEMPLATE_ID or (stage_label and stage_label.strip())):
                    lbl = (stage_label or "").strip() or stage_key
                    desc = (stage_description or "").strip() or (message.strip().splitlines()[0][:44] if message.strip() else "")
                    rec.stages.append(
                        StageProgress(
                            key=stage_key,
                            label=lbl,
                            description=desc,
                            is_custom=True,
                        )
                    )
                elif existing is not None:
                    if stage_label and stage_label.strip():
                        existing.label = stage_label.strip()
                    if stage_description and stage_description.strip():
                        existing.description = stage_description.strip()
                rec.stages = _apply_stage_update(
                    rec.stages,
                    stage_key,
                    stage_status,
                    detail=message,
                    output_log=output_log,
                )
                if run_status is None:
                    if stage_status in ("running", "retrying"):
                        rec.status = "running"
                    elif stage_status in ("done", "skipped") and rec.status in ("running", "ready", "queued"):
                        enabled_stages = [s for s in rec.stages if s.enabled]
                        if enabled_stages and all(s.status in ("done", "skipped") for s in enabled_stages):
                            rec.status = "completed"
                        elif enabled_stages and not any(s.status in ("running", "retrying") for s in enabled_stages):
                            first_unfinished = next(
                                (s for s in enabled_stages if s.status not in ("done", "skipped")),
                                None,
                            )
                            if (
                                first_unfinished is not None
                                and first_unfinished.trigger_mode == "manual"
                                and first_unfinished.status == "waiting"
                            ):
                                rec.status = "completed"

            if run_status:
                rec.status = run_status  # type: ignore[assignment]
            if changed_files is not None:
                rec.changed_files = changed_files
            if diff_text is not None:
                rec.diff_text = diff_text
            if verify_result is not None:
                rec.verify_result = verify_result
            if deliver_result is not None:
                rec.deliver_result = deliver_result
            if report_markdown is not None:
                rec.report_markdown = report_markdown
            if error is not None:
                rec.error = error

            if message:
                ev = WorkflowEvent(
                    timestamp=now,
                    node=stage_key or rec.current_node,
                    level=level,  # type: ignore[arg-type]
                    message=message,
                )
                rec.events.append(ev)
            return rec

        rec = self.mutate_run(run_id, _apply)
        if not rec:
            return None
        if ev is not None:
            self._publish(run_id, ev)
        if rec.status in ("completed", "handoff", "failed"):
            self._publish(run_id, None)
        return rec

    def _run_graph_worker(
        self,
        record: RunRecord,
        eff_cfg: Settings,
        run_fn: Callable[[WorkflowDependencies], RunRecord],
    ) -> None:
        """Execute or resume a LangGraph run in a background thread while streaming progress."""
        run_id = record.run_id
        collected_events = list(record.events)
        stages = [s.model_copy() for s in (record.stages or default_pipeline_stages())]

        def on_event(ev: WorkflowEvent) -> None:
            nonlocal stages
            collected_events.append(ev)
            stage_key = NODE_TO_STAGE.get(ev.node)
            if stage_key:
                if ev.level == "success":
                    st_status = "done"
                elif ev.level == "error":
                    st_status = "failed"
                elif ev.level == "warning" and stage_key in ("patch", "verify", "review"):
                    st_status = "retrying"
                else:
                    st_status = "running"
                stages = _apply_stage_update(stages, stage_key, st_status, detail=ev.message)
            record.status = "running"
            record.current_node = stage_key or ev.node
            record.stages = stages
            record.updated_at = utc_now_iso()
            record.events = list(collected_events)
            self.save_record(record)
            self._publish(run_id, ev)

        def on_state(st: WorkflowState) -> None:
            if st.get("triage") is not None:
                record.triage = st.get("triage")
            if st.get("plan") is not None:
                record.plan = st.get("plan")
            if "pending_decision" in st:
                record.pending_decision = st.get("pending_decision")
            if st.get("worktree_path"):
                record.worktree_path = st.get("worktree_path", "")
            if st.get("branch_name"):
                record.branch_name = st.get("branch_name", "")
            if st.get("rules_context"):
                record.rules_context = st.get("rules_context", "")
            if st.get("loaded_rules"):
                record.loaded_rules = list(st.get("loaded_rules") or [])
            record.updated_at = utc_now_iso()
            self.save_record(record)

        from bugfix_workflow.graph import WorkflowDependencies

        deps = self._deps_factory() if self._deps_factory else WorkflowDependencies()
        deps.event_callback = on_event
        deps.state_callback = on_state
        if deps.checkpointer is None:
            deps.checkpointer = self._checkpointer

        final_rec = run_fn(deps)
        final_rec.project_id = record.project_id
        final_rec.project_name = record.project_name
        final_rec.repo_path = record.repo_path
        final_rec.template_id = record.template_id
        final_rec.template_name = record.template_name
        if record.attachments and not final_rec.attachments:
            final_rec.attachments = list(record.attachments)

        if final_rec.status == "waiting_input":
            opt_count = len(final_rec.pending_decision.options) if final_rec.pending_decision else 0
            wait_detail = f"已生成 {opt_count} 个修改方向，等待你选择" if opt_count else "等待确认修改方案"
            stages = _apply_stage_update(stages, "locate", "waiting", detail=wait_detail)
            final_rec.current_node = "locate"
        else:
            for st in stages:
                if final_rec.status == "completed" and st.status in ("running", "retrying"):
                    st.status = "done"
                    st.finished_at = utc_now_iso()
                elif final_rec.status in ("handoff", "failed") and st.status in ("running", "retrying"):
                    st.status = "failed"
                    st.finished_at = utc_now_iso()

        final_rec.stages = stages
        self.save_record(final_rec)
        if final_rec.status == "waiting_input" and final_rec.events:
            self._publish(run_id, final_rec.events[-1])
        elif final_rec.status in ("completed", "handoff", "failed"):
            if hasattr(self._checkpointer, "delete_thread"):
                try:
                    self._checkpointer.delete_thread(run_id)
                except Exception:  # noqa: BLE001
                    pass
            self._publish(run_id, None)

    def start_run_background(
        self,
        bug: BugInput,
        options: RunOptions,
        *,
        project_id: str = "",
        project_name: str = "",
        repo_path: str = "",
        settings_override: Settings | None = None,
    ) -> RunRecord:
        """Create initial RunRecord, persist it, and launch execution in a background thread."""
        eff_cfg = settings_override or self.settings
        run_id = uuid.uuid4().hex[:12]
        eff_pid = project_id or eff_cfg.antigravity_target_project_id
        eff_rpath = repo_path or str(eff_cfg.target_repo_path)
        eff_pname = project_name or (Path(eff_rpath).name if eff_rpath else "")
        record = RunRecord(
            run_id=run_id,
            project_id=eff_pid,
            project_name=eff_pname,
            repo_path=eff_rpath,
            status="queued",
            current_node="queued",
            bug=bug,
            options=options,
        )
        self.save_record(record)

        def _worker() -> None:
            from bugfix_workflow.graph import run_workflow

            self._run_graph_worker(
                record,
                eff_cfg,
                lambda deps: run_workflow(eff_cfg, bug, options=options, deps=deps, run_id=run_id),
            )

        thread = threading.Thread(target=_worker, name=f"bugfix-{run_id}", daemon=True)
        thread.start()
        return record

    def resume_run_background(
        self,
        run_id: str,
        *,
        option_id: str = "",
        user_note: str = "",
        settings_override: Settings | None = None,
    ) -> RunRecord | None:
        """Resume a waiting_input LangGraph run after the user selects a fix direction."""
        with self._lock:
            rec = self.get_run(run_id)
            if not rec:
                return None
            if rec.status != "waiting_input":
                raise ValueError(f"当前任务状态为 {rec.status}，不需要提交方向选择")
            rec.status = "running"
            rec.current_node = "locate"
            rec.updated_at = utc_now_iso()
            rec.stages = _apply_stage_update(
                rec.stages,
                "locate",
                "running",
                detail="已收到你的选择，正在恢复工作流...",
            )
            self.save_record(rec)

        eff_cfg = settings_override or self.settings

        def _worker() -> None:
            from bugfix_workflow.graph import resume_workflow

            self._run_graph_worker(
                rec,
                eff_cfg,
                lambda deps: resume_workflow(
                    eff_cfg,
                    rec,
                    option_id=option_id,
                    user_note=user_note,
                    deps=deps,
                ),
            )

        thread = threading.Thread(target=_worker, name=f"bugfix-resume-{run_id}", daemon=True)
        thread.start()
        return rec

    def run_sync(self, bug: BugInput, options: RunOptions) -> RunRecord:
        """Execute synchronously (used by CLI) and persist artifacts."""
        from bugfix_workflow.graph import WorkflowDependencies, run_workflow

        run_id = uuid.uuid4().hex[:12]
        deps = self._deps_factory() if self._deps_factory else WorkflowDependencies()
        record = run_workflow(self.settings, bug, options=options, deps=deps, run_id=run_id)
        self.save_record(record)
        return record

    async def subscribe_events(self, run_id: str) -> AsyncIterator[str]:
        """Yield SSE-formatted event strings for a run until completion."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[WorkflowEvent | None] = asyncio.Queue()

        with self._lock:
            self._subscribers.setdefault(run_id, []).append((loop, queue))

        try:
            existing = self.get_run(run_id)
            if existing:
                for ev in existing.events:
                    yield f"data: {ev.model_dump_json()}\n\n"
                if existing.status in ("completed", "handoff", "failed"):
                    yield f"event: done\ndata: {json.dumps({'status': existing.status})}\n\n"
                    return

            while True:
                item = await queue.get()
                if item is None:
                    latest = self.get_run(run_id)
                    status = latest.status if latest else "completed"
                    yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
                    break
                yield f"data: {item.model_dump_json()}\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(run_id, [])
                self._subscribers[run_id] = [(lp, q) for lp, q in subs if q is not queue]
