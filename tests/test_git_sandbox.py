"""Tests for GitSandbox worktree isolation, commitlint formatting, and node_modules safety."""

import subprocess
from pathlib import Path

from bugfix_workflow.workspace.git_sandbox import (
    GitSandbox,
    format_commit_message,
    list_repo_branches,
    make_branch_name,
)


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)

    (repo / "src").mkdir()
    (repo / "src" / "App.vue").write_text("<template><div>ok</div></template>\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "dev"], check=True, capture_output=True)

    # Simulate node_modules in main repo
    nm = repo / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    return repo, bare


def test_format_commit_message_respects_commitlint() -> None:
    msg = format_commit_message("订单开票", "修复客户名称在编辑态未禁用问题", "HAFACTORY-101")
    assert msg.startswith("fix(订单开票): ")
    assert "HAFACTORY-101" in msg
    assert len(msg) <= 108

    long_msg = format_commit_message("超长模块名", "这是一个非常非常长的修复描述" * 10, "HAFACTORY-999")
    assert len(long_msg) <= 108
    assert long_msg.endswith("…")


def test_make_branch_name() -> None:
    assert make_branch_name("HAFACTORY-123", "abcdef123456") == "fix/HAFACTORY-123-abcdef"
    assert make_branch_name(None, "abcdef123456") == "fix/manual-abcdef12"


def test_worktree_dry_run_push_and_cleanup(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_remote(tmp_path)
    wt_root = tmp_path / "worktrees"

    sandbox = GitSandbox(repo, wt_root, base_branch="dev")
    wt = sandbox.create_worktree("run001", "fix/HAFACTORY-1-run001")
    assert (wt / "node_modules").is_symlink()

    # Edit source file inside worktree
    (wt / "src" / "App.vue").write_text("<template><div>fixed</div></template>\n", encoding="utf-8")
    changed = sandbox.get_changed_files()
    assert changed == ["src/App.vue"]
    diff = sandbox.get_diff()
    assert "fixed" in diff

    committed, pushed, sha = sandbox.commit_and_push("fix(app): 修复展示内容 (HAFACTORY-1)", dry_run=False)
    assert committed is True
    assert pushed is True
    assert sha

    # Verify branch reached bare remote
    branches = subprocess.run(
        ["git", "--git-dir", str(bare), "branch"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "fix/HAFACTORY-1-run001" in branches

    sandbox.cleanup()
    assert not wt.exists()
    # Main repo node_modules must remain intact
    assert (repo / "node_modules" / "pkg" / "index.js").is_file()


def test_list_repo_branches_and_reuse_checked_out_branch(tmp_path: Path) -> None:
    repo, bare = _init_repo_with_remote(tmp_path)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "zlq-dev-bug"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "zlq-dev-bug"], check=True, capture_output=True)

    # Record push options received by bare remote hook
    push_opts_log = tmp_path / "push_opts.log"
    subprocess.run(["git", "--git-dir", str(bare), "config", "receive.advertisePushOptions", "true"], check=True)
    hook = bare / "hooks" / "post-receive"
    hook.write_text(
        f"#!/bin/sh\n"
        f"env | grep '^GIT_PUSH_OPTION_' | sort > '{push_opts_log}' || true\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    branches, current = list_repo_branches(repo)
    assert current == "zlq-dev-bug"
    assert "zlq-dev-bug" in branches
    assert "dev" in branches

    wt_root = tmp_path / "worktrees"
    sandbox = GitSandbox(repo, wt_root, base_branch="dev")
    wt = sandbox.create_worktree("run-reuse", "zlq-dev-bug", reuse_existing=True)
    assert wt.is_dir()

    (wt / "src" / "App.vue").write_text("<template><div>reused-fixed</div></template>\n", encoding="utf-8")
    committed, pushed, sha = sandbox.commit_and_push(
        "fix(app): 复用分支提交",
        dry_run=False,
        mr_push_options={"target": "dev", "title": "fix(app): 复用分支提交"},
    )
    assert committed is True
    assert pushed is True
    assert sha

    # Bare remote zlq-dev-bug received the commit, and push options omitted remove_source_branch
    bare_log = subprocess.run(
        ["git", "--git-dir", str(bare), "log", "-1", "--pretty=%s", "zlq-dev-bug"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert bare_log == "fix(app): 复用分支提交"
    opts_text = push_opts_log.read_text(encoding="utf-8")
    assert "merge_request.create" in opts_text
    assert "merge_request.target=dev" in opts_text
    assert "merge_request.remove_source_branch" not in opts_text

    # Clean main repo fast-forwarded cleanly with empty status
    main_log = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--pretty=%s", "zlq-dev-bug"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert main_log == "fix(app): 复用分支提交"
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True).stdout.strip() == ""
    sandbox.cleanup()

    # Dirty main repo case: commit in detached worktree succeeds and preserves dirty workspace
    (repo / "src" / "App.vue").write_text("<template><div>dirty-local</div></template>\n", encoding="utf-8")
    sandbox2 = GitSandbox(repo, wt_root, base_branch="dev")
    wt2 = sandbox2.create_worktree("run-dirty", "zlq-dev-bug", reuse_existing=True)
    (wt2 / "src" / "App.vue").write_text("<template><div>second-fix</div></template>\n", encoding="utf-8")
    committed2, pushed2, sha2 = sandbox2.commit_and_push("fix(app): 第二次修复", dry_run=True)
    assert committed2 is True
    assert pushed2 is False
    assert sha2
    assert any("未提交改动" in w for w in sandbox2.warnings)
    assert "dirty-local" in (repo / "src" / "App.vue").read_text(encoding="utf-8")
    sandbox2.cleanup()
