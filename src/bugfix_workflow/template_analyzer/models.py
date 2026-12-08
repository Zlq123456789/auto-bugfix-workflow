"""Pydantic models for workflow template impact analysis and cleanup suggestions."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class RemovedStageRef(BaseModel):
    """Metadata of a template stage that was deleted by the user."""

    key: str
    label: str = ""
    description: str = ""
    instruction: str = ""
    action_type: str = "ai_task"


class TemplateImpactItem(BaseModel):
    """A single workflow-level impact or residual-reference finding."""

    severity: Literal["high", "warning", "info"]
    category: Literal["dependency", "residual_ref", "order", "hygiene"]
    title: str
    detail: str
    affected_stage_keys: list[str] = Field(default_factory=list)
    source_node: str = ""


class StageRewriteSuggestion(BaseModel):
    """Suggested text/params cleanup for a remaining template stage."""

    stage_key: str
    stage_label: str
    matched_terms: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    original_description: str
    suggested_description: str
    original_instruction: str
    suggested_instruction: str
    original_params: dict[str, Any] = Field(default_factory=dict)
    suggested_params: dict[str, Any] = Field(default_factory=dict)
    changed: bool = False


class TemplateImpactReport(BaseModel):
    """Complete analysis report for a template after removing/disabling nodes."""

    risk_level: Literal["ok", "warning", "high"]
    summary: str
    removed_or_missing: list[dict[str, str]] = Field(default_factory=list)
    impacts: list[TemplateImpactItem] = Field(default_factory=list)
    node_rewrites: list[StageRewriteSuggestion] = Field(default_factory=list)
    prompt_sync_note: str = ""
