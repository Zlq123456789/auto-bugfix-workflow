"""Static workflow template impact analysis and residual-reference cleanup."""

from __future__ import annotations

from bugfix_workflow.template_analyzer.analyzer import analyze_template_impact
from bugfix_workflow.template_analyzer.models import (
    RemovedStageRef,
    StageRewriteSuggestion,
    TemplateImpactItem,
    TemplateImpactReport,
)

__all__ = [
    "RemovedStageRef",
    "StageRewriteSuggestion",
    "TemplateImpactItem",
    "TemplateImpactReport",
    "analyze_template_impact",
]
