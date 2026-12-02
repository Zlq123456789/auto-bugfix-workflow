"""Run persistence, stage progress updates, background execution, and SSE broadcasting."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import AsyncIterator, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from bugfix_workflow.config import Settings
from bugfix_workflow.graph import (
    WorkflowDependencies,
    WorkflowState,
    create_workflow_checkpointer,
    resume_workflow,
    run_workflow,
)
from bugfix_workflow.project_context import ids_match_project
from bugfix_workflow.models import (
    DEFAULT_STAGE_META,
    PIPELINE_STAGES,
    BugInput,
    DeliverResult,
    RunOptions,
    RunRecord,
    StageProgress,
    VerifyResult,
    WorkflowEvent,
    WorkflowTemplate,
    blank_pipeline_stages,
    default_pipeline_stages,
    get_builtin_templates,
    utc_now_iso,
)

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


def _normalize_record(record: RunRecord, run_folder: Path) -> RunRecord:
    """Normalize older persisted records while preserving custom nodes & edited rules."""
    if not record.stages:
        record.stages = default_pipeline_stages()
    else:
        for st in record.stages:
            meta = DEFAULT_STAGE_META.get(st.key)
            if meta:
                if not st.description:
                    st.description = meta.get("description", "")
                if not st.instruction:
                    st.instruction = meta.get("instruction", "")

    if record.current_node == "ready_for_antigravity" and record.status == "completed":
        record.status = "ready"
        record.current_node = "intake"
        for st in record.stages:
            if st.key == "intake":
                st.status = "done"
                st.detail = st.detail or "单据与截图已拉取"
            elif st.key == "rules":
                st.status = "waiting"
                st.detail = st.detail or "等待 Antigravity 开始执行"
            else:
                st.status = "pending"

    if not record.attachments:
        att_dir = run_folder / "attachments"
        if att_dir.is_dir():
            record.attachments = sorted(p.name for p in att_dir.iterdir() if p.is_file())
    return record


def _apply_stage_update(
    stages: list[StageProgress],
    stage_key: str,
    stage_status: str,
    detail: str = "",
    output_log: str | None = None,
) -> list[StageProgress]:
    now = utc_now_iso()
    builtin_keys = {k for k, _ in PIPELINE_STAGES}
    target_idx = next((idx for idx, s in enumerate(stages) if s.key == stage_key), -1)
    is_target_builtin = stage_key in builtin_keys

    updated: list[StageProgress] = []
    for idx, st in enumerate(stages):
        st_copy = st.model_copy()
        if st_copy.key == stage_key:
            st_copy.status = stage_status  # type: ignore[assignment]
            if detail:
                st_copy.detail = detail
            if output_log is not None:
                st_copy.output_log = output_log
            if stage_status in ("running", "retrying"):
                if not st_copy.started_at:
                    st_copy.started_at = now
                st_copy.finished_at = ""
            elif stage_status in ("done", "failed", "skipped"):
                if not st_copy.started_at:
                    st_copy.started_at = now
                st_copy.finished_at = now
            elif stage_status in ("pending", "waiting"):
                st_copy.finished_at = ""
        elif (
            is_target_builtin
            and target_idx >= 0
            and idx < target_idx
            and not st_copy.is_custom
            and st_copy.enabled
            and st_copy.status in ("pending", "waiting", "running", "retrying")
        ):
            st_copy.status = "done"
            if not st_copy.finished_at:
                st_copy.finished_at = now
        updated.append(st_copy)
    return updated


class WorkflowRunner:
    """Manages workflow runs on disk and streams live events to subscribers."""

    def __init__(self, settings: Settings, deps_factory: Callable[[], WorkflowDependencies] | None = None) -> None:
        self.settings = settings
        self.runs_dir = settings.runs_dir
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._deps_factory = deps_factory
        self._checkpointer = create_workflow_checkpointer()
        self._lock = threading.RLock()
        self._thread_locks = threading.local()
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[WorkflowEvent | None]]]] = {}

    def _run_folder(self, run_id: str) -> Path:
        root = self.runs_dir.resolve()
        folder = (root / run_id).resolve()
        try:
            folder.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Invalid run_id: {run_id}") from exc
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _atomic_write_text(self, target: Path, content: str) -> None:
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}.tmp")
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(target)

    @contextlib.contextmanager
    def _file_lock(self, lock_path: Path) -> Iterator[None]:
        """Acquire a re-entrant (per-thread) advisory cross-process file lock."""
        if fcntl is None:
            yield
            return
        held: set[Path] | None = getattr(self._thread_locks, "held", None)
        if held is None:
            held = set()
            self._thread_locks.held = held
        resolved = lock_path.resolve()
        if resolved in held:
            yield
            return
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with resolved.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            held.add(resolved)
            try:
                yield
            finally:
                held.discard(resolved)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def update_settings(self, settings: Settings) -> None:
        """Update active settings in-place without dropping SSE subscribers or checkpointer state."""
        with self._lock:
            self.settings = settings
            self.runs_dir = settings.runs_dir
            self.runs_dir.mkdir(parents=True, exist_ok=True)

    def _write_record_files(self, folder: Path, record: RunRecord) -> None:
        self._atomic_write_text(folder / "state.json", record.model_dump_json(indent=2))
        diff_path = folder / "patch.diff"
        if record.diff_text:
            self._atomic_write_text(diff_path, record.diff_text)
        elif diff_path.is_file():
            diff_path.unlink(missing_ok=True)
        if record.report_markdown:
            self._atomic_write_text(folder / "report.md", record.report_markdown)

    def mutate_run(
        self,
        run_id: str,
        mutator: Callable[[RunRecord], RunRecord | None],
    ) -> RunRecord | None:
        """Atomically load, mutate, and persist a RunRecord under thread and file locks."""
        with self._lock:
            folder = self._run_folder(run_id)
            with self._file_lock(folder / ".state.lock"):
                rec = self.get_run(run_id)
                if not rec:
                    return None
                updated = mutator(rec)
                if updated is None:
                    return rec
                self._write_record_files(folder, updated)
                return updated

    def save_record(self, record: RunRecord) -> None:
        """Persist state.json, patch.diff, and report.md atomically for a run."""
        with self._lock:
            folder = self._run_folder(record.run_id)
            with self._file_lock(folder / ".state.lock"):
                self._write_record_files(folder, record)

    def get_run(self, run_id: str) -> RunRecord | None:
        root = self.runs_dir.resolve()
        folder = (root / run_id).resolve()
        try:
            folder.relative_to(root)
        except ValueError:
            return None
        state_file = folder / "state.json"
        if not state_file.is_file():
            return None
        rec = RunRecord.model_validate_json(state_file.read_text(encoding="utf-8"))
        return _normalize_record(rec, folder)

    def list_runs(
        self,
        limit: int = 30,
        *,
        project_id: str = "",
        repo_path: str | Path | None = None,
        default_project_id: str = "",
        default_repo_path: str | Path | None = None,
    ) -> list[RunRecord]:
        if not self.runs_dir.exists():
            return []
        eff_default_id = default_project_id or self.settings.antigravity_target_project_id
        eff_default_repo = default_repo_path if default_repo_path is not None else self.settings.target_repo_path
        has_filter = bool((project_id or "").strip() or str(repo_path or "").strip())
        candidates: list[tuple[str, Path, dict[str, object]]] = []
        for state_file in self.runs_dir.glob("*/state.json"):
            try:
                raw = json.loads(state_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                if has_filter and not ids_match_project(
                    str(raw.get("project_id") or ""),
                    str(raw.get("repo_path") or ""),
                    project_id=project_id,
                    repo_path=repo_path,
                    default_project_id=eff_default_id,
                    default_repo_path=eff_default_repo,
                ):
                    continue
                candidates.append((str(raw.get("created_at") or ""), state_file.parent, raw))
            except Exception:  # noqa: BLE001
                continue
        candidates.sort(key=lambda item: item[0], reverse=True)
        records: list[RunRecord] = []
        for _ts, folder, raw in candidates:
            if len(records) >= limit:
                break
            try:
                rec = RunRecord.model_validate(raw)
                records.append(_normalize_record(rec, folder))
            except Exception:  # noqa: BLE001
                continue
        return records

    def delete_run(self, run_id: str) -> bool:
        """Delete a persisted run folder safely."""
        root = self.runs_dir.resolve()
        folder = (root / run_id).resolve()
        if folder == root:
            return False
        try:
            folder.relative_to(root)
        except ValueError:
            return False
        if not folder.exists():
            return False
        shutil.rmtree(folder)
        return True

    def _publish(self, run_id: str, event: WorkflowEvent | None) -> None:
        with self._lock:
            subs = list(self._subscribers.get(run_id, []))
        for loop, queue in subs:
            loop.call_soon_threadsafe(queue.put_nowait, event)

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

        # Migrate legacy single-template file into custom_default on first read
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
            elif base_id == "blank":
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

    @property
    def _watcher_file(self) -> Path:
        return self.runs_dir.resolve() / "auto_claim_watcher.json"

    def write_watcher_heartbeat(
        self,
        pid: int,
        model_label: str = "",
        mode: str = "client",
    ) -> None:
        """Record active zero-token watcher heartbeat so the Web UI knows auto-claim is armed."""
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": pid,
            "model_label": model_label,
            "mode": mode,
            "updated_ts": time.time(),
            "updated_at": utc_now_iso(),
        }
        with self._lock:
            self._atomic_write_text(self._watcher_file, json.dumps(payload, ensure_ascii=False, indent=2))

    def clear_watcher_heartbeat(self, pid: int | None = None) -> None:
        """Remove watcher heartbeat file if missing pid filter or stored pid matches."""
        with self._lock:
            wf = self._watcher_file
            if not wf.is_file():
                return
            if pid is not None:
                try:
                    data = json.loads(wf.read_text(encoding="utf-8"))
                    if int(data.get("pid", -1)) != pid:
                        return
                except Exception:  # noqa: BLE001
                    pass
            wf.unlink(missing_ok=True)

    def get_watcher_status(self, max_age_seconds: float = 12.0) -> dict[str, object]:
        """Return whether a live auto-claim watcher heartbeat is currently active."""
        wf = self._watcher_file
        if not wf.is_file():
            return {"active": False, "pid": None, "model_label": "", "mode": "", "updated_at": ""}
        try:
            data = json.loads(wf.read_text(encoding="utf-8"))
            pid = int(data.get("pid") or 0)
            updated_ts = float(data.get("updated_ts") or 0.0)
            age = time.time() - updated_ts
            alive = False
            if pid > 0 and 0.0 <= age <= max_age_seconds:
                try:
                    os.kill(pid, 0)
                    alive = True
                except OSError:
                    alive = False
            elif pid > 0 and age < 0 and abs(age) <= max_age_seconds:
                try:
                    os.kill(pid, 0)
                    alive = True
                except OSError:
                    alive = False
            return {
                "active": alive,
                "pid": pid if alive else None,
                "model_label": str(data.get("model_label") or "") if alive else "",
                "mode": str(data.get("mode") or "") if alive else "",
                "updated_at": str(data.get("updated_at") or "") if alive else "",
            }
        except Exception:  # noqa: BLE001
            return {"active": False, "pid": None, "model_label": "", "mode": "", "updated_at": ""}

    def list_claimable_ready_runs(
        self,
        model_source: str | None = None,
        require_auto_claim: bool = True,
        *,
        project_id: str = "",
        repo_path: str | Path | None = None,
        default_project_id: str = "",
        default_repo_path: str | Path | None = None,
    ) -> list[RunRecord]:
        """List ready runs eligible for claiming, sorted oldest created_at first (FIFO)."""
        with self._lock:
            all_runs = self.list_runs(
                limit=100,
                project_id=project_id,
                repo_path=repo_path,
                default_project_id=default_project_id,
                default_repo_path=default_repo_path,
            )
        matched: list[RunRecord] = []
        for rec in all_runs:
            if rec.status != "ready":
                continue
            if require_auto_claim and not rec.options.auto_claim:
                continue
            if model_source is not None and rec.options.model_source not in (model_source, ""):
                continue
            matched.append(rec)
        matched.sort(key=lambda r: r.created_at)
        return matched

    def mark_run_auto_claim(self, run_id: str, enabled: bool = True) -> RunRecord | None:
        """Toggle auto_claim on an existing ready run so the live watcher picks it up."""
        ev: WorkflowEvent | None = None

        def _apply(rec: RunRecord) -> RunRecord:
            nonlocal ev
            now = utc_now_iso()
            rec.updated_at = now
            rec.options.auto_claim = enabled
            if enabled and rec.status == "ready":
                rec.options.model_source = "client"
                wait_key = next(
                    (s.key for s in rec.stages if s.key == "rules" and s.enabled),
                    next((s.key for s in rec.stages if s.enabled and s.status != "done"), "rules"),
                )
                rec.stages = _apply_stage_update(
                    rec.stages,
                    wait_key,
                    "waiting",
                    detail="已加入客户端自动认领队列，等待监听认领...",
                )
                ev = WorkflowEvent(
                    timestamp=now,
                    node=wait_key,
                    level="info",
                    message="已加入客户端自动认领队列，等待客户端监听认领。",
                )
                rec.events.append(ev)
            return rec

        rec = self.mutate_run(run_id, _apply)
        if rec is not None and ev is not None:
            self._publish(run_id, ev)
        return rec

    def claim_next_ready_run(
        self,
        *,
        model_source: str | None = "client",
        model_label: str = "",
        run_id: str | None = None,
        require_auto_claim: bool = True,
        project_id: str = "",
        repo_path: str | Path | None = None,
        default_project_id: str = "",
        default_repo_path: str | Path | None = None,
    ) -> RunRecord | None:
        """Atomically claim one ready run and transition it to running -> rules."""
        ev: WorkflowEvent | None = None
        claimed_rec: RunRecord | None = None
        with self._lock, self._file_lock(self.runs_dir.resolve() / ".claim.lock"):
            target: RunRecord | None = None
            if run_id:
                cand = self.get_run(run_id)
                if cand and cand.status == "ready":
                    target = cand
            else:
                candidates = self.list_claimable_ready_runs(
                    model_source=model_source,
                    require_auto_claim=require_auto_claim,
                    project_id=project_id,
                    repo_path=repo_path,
                    default_project_id=default_project_id,
                    default_repo_path=default_repo_path,
                )
                if candidates:
                    target = candidates[0]

            if not target:
                return None

            now = utc_now_iso()
            effective_label = model_label.strip() or target.options.model_label or "客户端当前模型"
            target.updated_at = now
            target.status = "running"
            claim_stage_key = next(
                (s.key for s in target.stages if s.key == "rules" and s.enabled),
                next(
                    (s.key for s in target.stages if s.enabled and s.status in ("waiting", "pending")),
                    target.stages[0].key if target.stages else "rules",
                ),
            )
            target.current_node = claim_stage_key
            target.options.auto_claim = False
            if model_source == "client" or not target.options.model_source:
                target.options.model_source = "client"
            target.options.model_label = effective_label

            detail_msg = f"已由客户端自动认领（{effective_label}），正在执行流程..."
            target.stages = _apply_stage_update(
                target.stages,
                claim_stage_key,
                "running",
                detail=detail_msg,
            )
            ev = WorkflowEvent(
                timestamp=now,
                node=claim_stage_key,
                level="info",
                message=detail_msg,
            )
            target.events.append(ev)
            self.save_record(target)
            claimed_rec = target

        if claimed_rec is not None and ev is not None:
            self._publish(claimed_rec.run_id, ev)
        return claimed_rec

    def update_run_progress(
        self,
        run_id: str,
        *,
        stage_key: str | None = None,
        stage_status: str | None = None,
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
                rec.stages = _apply_stage_update(
                    rec.stages,
                    stage_key,
                    stage_status,
                    detail=message,
                    output_log=output_log,
                )
                if run_status is None and stage_status in ("running", "retrying"):
                    rec.status = "running"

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
