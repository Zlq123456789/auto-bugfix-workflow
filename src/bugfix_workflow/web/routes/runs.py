"""Run lifecycle, claiming, progress reporting, attachments, and SSE routes."""

from __future__ import annotations

import base64
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from bugfix_workflow.integrations.antigravity_client import AntigravityClientError
from bugfix_workflow.integrations.jira_client import JiraClient, JiraClientError
from bugfix_workflow.models import (
    AUTO_TEMPLATE_ID,
    BugInput,
    DeliverResult,
    ImageInput,
    RunRecord,
    VerifyResult,
)
from bugfix_workflow.web.context import WebAppContext
from bugfix_workflow.web.dispatch import _dispatch_to_antigravity, _persist_zero_key_task
from bugfix_workflow.web.prompt_builder import rebuild_run_prompt
from bugfix_workflow.web.schemas import (
    AutoRunRequest,
    ClaimRunRequest,
    DecisionSubmitRequest,
    DispatchRequest,
    JiraRunRequest,
    ProgressUpdateRequest,
    StagesSetRequest,
)


def build_runs_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/runs/jira")
    def start_jira_run(request: Request, payload: JiraRunRequest):
        cur_runner = ctx.runner
        eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)
        clean_key = payload.issue_key.strip().upper()
        opts, is_client_mode, chosen_model = ctx.build_run_options(
            eff_cfg,
            execution_mode=payload.execution_mode,
            model=payload.model,
            commit_branch=payload.commit_branch,
            submit_mr=payload.submit_mr,
            run_typecheck=payload.run_typecheck,
            run_unit_test=payload.run_unit_test,
            post_jira_comment=payload.post_jira_comment,
            keep_worktree=payload.keep_worktree,
            auto_claim=payload.auto_claim,
            confirm_plan=payload.confirm_plan,
        )

        if not eff_cfg.gemini_configured:
            if not eff_cfg.jira_configured:
                raise HTTPException(status_code=400, detail="Jira 凭据未配置，请先在页面上方填写账号密码并保存")
            try:
                with JiraClient(eff_cfg) as client:
                    bug = client.get_issue_as_bug_input(clean_key)
            except JiraClientError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            rec = ctx.create_zero_key_and_maybe_dispatch(
                eff_cfg,
                resolved_ctx,
                is_default,
                bug,
                opts,
                is_client_mode=is_client_mode,
                auto_claim=payload.auto_claim,
                chosen_model=chosen_model,
                template_id=payload.template_id,
            )
            return rec.model_dump()

        bug = BugInput(source="jira", issue_key=clean_key, title=clean_key)
        rec = cur_runner.start_run_background(
            bug,
            opts,
            project_id=eff_cfg.antigravity_target_project_id,
            project_name=resolved_ctx.project_name or eff_cfg.target_repo_path.name,
            repo_path=str(eff_cfg.target_repo_path),
            settings_override=eff_cfg,
        )
        return rec.model_dump()

    @router.post("/api/runs/manual")
    async def start_manual_run(
        request: Request,
        title: str = Form(...),
        description: str = Form(""),
        submit_mr: bool = Form(False),
        run_typecheck: bool = Form(False),
        run_unit_test: bool = Form(False),
        keep_worktree: bool = Form(False),
        auto_claim: bool = Form(True),
        confirm_plan: bool = Form(False),
        commit_branch: str = Form(""),
        model: str = Form(""),
        execution_mode: str = Form("web"),
        template_id: str = Form(""),
        images: Optional[list[UploadFile]] = File(default=None),
    ):
        cur_runner = ctx.runner
        img_inputs: list[ImageInput] = []
        for idx, file in enumerate(images or []):
            raw = await file.read()
            if not raw:
                continue
            img_inputs.append(
                ImageInput(
                    filename=file.filename or f"screenshot_{idx + 1}.png",
                    mime_type=file.content_type or "image/png",
                    data_base64=base64.b64encode(raw).decode("ascii"),
                )
            )

        def _create_sync() -> dict[str, Any]:
            eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)
            bug = BugInput(
                source="manual",
                title=title.strip(),
                description=description.strip(),
                images=img_inputs,
            )
            opts, is_client_mode, chosen_model = ctx.build_run_options(
                eff_cfg,
                execution_mode=execution_mode,
                model=model,
                commit_branch=commit_branch,
                submit_mr=submit_mr,
                run_typecheck=run_typecheck,
                run_unit_test=run_unit_test,
                post_jira_comment=False,
                keep_worktree=keep_worktree,
                auto_claim=auto_claim,
                confirm_plan=confirm_plan,
            )
            if not eff_cfg.gemini_configured:
                rec = ctx.create_zero_key_and_maybe_dispatch(
                    eff_cfg,
                    resolved_ctx,
                    is_default,
                    bug,
                    opts,
                    is_client_mode=is_client_mode,
                    auto_claim=auto_claim,
                    chosen_model=chosen_model,
                    template_id=template_id,
                )
                return rec.model_dump()

            rec = cur_runner.start_run_background(
                bug,
                opts,
                project_id=eff_cfg.antigravity_target_project_id,
                project_name=resolved_ctx.project_name or eff_cfg.target_repo_path.name,
                repo_path=str(eff_cfg.target_repo_path),
                settings_override=eff_cfg,
            )
            return rec.model_dump()

        return await run_in_threadpool(_create_sync)

    @router.post("/api/runs/auto")
    def create_auto_run_api(request: Request, payload: AutoRunRequest):
        cur_runner = ctx.runner
        clean_title = payload.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="任务标题不能为空")

        eff_cfg, resolved_ctx, is_default = ctx.resolve_request_scope(request)
        bug = BugInput(
            source="manual",
            title=clean_title,
            description=payload.description.strip(),
        )
        opts, _, _ = ctx.build_run_options(
            eff_cfg,
            execution_mode="client",
            model="",
            commit_branch=payload.commit_branch,
            submit_mr=payload.submit_mr,
            run_typecheck=payload.run_typecheck,
            run_unit_test=payload.run_unit_test,
            post_jira_comment=False,
            keep_worktree=False,
            auto_claim=False,
            confirm_plan=False,
        )
        if payload.model_label.strip():
            opts.model_label = payload.model_label.strip()
        try:
            initial_stages = payload.stages if payload.stages else None
            rec = _persist_zero_key_task(
                eff_cfg,
                cur_runner,
                bug,
                opts,
                project_id=eff_cfg.antigravity_target_project_id,
                project_name=resolved_ctx.project_name or eff_cfg.target_repo_path.name,
                repo_path=str(eff_cfg.target_repo_path),
                template_key=ctx.template_key_for_scope(eff_cfg, is_default),
                template_id=AUTO_TEMPLATE_ID,
                initial_stages=initial_stages,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if initial_stages:
            rec = cur_runner.update_run_progress(
                rec.run_id,
                run_status="running",
                message=f"已根据对话任务自动生成 {len(rec.stages)} 个流程节点",
                level="info",
            ) or rec
        return rec.model_dump()

    @router.get("/api/runs/ready")
    def list_ready_runs(request: Request, model_source: str | None = None, include_manual: bool = False):
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        raw_ctx = request.headers.get("x-bugfix-context")
        qp_pid = (request.query_params.get("project_id") or "").strip()
        qp_repo = (request.query_params.get("repo_path") or "").strip()
        if raw_ctx or qp_pid or qp_repo:
            eff_cfg, _, _ = ctx.resolve_request_scope(request)
            ready_runs = cur_runner.list_claimable_ready_runs(
                model_source=model_source,
                require_auto_claim=not include_manual,
                project_id=eff_cfg.antigravity_target_project_id,
                repo_path=eff_cfg.target_repo_path,
                default_project_id=base_cfg.antigravity_target_project_id,
                default_repo_path=base_cfg.target_repo_path,
            )
        else:
            ready_runs = cur_runner.list_claimable_ready_runs(
                model_source=model_source,
                require_auto_claim=not include_manual,
            )
        return {"runs": [r.model_dump() for r in ready_runs]}

    @router.post("/api/runs/claim")
    def claim_ready_run(request: Request, payload: ClaimRunRequest | None = None):
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        req = payload or ClaimRunRequest()
        raw_ctx = request.headers.get("x-bugfix-context")
        if raw_ctx or req.project_id.strip() or req.repo_path.strip():
            eff_cfg, _, _ = ctx.resolve_request_scope(
                request,
                explicit_project_id=req.project_id,
                explicit_repo_path=req.repo_path,
            )
            rec = cur_runner.claim_next_ready_run(
                model_source=req.model_source or None,
                model_label=req.model_label,
                run_id=req.run_id or None,
                require_auto_claim=req.require_auto_claim,
                project_id=eff_cfg.antigravity_target_project_id,
                repo_path=eff_cfg.target_repo_path,
                default_project_id=base_cfg.antigravity_target_project_id,
                default_repo_path=base_cfg.target_repo_path,
            )
        else:
            rec = cur_runner.claim_next_ready_run(
                model_source=req.model_source or None,
                model_label=req.model_label,
                run_id=req.run_id or None,
                require_auto_claim=req.require_auto_claim,
            )
        if not rec:
            return {"claimed": False, "run": None}
        return {"claimed": True, "run": rec.model_dump()}

    @router.get("/api/runs")
    def list_runs(request: Request, limit: int = 30, summary: bool = False):
        base_cfg = ctx.base_settings
        cur_runner = ctx.runner
        eff_cfg, _resolved_ctx, _is_default = ctx.resolve_request_scope(request)
        raw_runs = cur_runner.list_runs(
            limit=limit,
            project_id=eff_cfg.antigravity_target_project_id,
            repo_path=eff_cfg.target_repo_path,
            default_project_id=base_cfg.antigravity_target_project_id,
            default_repo_path=base_cfg.target_repo_path,
        )
        runs = [ctx.maybe_reconcile_run(r) for r in raw_runs]
        if not summary:
            return {"runs": [r.model_dump() for r in runs]}
        return {
            "runs": [
                {
                    "run_id": r.run_id,
                    "project_id": r.project_id,
                    "project_name": r.project_name,
                    "repo_path": r.repo_path,
                    "template_id": r.template_id,
                    "template_name": r.template_name,
                    "status": r.status,
                    "current_node": r.current_node,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                    "antigravity_conversation_id": r.antigravity_conversation_id,
                    "bug": {
                        "issue_key": r.bug.issue_key,
                        "title": r.bug.title,
                    },
                    "options": {
                        "model_source": r.options.model_source,
                        "model_label": r.options.model_label,
                        "model": r.options.model,
                        "auto_claim": r.options.auto_claim,
                    },
                    "changed_files": list(r.changed_files),
                    "has_pending_decision": bool(r.pending_decision and r.pending_decision.status == "pending"),
                    "stages": [
                        {"key": s.key, "label": s.label, "status": s.status}
                        for s in r.stages
                        if s.status in ("running", "retrying", "waiting")
                    ],
                }
                for r in runs
            ]
        }

    @router.post("/api/runs/{run_id}/dispatch")
    def dispatch_existing_run(run_id: str, payload: DispatchRequest | None = None):
        cur_runner = ctx.runner
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")

        run_cfg, run_ctx, _ = ctx.resolve_run_settings(rec)
        ag_client = ctx.make_ag_client()
        if not ag_client.is_available:
            raise HTTPException(status_code=503, detail="当前未检测到 Antigravity 本地会话环境变量")

        chosen_model = payload.model.strip() if payload and payload.model.strip() else rec.options.model or run_cfg.antigravity_model
        if payload and payload.commit_branch.strip():
            rec.options.commit_branch = payload.commit_branch.strip()
        elif not rec.options.commit_branch.strip():
            rec.options.commit_branch = run_cfg.target_commit_branch
        proj_name = run_ctx.project_name or run_cfg.target_repo_path.name
        rebuild_run_prompt(rec, run_cfg, proj_name)
        try:
            updated = _dispatch_to_antigravity(
                cur_runner,
                ag_client,
                rec,
                model=chosen_model,
                project_id=run_cfg.antigravity_target_project_id or None,
                target_repo_name=proj_name,
            )
        except AntigravityClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return updated.model_dump()

    @router.post("/api/runs/{run_id}/queue-claim")
    def queue_run_for_claim(run_id: str):
        rec = ctx.runner.mark_run_auto_claim(run_id, enabled=True)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @router.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        rec = ctx.runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        rec = ctx.maybe_reconcile_run(rec)
        return rec.model_dump()

    @router.post("/api/runs/{run_id}/decision")
    def submit_run_decision(run_id: str, payload: DecisionSubmitRequest):
        cur_runner = ctx.runner
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        if rec.status != "waiting_input":
            raise HTTPException(status_code=409, detail=f"当前任务状态为 {rec.status}，暂无需提交方向选择")
        opt_id = payload.option_id.strip()
        note = payload.user_note.strip()
        if not opt_id and not note:
            raise HTTPException(status_code=400, detail="请选择一个修改方向或填写补充要求")
        if opt_id and opt_id != "custom" and rec.pending_decision and rec.pending_decision.options:
            valid_ids = {o.id for o in rec.pending_decision.options}
            if opt_id not in valid_ids:
                raise HTTPException(status_code=400, detail=f"无效的方案选项: {opt_id}")
        run_cfg, _, _ = ctx.resolve_run_settings(rec)
        try:
            updated = cur_runner.resume_run_background(
                run_id,
                option_id=opt_id,
                user_note=note,
                settings_override=run_cfg,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return updated.model_dump()

    @router.post("/api/runs/{run_id}/progress")
    def update_run_progress_api(run_id: str, payload: ProgressUpdateRequest):
        vr = VerifyResult.model_validate(payload.verify_result) if payload.verify_result else None
        dr = DeliverResult.model_validate(payload.deliver_result) if payload.deliver_result else None
        rec = ctx.runner.update_run_progress(
            run_id,
            stage_key=payload.stage_key,
            stage_status=payload.stage_status,
            stage_label=payload.stage_label,
            stage_description=payload.stage_description,
            message=payload.message,
            level=payload.level,
            run_status=payload.run_status,
            changed_files=payload.changed_files,
            diff_text=payload.diff_text,
            verify_result=vr,
            deliver_result=dr,
            report_markdown=payload.report_markdown,
            error=payload.error,
            model_source=payload.model_source,
            model_label=payload.model_label,
            output_log=payload.output_log,
        )
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @router.put("/api/runs/{run_id}/stages")
    def set_run_stages_api(run_id: str, payload: StagesSetRequest):
        cur_runner = ctx.runner
        try:
            rec = cur_runner.set_run_stages(
                run_id,
                payload.stages,
                message=payload.message,
                run_status=payload.run_status,
                model_source=payload.model_source,
                model_label=payload.model_label,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")

        def _refresh_prompt(r: RunRecord) -> RunRecord:
            run_cfg, run_ctx, _ = ctx.resolve_run_settings(r)
            rebuild_run_prompt(r, run_cfg, run_ctx.project_name)
            return r

        updated = cur_runner.mutate_run(run_id, _refresh_prompt) or rec
        return updated.model_dump()

    @router.delete("/api/runs/{run_id}")
    def delete_run(run_id: str):
        if not ctx.runner.delete_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True, "run_id": run_id}

    @router.get("/api/runs/{run_id}/attachments/{filename}")
    def get_attachment(run_id: str, filename: str):
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")
        att_root = (ctx.runner.runs_dir / run_id / "attachments").resolve()
        target = (att_root / filename).resolve()
        try:
            target.relative_to(att_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid attachment path") from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Attachment not found")
        return FileResponse(target)

    @router.get("/api/runs/{run_id}/events")
    async def stream_run_events(run_id: str):
        cur_runner = ctx.runner
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return StreamingResponse(
            cur_runner.subscribe_events(run_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router
