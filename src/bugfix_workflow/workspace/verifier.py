"""Verification runner for changed Vue/TS/style files following 60-testing-review.mdc."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from bugfix_workflow.models import CommandCheckResult, VerifyResult


def _tail(text: str, max_chars: int = 3500) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return "... [truncated]\n" + cleaned[-max_chars:]


def _run_cmd(cwd: Path, name: str, cmd: list[str], timeout: int = 240) -> CommandCheckResult:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part.strip())
    return CommandCheckResult(
        name=name,
        command=" ".join(cmd),
        passed=(proc.returncode == 0),
        return_code=proc.returncode,
        output_tail=_tail(combined),
    )


def _resolve_eslint_cmd(worktree_path: Path, lint_targets: list[str]) -> list[str] | None:
    """Prefer local `node ./node_modules/eslint/bin/eslint.js` per 60-testing-review.mdc."""
    local_eslint = worktree_path / "node_modules" / "eslint" / "bin" / "eslint.js"
    node_bin = shutil.which("node")
    if node_bin and local_eslint.is_file():
        return [node_bin, str(local_eslint), "--max-warnings", "0", *lint_targets]
    pnpm_bin = shutil.which("pnpm")
    if pnpm_bin:
        return [pnpm_bin, "exec", "eslint", "--max-warnings", "0", *lint_targets]
    return None


def _resolve_stylelint_cmd(worktree_path: Path, style_targets: list[str]) -> list[str] | None:
    """Resolve local stylelint entry for targeted style file checks when available."""
    node_bin = shutil.which("node")
    if not node_bin:
        return None
    for rel in ("bin/stylelint.mjs", "bin/stylelint.js"):
        candidate = worktree_path / "node_modules" / "stylelint" / rel
        if candidate.is_file():
            return [node_bin, str(candidate), *style_targets]
    return None


def run_verification(
    worktree_path: Path,
    changed_files: list[str],
    run_typecheck: bool = False,
    run_unit_test: bool = False,
) -> VerifyResult:
    """Run targeted ESLint (and optional Stylelint) on changed files; full vue-tsc is opt-in."""
    if not changed_files:
        return VerifyResult(passed=False, checks=[], summary="No files were modified in the worktree.")

    checks: list[CommandCheckResult] = []

    lint_targets = [
        f
        for f in changed_files
        if f.endswith((".vue", ".ts", ".tsx", ".js", ".jsx")) and (worktree_path / f).is_file()
    ]
    if lint_targets:
        eslint_cmd = _resolve_eslint_cmd(worktree_path, lint_targets)
        if not eslint_cmd:
            return VerifyResult(
                passed=False,
                checks=[],
                summary="Neither local node+eslint.js nor pnpm executable found; cannot run ESLint verification.",
            )
        checks.append(_run_cmd(worktree_path, "eslint", eslint_cmd))

    style_targets = [
        f
        for f in changed_files
        if f.endswith((".less", ".css", ".scss")) and (worktree_path / f).is_file()
    ]
    if style_targets:
        stylelint_cmd = _resolve_stylelint_cmd(worktree_path, style_targets)
        if stylelint_cmd:
            checks.append(_run_cmd(worktree_path, "stylelint", stylelint_cmd))

    if run_typecheck or run_unit_test:
        pnpm_bin = shutil.which("pnpm")
        if not pnpm_bin:
            return VerifyResult(
                passed=False,
                checks=checks,
                summary="pnpm executable not found in PATH; cannot run typecheck/unit-test verification.",
            )
        if run_typecheck:
            checks.append(_run_cmd(worktree_path, "typecheck", [pnpm_bin, "type:check"], timeout=300))
        if run_unit_test:
            checks.append(_run_cmd(worktree_path, "unit-test", [pnpm_bin, "test:unit"], timeout=300))

    if not checks:
        return VerifyResult(
            passed=True,
            checks=[],
            summary="Changed files require no ESLint/typecheck commands; skipped.",
        )

    all_passed = all(c.passed for c in checks)
    failed_names = [c.name for c in checks if not c.passed]
    summary = (
        "All verification checks passed."
        if all_passed
        else f"Verification failed at: {', '.join(failed_names)}"
    )
    return VerifyResult(passed=all_passed, checks=checks, summary=summary)
