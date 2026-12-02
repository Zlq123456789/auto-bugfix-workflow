"""Tests for loading GEMINI.md and .cursor/rules/*.mdc from ha-car-factory-web."""

from pathlib import Path

from bugfix_workflow.workspace.rules_loader import load_project_rules

TARGET_REPO = Path("/Users/zlq/code/wqgk/ha-car-factory-web")


def test_load_project_rules_from_target_repo() -> None:
    assert TARGET_REPO.is_dir()
    ctx, loaded = load_project_rules(
        TARGET_REPO,
        matched_rules=["22-basic-table.mdc", "30-api-http.mdc", "non-existent.mdc"],
    )
    assert "GEMINI.md" in loaded
    assert "22-basic-table.mdc" in loaded
    assert "30-api-http.mdc" in loaded
    assert "10-vue-component-style.mdc" in loaded
    assert "60-testing-review.mdc" in loaded
    assert "non-existent.mdc" not in loaded
    assert "BasicTable" in ctx


def test_load_project_rules_caps_length() -> None:
    ctx, _ = load_project_rules(
        TARGET_REPO,
        matched_rules=["22-basic-table.mdc"],
        per_file_char_cap=500,
        total_char_cap=1200,
    )
    assert len(ctx) <= 1300
