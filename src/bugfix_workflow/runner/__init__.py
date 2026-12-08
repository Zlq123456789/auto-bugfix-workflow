"""Run persistence, stage progress updates, background execution, and SSE broadcasting."""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any, Callable

from bugfix_workflow.config import Settings
from bugfix_workflow.models import WorkflowEvent
from bugfix_workflow.runner.claiming import AutoClaimMixin
from bugfix_workflow.runner.execution import NODE_TO_STAGE, RunExecutionMixin
from bugfix_workflow.runner.storage import RunStorageMixin, _apply_stage_update, _normalize_record
from bugfix_workflow.runner.templates import TemplateCatalogMixin

if TYPE_CHECKING:
    from bugfix_workflow.graph import WorkflowDependencies

__all__ = [
    "NODE_TO_STAGE",
    "WorkflowRunner",
    "_apply_stage_update",
    "_normalize_record",
]


class WorkflowRunner(
    RunStorageMixin,
    TemplateCatalogMixin,
    AutoClaimMixin,
    RunExecutionMixin,
):
    """Manages workflow runs on disk and streams live events to subscribers."""

    def __init__(self, settings: Settings, deps_factory: Callable[[], WorkflowDependencies] | None = None) -> None:
        self.settings = settings
        self.runs_dir = settings.runs_dir
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._deps_factory = deps_factory
        self._checkpointer_instance: Any = None
        self._lock = threading.RLock()
        self._thread_locks = threading.local()
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[WorkflowEvent | None]]]] = {}

    @property
    def _checkpointer(self) -> Any:
        with self._lock:
            if self._checkpointer_instance is None:
                from bugfix_workflow.graph import create_workflow_checkpointer

                self._checkpointer_instance = create_workflow_checkpointer()
            return self._checkpointer_instance

    @_checkpointer.setter
    def _checkpointer(self, value: Any) -> None:
        with self._lock:
            self._checkpointer_instance = value
