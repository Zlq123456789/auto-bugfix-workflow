"""Watcher heartbeat tracking and atomic run claiming for client execution."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from bugfix_workflow.models import RunRecord, WorkflowEvent, utc_now_iso
from bugfix_workflow.runner.storage import _apply_stage_update


class AutoClaimMixin:
    """Watcher status and FIFO run claiming operations for WorkflowRunner."""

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
