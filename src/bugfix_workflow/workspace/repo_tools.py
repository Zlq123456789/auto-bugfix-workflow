"""Bounded, sandboxed LangChain tools for exploring and editing the worktree."""

from __future__ import annotations

import fnmatch
import subprocess
from pathlib import Path

from langchain_core.tools import BaseTool, tool

HIGH_RISK_PREFIXES = (
    ".env",
    "vite.config.",
    "package.json",
    "pnpm-lock.yaml",
    "tsconfig.json",
    "src/utils/http/axios/",
    "src/router/guard/",
    "src/store/modules/user.ts",
    ".husky/",
)


def _resolve_safe_path(worktree_path: Path, rel_path: str) -> Path:
    root = worktree_path.resolve()
    cleaned = rel_path.lstrip("/")
    candidate = (root / cleaned).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Access denied outside worktree: {rel_path}") from exc

    rel_norm = candidate.relative_to(root).as_posix()
    if rel_norm == ".git" or rel_norm.startswith(".git/"):
        raise ValueError("Access to .git is forbidden.")
    if rel_norm == "node_modules" or rel_norm.startswith("node_modules/"):
        raise ValueError("Access to node_modules is forbidden.")
    return candidate


def _is_high_risk(rel_norm: str) -> bool:
    for prefix in HIGH_RISK_PREFIXES:
        if rel_norm == prefix or rel_norm.startswith(prefix):
            return True
    return False


def build_repo_tools(
    worktree_path: Path,
    allow_write: bool = False,
    allow_high_risk: bool = False,
) -> list[BaseTool]:
    """Build scoped read/write tools bound to a single worktree directory."""
    root = worktree_path.resolve()

    @tool
    def search_code(pattern: str, glob_filter: str = "") -> str:
        """Search code in the repository using git grep. Optional glob_filter e.g. '*.vue' or 'src/views/*'."""
        cmd = ["git", "grep", "-n", "-I", "-F", pattern]
        if glob_filter.strip():
            cmd.extend(["--", glob_filter.strip()])
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 1:
            return f"No matches found for: {pattern}"
        if proc.returncode != 0:
            return f"Search error: {proc.stderr.strip()}"
        lines = proc.stdout.splitlines()
        if len(lines) > 80:
            return "\n".join(lines[:80]) + f"\n... ({len(lines) - 80} more matches truncated)"
        return "\n".join(lines)

    @tool
    def list_files(directory: str = "src", pattern: str = "*") -> str:
        """List tracked/non-ignored files inside a subdirectory using git ls-files."""
        try:
            target = _resolve_safe_path(root, directory or ".")
        except ValueError as err:
            return str(err)
        rel_dir = target.relative_to(root).as_posix()
        cmd = ["git", "ls-files"]
        if rel_dir and rel_dir != ".":
            cmd.append(rel_dir)
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            return f"list_files failed: {proc.stderr.strip()}"
        matched = [
            line
            for line in proc.stdout.splitlines()
            if fnmatch.fnmatch(Path(line).name, pattern) or fnmatch.fnmatch(line, pattern)
        ]
        if not matched:
            return f"No files matched {pattern} under {rel_dir}"
        if len(matched) > 120:
            return "\n".join(matched[:120]) + f"\n... ({len(matched) - 120} more files)"
        return "\n".join(matched)

    @tool
    def read_file(path: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read lines [start_line, end_line] (1-indexed) of a file inside the repository."""
        try:
            target = _resolve_safe_path(root, path)
        except ValueError as err:
            return str(err)
        if not target.is_file():
            return f"File not found: {path}"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, start_line)
        e = min(len(lines), max(s, end_line))
        if e - s > 350:
            e = s + 350
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1)]
        header = f"File: {target.relative_to(root).as_posix()} (lines {s}-{e} of {len(lines)})"
        return header + "\n" + "\n".join(numbered)

    @tool
    def get_git_diff() -> str:
        """Show current git diff of modified files in the worktree."""
        proc = subprocess.run(
            ["git", "diff", "--", ".", ":!node_modules"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return proc.stdout.strip() or "(no tracked diff)"

    tools: list[BaseTool] = [search_code, list_files, read_file, get_git_diff]

    if not allow_write:
        return tools

    @tool
    def edit_file(path: str, target_text: str, replacement_text: str) -> str:
        """Replace an exact target_text occurrence in a repository file with replacement_text."""
        try:
            target = _resolve_safe_path(root, path)
        except ValueError as err:
            return str(err)
        rel_norm = target.relative_to(root).as_posix()
        if _is_high_risk(rel_norm) and not allow_high_risk:
            return f"Blocked: {rel_norm} is a high-risk file and cannot be edited without explicit override."
        if not target.is_file():
            return f"File not found: {path}"
        content = target.read_text(encoding="utf-8", errors="replace")
        count = content.count(target_text)
        if count == 0:
            return f"target_text not found in {rel_norm}. Read the file lines first to ensure exact match."
        if count > 1:
            return f"target_text matched {count} times in {rel_norm}; include more surrounding context so it is unique."
        updated = content.replace(target_text, replacement_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"Updated {rel_norm} successfully."

    @tool
    def write_file(path: str, content: str) -> str:
        """Create or overwrite a non-high-risk file in the repository."""
        try:
            target = _resolve_safe_path(root, path)
        except ValueError as err:
            return str(err)
        rel_norm = target.relative_to(root).as_posix()
        if _is_high_risk(rel_norm) and not allow_high_risk:
            return f"Blocked: {rel_norm} is a high-risk file and cannot be written without explicit override."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"Wrote {rel_norm} ({len(content)} chars)."

    tools.extend([edit_file, write_file])
    return tools
