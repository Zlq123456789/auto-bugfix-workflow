"""Git worktree isolation, commitlint formatting, commit/push, and cleanup."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path


class GitSandboxError(RuntimeError):
    """Raised when git worktree or commit/push operations fail."""


def _run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitSandboxError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        msg = proc.stderr.strip() or proc.stdout.strip() or f"git {' '.join(args)} failed"
        raise GitSandboxError(msg)
    return proc


def format_commit_message(scope: str, subject: str, issue_key: str | None = None) -> str:
    """Format a Conventional Commit header compliant with commitlint.config.js (<=108 chars)."""
    clean_scope = re.sub(r"[\r\n:()]+", "-", (scope or "bugfix").strip()).strip("-") or "bugfix"
    clean_subject = re.sub(r"\s+", " ", (subject or "修复已知问题").strip())
    if issue_key and issue_key not in clean_subject:
        clean_subject = f"{clean_subject} ({issue_key})"

    prefix = f"fix({clean_scope}): "
    max_subject_len = max(10, 108 - len(prefix))
    if len(clean_subject) > max_subject_len:
        clean_subject = clean_subject[: max_subject_len - 1].rstrip() + "…"
    return f"{prefix}{clean_subject}"


def make_branch_name(issue_key: str | None, run_id: str) -> str:
    """Create a safe git branch name such as fix/HAFACTORY-123-a1b2c3."""
    if issue_key:
        safe_key = re.sub(r"[^A-Za-z0-9._-]+", "-", issue_key.strip()).strip("-")
        return f"fix/{safe_key}-{run_id[:6]}"
    return f"fix/manual-{run_id[:8]}"


def parse_mr_url_from_push_output(output: str) -> tuple[str, int | None]:
    """Extract a GitLab Merge Request URL and IID from `git push` remote output."""
    match = re.search(r"(https?://[^\s]+/-/merge_requests/(\d+)|https?://[^\s]+/merge_requests/(\d+))", output)
    if not match:
        return "", None
    url = match.group(1).rstrip(".,);]")
    iid_str = match.group(2) or match.group(3)
    return url, (int(iid_str) if iid_str else None)


def list_repo_branches(repo_path: Path) -> tuple[list[str], str]:
    """Return deduplicated local + origin branches and the currently checked-out branch."""
    if not (repo_path / ".git").exists():
        return [], ""

    head_proc = _run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    current = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    if current == "HEAD":
        current = ""

    refs_proc = _run_git(
        repo_path,
        "for-each-ref",
        "--format=%(refname:short)",
        "refs/heads",
        "refs/remotes/origin",
        check=False,
    )
    seen: set[str] = set()
    for raw in refs_proc.stdout.splitlines():
        name = raw.strip()
        if name.startswith("origin/"):
            name = name[len("origin/"):]
        if not name or name in {"HEAD", "origin", "origin/HEAD"}:
            continue
        seen.add(name)

    if current:
        seen.add(current)

    priority = [b for b in dict.fromkeys([current, "zlq-dev-bug"]) if b and b in seen]
    rest_regular = sorted(b for b in seen if b not in priority and not b.startswith("fix/"))
    rest_fix = sorted(b for b in seen if b not in priority and b.startswith("fix/"))
    return [*priority, *rest_regular, *rest_fix], current


class GitSandbox:
    """Manages an isolated git worktree per workflow run."""

    def __init__(self, repo_path: Path, worktree_root: Path, base_branch: str = "dev") -> None:
        self.repo_path = repo_path.resolve()
        self.worktree_root = worktree_root.resolve()
        self.base_branch = base_branch
        self.worktree_path: Path | None = None
        self.branch_name: str = ""
        self.reuse_existing_branch: bool = False
        self.warnings: list[str] = []
        self.last_push_mr_url: str = ""
        self.last_push_mr_iid: int | None = None

    @classmethod
    def from_existing_worktree(
        cls,
        repo_path: Path,
        worktree_path: Path,
        branch_name: str = "",
        base_branch: str = "dev",
        reuse_existing: bool | None = None,
    ) -> GitSandbox:
        """Bind a GitSandbox instance to an already-created worktree directory."""
        resolved_wt = worktree_path.resolve()
        instance = cls(repo_path=repo_path, worktree_root=resolved_wt.parent, base_branch=base_branch)
        instance.worktree_path = resolved_wt
        actual_head = ""
        if resolved_wt.exists():
            proc = _run_git(resolved_wt, "rev-parse", "--abbrev-ref", "HEAD", check=False)
            actual_head = proc.stdout.strip()
        if branch_name:
            instance.branch_name = branch_name
        elif actual_head and actual_head != "HEAD":
            instance.branch_name = actual_head
        instance.reuse_existing_branch = (actual_head == "HEAD") if reuse_existing is None else reuse_existing
        return instance

    def _resolve_reuse_start_ref(self, branch_name: str) -> str:
        """Pick the newest ref between local <branch> and origin/<branch>, falling back to base_branch."""
        has_origin_remote = bool(_run_git(self.repo_path, "remote", check=False).stdout.strip())
        if has_origin_remote:
            fetch_proc = _run_git(self.repo_path, "fetch", "origin", branch_name, check=False)
            if fetch_proc.returncode != 0:
                self.warnings.append(
                    f"git fetch origin {branch_name} failed (using local ref): {fetch_proc.stderr.strip()}"
                )

        local_ref = f"refs/heads/{branch_name}"
        remote_ref = f"refs/remotes/origin/{branch_name}"
        has_local = _run_git(self.repo_path, "rev-parse", "--verify", local_ref, check=False).returncode == 0
        has_remote = _run_git(self.repo_path, "rev-parse", "--verify", remote_ref, check=False).returncode == 0

        if has_local and has_remote:
            is_anc = _run_git(
                self.repo_path,
                "merge-base",
                "--is-ancestor",
                local_ref,
                remote_ref,
                check=False,
            )
            return f"origin/{branch_name}" if is_anc.returncode == 0 else branch_name
        if has_local:
            return branch_name
        if has_remote:
            return f"origin/{branch_name}"

        origin_base = f"origin/{self.base_branch}"
        if _run_git(self.repo_path, "rev-parse", "--verify", origin_base, check=False).returncode == 0:
            return origin_base
        if _run_git(self.repo_path, "rev-parse", "--verify", self.base_branch, check=False).returncode == 0:
            return self.base_branch
        return "HEAD"

    def create_worktree(self, run_id: str, branch_name: str, *, reuse_existing: bool = False) -> Path:
        """Fetch latest ref (soft-fail if offline) and create a clean isolated worktree."""
        if not (self.repo_path / ".git").exists():
            raise GitSandboxError(f"Target path is not a git repository: {self.repo_path}")

        self.worktree_root.mkdir(parents=True, exist_ok=True)
        worktree_dir = self.worktree_root / run_id
        if worktree_dir.exists():
            _run_git(self.repo_path, "worktree", "remove", "--force", str(worktree_dir), check=False)
            if worktree_dir.exists():
                shutil.rmtree(worktree_dir, ignore_errors=True)
        _run_git(self.repo_path, "worktree", "prune", check=False)

        if reuse_existing:
            start_ref = self._resolve_reuse_start_ref(branch_name)
            _run_git(self.repo_path, "worktree", "add", "--detach", str(worktree_dir), start_ref)
        else:
            # Best-effort fetch so base branch stays fresh without breaking offline tests/runs
            fetch_proc = _run_git(self.repo_path, "fetch", "origin", self.base_branch, check=False)
            if fetch_proc.returncode != 0:
                self.warnings.append(
                    f"git fetch origin {self.base_branch} failed (using local ref): {fetch_proc.stderr.strip()}"
                )

            origin_ref = f"origin/{self.base_branch}"
            has_origin = _run_git(self.repo_path, "rev-parse", "--verify", origin_ref, check=False).returncode == 0
            start_ref = origin_ref if has_origin else self.base_branch
            if _run_git(self.repo_path, "rev-parse", "--verify", start_ref, check=False).returncode != 0:
                start_ref = "HEAD"

            _run_git(
                self.repo_path,
                "worktree",
                "add",
                "-b",
                branch_name,
                str(worktree_dir),
                start_ref,
            )

        # Symlink node_modules from main repo to avoid expensive pnpm install per run
        src_nm = self.repo_path / "node_modules"
        dst_nm = worktree_dir / "node_modules"
        if src_nm.exists() and not dst_nm.exists():
            os.symlink(src_nm, dst_nm, target_is_directory=True)

        self.worktree_path = worktree_dir
        self.branch_name = branch_name
        self.reuse_existing_branch = reuse_existing
        return worktree_dir

    def _find_checked_out_worktree(self, branch_name: str) -> Path | None:
        """Return resolved worktree path currently checking out refs/heads/<branch_name>, if any."""
        target_ref = f"refs/heads/{branch_name}"
        proc = _run_git(self.repo_path, "worktree", "list", "--porcelain", check=False)
        if proc.returncode != 0:
            return None
        current_path: Path | None = None
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                current_path = Path(line[len("worktree "):].strip()).resolve()
            elif line.startswith("branch ") and current_path is not None:
                if line[len("branch "):].strip() == target_ref:
                    return current_path
        return None

    def _sync_local_branch_ref(self, branch_name: str, full_sha: str) -> None:
        """Safely fast-forward or update local <branch_name> to full_sha after a detached commit."""
        checked_out_wt = self._find_checked_out_worktree(branch_name)
        if checked_out_wt is not None:
            if checked_out_wt == self.repo_path:
                dirty = _run_git(self.repo_path, "status", "--porcelain", check=False).stdout.strip()
                if dirty:
                    self.warnings.append(
                        f"主仓库当前在 {branch_name} 且存在未提交改动，已保留主工作区并将提交保存至 {full_sha[:8]}。"
                    )
                    return
                ff_proc = _run_git(self.repo_path, "merge", "--ff-only", full_sha, check=False)
                if ff_proc.returncode != 0:
                    self.warnings.append(
                        f"无法 fast-forward 本地 {branch_name} 至 {full_sha[:8]}: {ff_proc.stderr.strip()}"
                    )
                return
            self.warnings.append(
                f"分支 {branch_name} 已在其他 worktree ({checked_out_wt}) 检出，跳过本地分支指针更新。"
            )
            return

        local_ref = f"refs/heads/{branch_name}"
        has_local = _run_git(self.repo_path, "rev-parse", "--verify", local_ref, check=False).returncode == 0
        if not has_local or (
            _run_git(self.repo_path, "merge-base", "--is-ancestor", local_ref, full_sha, check=False).returncode == 0
        ):
            upd_proc = _run_git(self.repo_path, "branch", "-f", branch_name, full_sha, check=False)
            if upd_proc.returncode != 0:
                self.warnings.append(f"更新本地分支 {branch_name} 失败: {upd_proc.stderr.strip()}")
        else:
            self.warnings.append(
                f"本地分支 {branch_name} 存在分叉提交，未强制覆盖（新提交 SHA: {full_sha[:8]}）。"
            )

    def _ensure_worktree(self) -> Path:
        if not self.worktree_path or not self.worktree_path.exists():
            raise GitSandboxError("Worktree has not been created or already cleaned up.")
        return self.worktree_path

    def get_changed_files(self) -> list[str]:
        """Return changed/untracked source paths relative to worktree, excluding node_modules."""
        wt = self._ensure_worktree()
        proc = _run_git(wt, "status", "--porcelain=v1", "-uall")
        files: list[str] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            path_part = path_part.strip('"')
            if path_part == "node_modules" or path_part.startswith("node_modules/"):
                continue
            files.append(path_part)
        return sorted(set(files))

    def get_diff(self) -> str:
        """Return unified diff for tracked modifications and untracked new files."""
        wt = self._ensure_worktree()
        tracked_diff = _run_git(wt, "diff", "--", ".", ":!node_modules").stdout
        changed = self.get_changed_files()
        untracked_parts: list[str] = []
        untracked_proc = _run_git(wt, "ls-files", "--others", "--exclude-standard")
        for rel in untracked_proc.stdout.splitlines():
            rel = rel.strip()
            if not rel or rel == "node_modules" or rel.startswith("node_modules/"):
                continue
            if rel in changed:
                p = wt / rel
                if p.is_file():
                    raw_bytes = p.read_bytes()
                    if b"\x00" in raw_bytes[:8192]:
                        untracked_parts.append(f"--- /dev/null\n+++ b/{rel}\n[binary file omitted, {len(raw_bytes)} bytes]")
                        continue
                    max_preview_bytes = 65536
                    truncated = len(raw_bytes) > max_preview_bytes
                    content = raw_bytes[:max_preview_bytes].decode("utf-8", errors="replace")
                    if truncated:
                        content += f"\n... [truncated {len(raw_bytes) - max_preview_bytes} bytes]"
                    untracked_parts.append(f"--- /dev/null\n+++ b/{rel}\n{content}")
        combined = tracked_diff
        if untracked_parts:
            combined = (combined + "\n" if combined else "") + "\n".join(untracked_parts)
        return combined.strip()

    def commit_and_push(
        self,
        commit_message: str,
        dry_run: bool = True,
        mr_push_options: dict[str, str] | None = None,
        *,
        reuse_existing: bool | None = None,
    ) -> tuple[bool, bool, str]:
        """Stage explicit changed source files, commit, and optionally push to origin.

        When mr_push_options is provided, passes GitLab `-o merge_request.*` push options
        so GitLab creates the MR directly using native git/VS Code credentials.

        Returns (committed, pushed, commit_sha).
        """
        wt = self._ensure_worktree()
        self.last_push_mr_url = ""
        self.last_push_mr_iid = None
        changed = self.get_changed_files()
        if not changed:
            return False, False, ""

        # Explicitly stage only non-node_modules files
        safe_paths = [p for p in changed if p != "node_modules" and not p.startswith("node_modules/")]
        if not safe_paths:
            return False, False, ""

        _run_git(wt, "add", "--", *safe_paths)

        # Double-check node_modules was never staged
        staged = _run_git(wt, "diff", "--cached", "--name-only").stdout.splitlines()
        if any(s == "node_modules" or s.startswith("node_modules/") for s in staged):
            _run_git(wt, "reset", "HEAD", "--", "node_modules", check=False)
            raise GitSandboxError("Refusing commit: node_modules appeared in git index.")

        _run_git(wt, "commit", "-m", commit_message)
        full_sha = _run_git(wt, "rev-parse", "HEAD").stdout.strip()
        sha = _run_git(wt, "rev-parse", "--short", "HEAD").stdout.strip()

        head_ref = _run_git(wt, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
        is_detached = head_ref == "HEAD"
        is_reuse = self.reuse_existing_branch if reuse_existing is None else reuse_existing

        if is_detached and self.branch_name:
            self._sync_local_branch_ref(self.branch_name, full_sha)

        pushed = False
        if not dry_run:
            if is_detached:
                push_args = ["push", "origin", f"HEAD:refs/heads/{self.branch_name}"]
            else:
                push_args = ["push", "-u", "origin", self.branch_name]

            if mr_push_options:
                target = (mr_push_options.get("target") or self.base_branch).strip()
                if target and target != self.branch_name:
                    push_args.extend(["-o", "merge_request.create"])
                    push_args.extend(["-o", f"merge_request.target={target}"])
                    title = re.sub(r"\s+", " ", (mr_push_options.get("title") or commit_message).strip())
                    if title:
                        push_args.extend(["-o", f"merge_request.title={title[:108]}"])
                    if not is_reuse:
                        push_args.extend(["-o", "merge_request.remove_source_branch"])
                    desc = re.sub(r"\s+", " ", (mr_push_options.get("description") or "").strip())
                    if desc:
                        push_args.extend(["-o", f"merge_request.description={desc[:500]}"])
                elif target == self.branch_name:
                    self.warnings.append("提交分支与 MR 目标分支相同，仅推送提交不创建 MR。")

            push_proc = _run_git(wt, *push_args)
            pushed = True
            combined_output = "\n".join(p for p in (push_proc.stderr, push_proc.stdout) if p)
            self.last_push_mr_url, self.last_push_mr_iid = parse_mr_url_from_push_output(combined_output)

        return True, pushed, sha

    def cleanup(self) -> None:
        """Remove node_modules symlink and tear down git worktree cleanly."""
        if not self.worktree_path:
            return
        wt = self.worktree_path
        nm = wt / "node_modules"
        if nm.is_symlink():
            nm.unlink(missing_ok=True)
        if wt.exists():
            _run_git(self.repo_path, "worktree", "remove", "--force", str(wt), check=False)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
        _run_git(self.repo_path, "worktree", "prune", check=False)
        self.worktree_path = None
