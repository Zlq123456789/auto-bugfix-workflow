"""Workflow template catalog, impact analysis, and legacy template routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from bugfix_workflow.models import StageProgress
from bugfix_workflow.template_analyzer import analyze_template_impact
from bugfix_workflow.web.context import WebAppContext
from bugfix_workflow.web.schemas import (
    TemplateCreateRequest,
    TemplateImpactRequest,
    TemplateUpdateRequest,
    WorkflowTemplateRequest,
)


def build_templates_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/workflow-templates")
    def list_workflow_templates_api(request: Request):
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        templates, default_id = ctx.runner.list_workflow_templates(project_key=tpl_key)
        return {
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @router.post("/api/workflow-templates")
    def create_workflow_template_api(request: Request, payload: TemplateCreateRequest):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        stages = payload.stages
        if payload.run_id:
            rec = cur_runner.get_run(payload.run_id)
            if not rec:
                raise HTTPException(status_code=404, detail="Run not found")
            stages = rec.stages
            run_cfg, _, run_is_default = ctx.resolve_run_settings(rec)
            tpl_key = ctx.template_key_for_scope(run_cfg, run_is_default)
        try:
            created = cur_runner.create_workflow_template(
                name=payload.name,
                description=payload.description,
                stages=stages,
                base_template_id=payload.base_template_id,
                set_default=payload.set_default,
                project_key=tpl_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": created.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @router.put("/api/workflow-templates/{template_id}")
    def update_workflow_template_api(request: Request, template_id: str, payload: TemplateUpdateRequest):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        try:
            updated = cur_runner.update_workflow_template(
                template_id,
                name=payload.name,
                description=payload.description,
                stages=payload.stages,
                set_default=payload.set_default,
                project_key=tpl_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": updated.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @router.delete("/api/workflow-templates/{template_id}")
    def delete_workflow_template_by_id_api(request: Request, template_id: str):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        try:
            default_id = cur_runner.delete_workflow_template_by_id(template_id, project_key=tpl_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "deleted": True,
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @router.post("/api/workflow-templates/{template_id}/default")
    def set_default_workflow_template_api(request: Request, template_id: str):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        try:
            tpl = cur_runner.set_default_workflow_template(template_id, project_key=tpl_key)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        templates, default_id = cur_runner.list_workflow_templates(project_key=tpl_key)
        return {
            "template": tpl.model_dump(),
            "templates": [t.model_dump() for t in templates],
            "default_template_id": default_id,
        }

    @router.post("/api/workflow-templates/{template_id}/analyze-impact")
    def analyze_workflow_template_impact_api(request: Request, template_id: str, payload: TemplateImpactRequest):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        if payload.stages is not None:
            target_stages = payload.stages
        else:
            tpl = cur_runner.get_workflow_template(template_id, project_key=tpl_key)
            if tpl is None:
                raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
            target_stages = tpl.stages
        report = analyze_template_impact(target_stages, payload.removed_stages)
        return report.model_dump()

    @router.get("/api/workflow-template")
    def get_workflow_template(request: Request):
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        stages = ctx.runner.load_workflow_template(project_key=ctx.template_key_for_scope(eff_cfg, is_default))
        return {"stages": [s.model_dump() for s in stages]}

    @router.post("/api/workflow-template")
    def save_workflow_template(request: Request, payload: WorkflowTemplateRequest):
        cur_runner = ctx.runner
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        stages_to_save: list[StageProgress] | None = payload.stages
        tpl_key = ctx.template_key_for_scope(eff_cfg, is_default)
        if payload.run_id:
            rec = cur_runner.get_run(payload.run_id)
            if not rec:
                raise HTTPException(status_code=404, detail="Run not found")
            stages_to_save = rec.stages
            run_cfg, _, run_is_default = ctx.resolve_run_settings(rec)
            tpl_key = ctx.template_key_for_scope(run_cfg, run_is_default)
        if not stages_to_save:
            raise HTTPException(status_code=400, detail="请提供 run_id 或 stages 列表")
        saved = cur_runner.save_workflow_template(stages_to_save, project_key=tpl_key)
        return {"saved": True, "stages": [s.model_dump() for s in saved]}

    @router.delete("/api/workflow-template")
    def delete_workflow_template(request: Request):
        eff_cfg, _, is_default = ctx.resolve_request_scope(request)
        stages = ctx.runner.reset_workflow_template(project_key=ctx.template_key_for_scope(eff_cfg, is_default))
        return {"reset": True, "stages": [s.model_dump() for s in stages]}

    return router
