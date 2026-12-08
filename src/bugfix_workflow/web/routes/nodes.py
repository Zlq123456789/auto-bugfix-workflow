"""Run-scoped workflow node editing and single-node execution routes."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException

from bugfix_workflow.models import RunRecord, StageProgress, WorkflowEvent, utc_now_iso
from bugfix_workflow.node_executor import run_node_chain
from bugfix_workflow.web.context import WebAppContext
from bugfix_workflow.web.prompt_builder import derive_node_description, rebuild_run_prompt
from bugfix_workflow.web.schemas import NodeCreateRequest, NodeExecuteRequest, NodeUpdateRequest


def build_nodes_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/runs/{run_id}/nodes")
    def add_custom_node(run_id: str, payload: NodeCreateRequest):
        cur_runner = ctx.runner
        clean_label = payload.label.strip()
        if not clean_label:
            raise HTTPException(status_code=400, detail="节点名称不能为空")

        created_key = ""

        def _apply(rec: RunRecord) -> RunRecord:
            nonlocal created_key
            run_cfg, run_ctx, _ = ctx.resolve_run_settings(rec)
            existing_keys = {s.key for s in rec.stages}
            key = f"custom_{uuid.uuid4().hex[:6]}"
            while key in existing_keys:
                key = f"custom_{uuid.uuid4().hex[:6]}"
            created_key = key

            desc = payload.description.strip() or derive_node_description(
                payload.action_type,
                payload.params,
                payload.instruction,
                rec,
                run_cfg,
            )
            new_stage = StageProgress(
                key=key,
                label=clean_label,
                status="pending" if payload.enabled else "skipped",
                detail=f"已添加节点：{clean_label}",
                description=desc,
                instruction=payload.instruction.strip(),
                action_type=payload.action_type,
                trigger_mode=payload.trigger_mode,
                params=dict(payload.params),
                enabled=payload.enabled,
                is_custom=True,
            )

            insert_idx = len(rec.stages)
            for idx, st in enumerate(rec.stages):
                if st.key == payload.after_key:
                    insert_idx = idx + 1
                    break
            rec.stages.insert(insert_idx, new_stage)
            rec.updated_at = utc_now_iso()
            trigger_note = " · 手动触发" if payload.trigger_mode == "manual" else ""
            rec.events.append(
                WorkflowEvent(
                    node=key,
                    level="info",
                    message=f"新增自定义节点「{clean_label}」({payload.action_type}{trigger_note})",
                )
            )
            rebuild_run_prompt(rec, run_cfg, run_ctx.project_name)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"created_key": created_key, "run": rec.model_dump()}

    @router.patch("/api/runs/{run_id}/nodes/{node_key}")
    def update_node_config(run_id: str, node_key: str, payload: NodeUpdateRequest):
        cur_runner = ctx.runner

        def _apply(rec: RunRecord) -> RunRecord:
            run_cfg, run_ctx, _ = ctx.resolve_run_settings(rec)
            target = next((s for s in rec.stages if s.key == node_key), None)
            if not target:
                raise HTTPException(status_code=404, detail="Node not found")

            if payload.label is not None and payload.label.strip():
                target.label = payload.label.strip()
            if payload.description is not None:
                target.description = payload.description.strip()
            if payload.instruction is not None:
                target.instruction = payload.instruction.strip()
            if payload.action_type is not None:
                target.action_type = payload.action_type
            if payload.trigger_mode is not None:
                target.trigger_mode = payload.trigger_mode
            if payload.params is not None:
                target.params = dict(payload.params)
            if payload.enabled is not None:
                target.enabled = payload.enabled
                if not payload.enabled and target.status == "pending":
                    target.status = "skipped"
                elif payload.enabled and target.status == "skipped":
                    target.status = "pending"
            if payload.status is not None:
                target.status = payload.status
            if payload.detail is not None:
                target.detail = payload.detail

            if target.is_custom and payload.description is None:
                target.description = derive_node_description(
                    target.action_type,
                    target.params,
                    target.instruction,
                    rec,
                    run_cfg,
                    fallback=target.description,
                )

            rec.updated_at = utc_now_iso()
            rec.events.append(WorkflowEvent(node=node_key, level="info", message=f"已更新节点「{target.label}」配置"))
            rebuild_run_prompt(rec, run_cfg, run_ctx.project_name)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @router.delete("/api/runs/{run_id}/nodes/{node_key}")
    def delete_custom_node(run_id: str, node_key: str):
        cur_runner = ctx.runner

        def _apply(rec: RunRecord) -> RunRecord:
            run_cfg, run_ctx, _ = ctx.resolve_run_settings(rec)
            target = next((s for s in rec.stages if s.key == node_key), None)
            if not target:
                raise HTTPException(status_code=404, detail="Node not found")
            if not target.is_custom:
                raise HTTPException(status_code=400, detail="内置流程节点不支持删除，可取消启用以跳过")

            rec.stages = [s for s in rec.stages if s.key != node_key]
            rec.updated_at = utc_now_iso()
            rec.events.append(WorkflowEvent(node=node_key, level="info", message=f"已删除自定义节点「{target.label}」"))
            rebuild_run_prompt(rec, run_cfg, run_ctx.project_name)
            return rec

        rec = cur_runner.mutate_run(run_id, _apply)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        return rec.model_dump()

    @router.post("/api/runs/{run_id}/nodes/{node_key}/execute")
    def execute_single_node(run_id: str, node_key: str, payload: NodeExecuteRequest | None = None):
        cur_runner = ctx.runner
        rec = cur_runner.get_run(run_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Run not found")
        run_cfg, _, _ = ctx.resolve_run_settings(rec)
        req = payload or NodeExecuteRequest()
        try:
            updated = run_node_chain(
                run_cfg,
                cur_runner,
                run_id,
                node_key,
                continue_after=req.continue_after,
                execution_mode=req.execution_mode,
                model=req.model,
                make_ag_client=ctx.make_ag_client,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return updated.model_dump()

    return router
