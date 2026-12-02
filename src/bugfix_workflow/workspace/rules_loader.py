"""Load GEMINI.md and matched .cursor/rules/*.mdc from the target repository."""

from __future__ import annotations

from pathlib import Path

AVAILABLE_RULES = [
    "10-vue-component-style.mdc",
    "20-crud-page-patterns.mdc",
    "21-basic-form.mdc",
    "22-basic-table.mdc",
    "23-basic-modal-drawer.mdc",
    "24-business-flow.mdc",
    "25-prototype-development-flow.mdc",
    "27-jeecg-ui-troubleshooting.mdc",
    "30-api-http.mdc",
    "40-state-router-auth.mdc",
    "50-ui-style.mdc",
    "60-testing-review.mdc",
    "70-git-commit.mdc",
]

DEFAULT_RULES = [
    "10-vue-component-style.mdc",
    "60-testing-review.mdc",
]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... [truncated]"


def discover_available_rules(repo_path: Path) -> list[str]:
    """Discover all *.mdc rule filenames under repo_path/.cursor/rules sorted by name."""
    rules_dir = repo_path / ".cursor" / "rules"
    if not rules_dir.is_dir():
        return list(AVAILABLE_RULES)
    found = sorted(p.name for p in rules_dir.glob("*.mdc") if p.is_file())
    return found or list(AVAILABLE_RULES)


def load_project_rules(
    repo_path: Path,
    matched_rules: list[str] | None = None,
    per_file_char_cap: int = 8000,
    total_char_cap: int = 32000,
) -> tuple[str, list[str]]:
    """Read GEMINI.md and matched .cursor/rules/*.mdc safely.

    Returns (combined_markdown_context, loaded_rule_filenames).
    """
    sections: list[str] = []
    loaded: list[str] = []
    remaining = total_char_cap

    gemini_file = repo_path / "GEMINI.md"
    if gemini_file.is_file():
        content = _truncate(gemini_file.read_text(encoding="utf-8", errors="ignore"), per_file_char_cap)
        chunk = f"## GEMINI.md\n\n{content}"
        sections.append(chunk[:remaining])
        remaining -= len(sections[-1])
        loaded.append("GEMINI.md")

    rules_dir = repo_path / ".cursor" / "rules"
    available_on_disk = discover_available_rules(repo_path) if rules_dir.is_dir() else []
    fallback_defaults = [r for r in DEFAULT_RULES if r in available_on_disk]
    if not fallback_defaults and available_on_disk:
        fallback_defaults = available_on_disk[:3]
    requested = list(dict.fromkeys([*(matched_rules or []), *fallback_defaults]))

    resolved_rules_dir = rules_dir.resolve() if rules_dir.is_dir() else None
    for name in requested:
        if remaining <= 200 or resolved_rules_dir is None:
            break
        clean_name = Path(name).name
        if not clean_name.endswith(".mdc"):
            continue
        rule_file = (resolved_rules_dir / clean_name).resolve()
        if rule_file.parent != resolved_rules_dir or not rule_file.is_file():
            continue
        raw = rule_file.read_text(encoding="utf-8", errors="ignore")
        capped = _truncate(raw, min(per_file_char_cap, remaining))
        sections.append(f"## .cursor/rules/{clean_name}\n\n{capped}")
        remaining -= len(sections[-1])
        loaded.append(clean_name)

    return "\n\n---\n\n".join(sections), loaded
