"""Run persistence, atomic writes, file locks, and SSE event publishing."""

from __future__ import annotations

import contextlib
import json
import shutil
import uuid
from pathlib import Path
from typing import Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from bugfix_workflow.config import Settings
from bugfix_workflow.models import (
    DEFAULT_STAGE_META,
    PIPELINE_STAGES,
    RunRecord,
    StageProgress,
    WorkflowEvent,
    default_pipeline_stages,
    utc_now_iso,
)
from bugfix_workflow.project_context import ids_match_project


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

    if record.status == "running" and record.antigravity_prompt and record.stages:
        enabled = [s for s in record.stages if s.enabled]
        if enabled and all(s.status in ("done", "skipped") for s in enabled):
            record.status = "completed"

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
            and st_copy.trigger_mode != "manual"
            and st_copy.enabled
            and st_copy.status in ("pending", "waiting", "running", "retrying")
        ):
            st_copy.status = "done"
            if not st_copy.finished_at:
                st_copy.finished_at = now
        updated.append(st_copy)

    if stage_status == "done" and target_idx >= 0:
        for next_st in updated[target_idx + 1:]:
            if not next_st.enabled:
                continue
            if next_st.trigger_mode == "manual" and next_st.status == "pending":
                next_st.status = "waiting"
                next_st.detail = "前置步骤已完成，等待手动点击执行"
                next_st.finished_at = ""
            break
    return updated


class RunStorageMixin:
    """Disk persistence, atomic updates, and subscriber notification helpers."""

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
