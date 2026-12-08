"""Per-project workflow template catalog persistence and CRUD helpers."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from bugfix_workflow.models import (
    AUTO_TEMPLATE_ID,
    StageProgress,
    WorkflowTemplate,
    blank_pipeline_stages,
    default_pipeline_stages,
    get_builtin_templates,
    utc_now_iso,
)


class TemplateCatalogMixin:
    """Workflow template catalog operations for WorkflowRunner."""

    def _template_path(self, project_key: str = "") -> Path:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "_", (project_key or "").strip()).strip("_")
        if clean and clean != "default":
            return self.runs_dir.resolve() / "templates" / f"{clean}.json"
        return self.runs_dir.resolve() / "workflow_template.json"

    def _catalog_path(self, project_key: str = "") -> Path:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "_", (project_key or "").strip()).strip("_")
        if clean and clean != "default":
            return self.runs_dir.resolve() / "templates" / f"{clean}_catalog.json"
        return self.runs_dir.resolve() / "workflow_templates.json"

    @staticmethod
    def _sanitize_stages(stages: list[StageProgress]) -> list[StageProgress]:
        cleaned: list[StageProgress] = []
        for st in stages:
            cleaned.append(
                StageProgress(
                    key=st.key,
                    label=st.label,
                    status="pending" if st.enabled else "skipped",
                    detail="",
                    started_at="",
                    finished_at="",
                    description=st.description,
                    instruction=st.instruction,
                    action_type=st.action_type,
                    trigger_mode=st.trigger_mode,
                    params=dict(st.params),
                    enabled=st.enabled,
                    is_custom=st.is_custom,
                    output_log="",
                )
            )
        return cleaned

    def _load_catalog(self, project_key: str = "") -> tuple[str, list[WorkflowTemplate]]:
        """Load per-project custom templates catalog, migrating legacy single template if present."""
        cat_path = self._catalog_path(project_key)
        default_id = "builtin_bugfix"
        customs: list[WorkflowTemplate] = []
        loaded = False

        if cat_path.is_file():
            try:
                raw = json.loads(cat_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = True
                    default_id = str(raw.get("default_template_id") or "builtin_bugfix").strip() or "builtin_bugfix"
                    for item in raw.get("templates") or []:
                        if not isinstance(item, dict):
                            continue
                        try:
                            tpl = WorkflowTemplate.model_validate({**item, "is_builtin": False})
                            tpl.stages = self._sanitize_stages(tpl.stages)
                            customs.append(tpl)
                        except Exception:  # noqa: BLE001
                            continue
            except Exception:  # noqa: BLE001
                loaded = False

        if not loaded:
            legacy_path = self._template_path(project_key)
            if legacy_path.is_file():
                try:
                    raw_legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
                    if isinstance(raw_legacy, list) and raw_legacy:
                        stages = self._sanitize_stages([StageProgress.model_validate(item) for item in raw_legacy])
                        now = utc_now_iso()
                        customs.append(
                            WorkflowTemplate(
                                id="custom_default",
                                name="自定义默认流程",
                                description="从历史默认流程配置迁移的模板",
                                is_builtin=False,
                                is_default=True,
                                created_at=now,
                                updated_at=now,
                                stages=stages,
                            )
                        )
                        default_id = "custom_default"
                except Exception:  # noqa: BLE001
                    pass

        builtins = {t.id for t in get_builtin_templates()}
        custom_ids = {t.id for t in customs}
        if default_id not in builtins and default_id not in custom_ids:
            default_id = "builtin_bugfix"
        return default_id, customs

    def _save_catalog(self, default_id: str, customs: list[WorkflowTemplate], project_key: str = "") -> None:
        cat_path = self._catalog_path(project_key)
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "default_template_id": default_id,
            "templates": [
                {
                    **t.model_dump(),
                    "is_builtin": False,
                    "is_default": t.id == default_id,
                    "stages": [s.model_dump() for s in self._sanitize_stages(t.stages)],
                }
                for t in customs
            ],
        }
        self._atomic_write_text(cat_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def list_workflow_templates(self, project_key: str = "") -> tuple[list[WorkflowTemplate], str]:
        """Return (all_templates_including_builtins, default_template_id) for the project."""
        with self._lock:
            default_id, customs = self._load_catalog(project_key)
        all_tpls: list[WorkflowTemplate] = []
        for bt in get_builtin_templates():
            bt.is_default = bt.id == default_id
            all_tpls.append(bt)
        for ct in customs:
            ct.is_default = ct.id == default_id
            all_tpls.append(ct)
        return all_tpls, default_id

    def get_workflow_template(self, template_id: str, project_key: str = "") -> WorkflowTemplate | None:
        all_tpls, _ = self.list_workflow_templates(project_key=project_key)
        clean_id = (template_id or "").strip()
        return next((t for t in all_tpls if t.id == clean_id), None)

    def create_workflow_template(
        self,
        *,
        name: str,
        description: str = "",
        stages: list[StageProgress] | None = None,
        base_template_id: str = "",
        set_default: bool = False,
        project_key: str = "",
    ) -> WorkflowTemplate:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("模板名称不能为空")
        with self._lock:
            default_id, customs = self._load_catalog(project_key)
            base_id = (base_template_id or "").strip()
            if stages is not None and len(stages) > 0:
                resolved_stages = self._sanitize_stages(stages)
            elif base_id in ("blank", AUTO_TEMPLATE_ID):
                resolved_stages = blank_pipeline_stages()
            elif base_id:
                base_tpl = self.get_workflow_template(base_id, project_key=project_key)
                if not base_tpl:
                    raise ValueError(f"未找到基准模板: {base_id}")
                resolved_stages = self._sanitize_stages(base_tpl.stages)
            else:
                resolved_stages = blank_pipeline_stages()

            existing_ids = {t.id for t in customs} | {t.id for t in get_builtin_templates()}
            tpl_id = f"tpl_{uuid.uuid4().hex[:8]}"
            while tpl_id in existing_ids:
                tpl_id = f"tpl_{uuid.uuid4().hex[:8]}"
            now = utc_now_iso()
            new_tpl = WorkflowTemplate(
                id=tpl_id,
                name=clean_name,
                description=(description or "").strip(),
                is_builtin=False,
                is_default=bool(set_default),
                created_at=now,
                updated_at=now,
                stages=resolved_stages,
            )
            customs.append(new_tpl)
            next_default = tpl_id if set_default else default_id
            self._save_catalog(next_default, customs, project_key=project_key)
            new_tpl.is_default = new_tpl.id == next_default
            return new_tpl

    def update_workflow_template(
        self,
        template_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        stages: list[StageProgress] | None = None,
        set_default: bool | None = None,
        project_key: str = "",
    ) -> WorkflowTemplate:
        clean_id = (template_id or "").strip()
        if any(bt.id == clean_id for bt in get_builtin_templates()):
            raise ValueError("内置预设模板不可直接修改，请使用「另存为新模板」")
        with self._lock:
            default_id, customs = self._load_catalog(project_key)
            target = next((t for t in customs if t.id == clean_id), None)
            if target is None:
                raise KeyError(f"模板不存在: {clean_id}")
            if name is not None:
                clean_name = name.strip()
                if not clean_name:
                    raise ValueError("模板名称不能为空")
                target.name = clean_name
            if description is not None:
                target.description = description.strip()
            if stages is not None:
                if not stages:
                    raise ValueError("模板至少需要保留 1 个节点")
                target.stages = self._sanitize_stages(stages)
            target.updated_at = utc_now_iso()
            next_default = clean_id if set_default else default_id
            self._save_catalog(next_default, customs, project_key=project_key)
            target.is_default = target.id == next_default
            return target

    def delete_workflow_template_by_id(self, template_id: str, project_key: str = "") -> str:
        clean_id = (template_id or "").strip()
        if any(bt.id == clean_id for bt in get_builtin_templates()):
            raise ValueError("内置预设模板不可删除")
        with self._lock:
            default_id, customs = self._load_catalog(project_key)
            remaining = [t for t in customs if t.id != clean_id]
            if len(remaining) == len(customs):
                raise KeyError(f"模板不存在: {clean_id}")
            next_default = "builtin_bugfix" if default_id == clean_id else default_id
            if clean_id == "custom_default":
                self._template_path(project_key).unlink(missing_ok=True)
            self._save_catalog(next_default, remaining, project_key=project_key)
            return next_default

    def set_default_workflow_template(self, template_id: str, project_key: str = "") -> WorkflowTemplate:
        clean_id = (template_id or "").strip()
        with self._lock:
            _, customs = self._load_catalog(project_key)
            tpl = self.get_workflow_template(clean_id, project_key=project_key)
            if tpl is None:
                raise KeyError(f"模板不存在: {clean_id}")
            self._save_catalog(clean_id, customs, project_key=project_key)
            tpl.is_default = True
            return tpl

    def load_workflow_template(self, project_key: str = "", template_id: str = "") -> list[StageProgress]:
        """Load saved workflow node template (or specific template_id), falling back to built-in default."""
        with self._lock:
            default_id, _ = self._load_catalog(project_key)
            target_id = (template_id or "").strip() or default_id
            tpl = self.get_workflow_template(target_id, project_key=project_key)
            if tpl is not None:
                return self._sanitize_stages(tpl.stages)
            if template_id:
                raise KeyError(f"模板不存在: {template_id}")
        return default_pipeline_stages()

    def save_workflow_template(self, stages: list[StageProgress], project_key: str = "") -> list[StageProgress]:
        """Persist sanitized workflow nodes as default custom template for future runs."""
        cleaned = self._sanitize_stages(stages)
        with self._lock:
            tpl_path = self._template_path(project_key)
            tpl_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = tpl_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps([s.model_dump() for s in cleaned], ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(tpl_path)

            _, customs = self._load_catalog(project_key)
            now = utc_now_iso()
            existing = next((t for t in customs if t.id == "custom_default"), None)
            if existing is not None:
                existing.stages = cleaned
                existing.updated_at = now
            else:
                customs.insert(
                    0,
                    WorkflowTemplate(
                        id="custom_default",
                        name="自定义默认流程",
                        description="由任务流程图保存为的默认模板",
                        is_builtin=False,
                        is_default=True,
                        created_at=now,
                        updated_at=now,
                        stages=cleaned,
                    ),
                )
            self._save_catalog("custom_default", customs, project_key=project_key)
        return cleaned

    def reset_workflow_template(self, project_key: str = "") -> list[StageProgress]:
        """Remove custom default workflow template and restore built-in Bugfix preset as default."""
        with self._lock:
            tpl_path = self._template_path(project_key)
            tpl_path.unlink(missing_ok=True)
            _, customs = self._load_catalog(project_key)
            remaining = [t for t in customs if t.id != "custom_default"]
            self._save_catalog("builtin_bugfix", remaining, project_key=project_key)
        return default_pipeline_stages()
