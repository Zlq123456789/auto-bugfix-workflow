"""Ops subcommands for git worktree lifecycle, verification, and GitLab/Jira delivery."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Optional

import typer

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.cli.common import _report_progress, _resolve_cfg_for_ops
from bugfix_workflow.models import DeliverResult
from bugfix_workflow.workspace.git_sandbox import format_commit_message, make_branch_name


@cli_mod.ops_app.command("worktree-create")
def ops_worktree_create(
    run_id: Optional[str] = typer.Option(None, "--run-id", help="运行 ID，默认随机生成"),
    issue_key: Optional[str] = typer.Option(None, "--issue-key", help="Jira 单号，用于生成分支名"),
    branch: Optional[str] = typer.Option(None, "--branch", help="要复用的提交分支名；传 __new__ 或 --new-branch 则新建独立分支"),
    new_branch: bool = typer.Option(False, "--new-branch", help="强制基于基准分支新建独立 fix/... 分支"),
    base_branch: Optional[str] = typer.Option(None, "--base-branch", help="基准分支，默认读取配置"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="目标仓库路径（默认按 run_id 自动识别）"),
) -> None:
    """在隔离目录中创建 git worktree 并软链 node_modules（默认直接复用目标分支，不新建分支）。"""
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    rid = run_id or uuid.uuid4().hex[:12]
    requested = (branch or "").strip()
    if new_branch or requested == "__new__" or (not requested and not settings.target_commit_branch.strip()):
        target_branch = make_branch_name(issue_key, rid)
        reuse_existing = False
    else:
        target_branch = requested or settings.target_commit_branch.strip()
        reuse_existing = True

    base = base_branch or settings.target_base_branch
    action_text = f"基于已有分支 {target_branch} 创建隔离 worktree" if reuse_existing else f"正在创建隔离分支 {target_branch}"
    _report_progress(
        settings,
        run_id,
        stage_key="sandbox",
        stage_status="running",
        run_status="running",
        message=action_text,
    )
    sandbox = cli_mod.GitSandbox(settings.target_repo_path, settings.worktree_root, base)
    wt_path = sandbox.create_worktree(rid, target_branch, reuse_existing=reuse_existing)
    done_text = f"已基于 {target_branch} 创建隔离 worktree（复用分支）" if reuse_existing else f"已就绪隔离分支 {target_branch}"
    _report_progress(
        settings,
        run_id,
        stage_key="sandbox",
        stage_status="done",
        message=done_text,
        level="success",
    )

    typer.echo(
        json.dumps(
            {
                "run_id": rid,
                "worktree_path": str(wt_path),
                "branch_name": target_branch,
                "reuse_existing": reuse_existing,
                "base_branch": base,
                "warnings": sandbox.warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@cli_mod.ops_app.command("verify")
def ops_verify(
    worktree: Optional[Path] = typer.Option(None, "--worktree", help="可选 worktree 路径（未传则默认使用当前目标仓库目录）"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于同步流程图状态"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    typecheck: bool = typer.Option(
        False,
        "--typecheck/--no-typecheck",
        help="可选：运行全量 pnpm type:check（默认按 60-testing-review.mdc 关闭，仅跑变更文件定向 ESLint）",
    ),
    unit_test: bool = typer.Option(False, "--unit-test", help="运行 pnpm test:unit"),
) -> None:
    """按 60-testing-review.mdc 规则检查 worktree 或目标仓库变更文件（默认定向 ESLint，不跑全量 vue-tsc）。"""
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    effective_wt = (worktree or settings.target_repo_path).resolve()
    sandbox = cli_mod.GitSandbox.from_existing_worktree(settings.target_repo_path, effective_wt, base_branch=settings.target_base_branch)
    changed = sandbox.get_changed_files()
    diff_text = sandbox.get_diff()
    _report_progress(
        settings,
        run_id,
        stage_key="verify",
        stage_status="running",
        run_status="running",
        changed_files=changed,
        diff_text=diff_text,
        message=f"正在按开发规则定向校验 {len(changed)} 个变更文件（ESLint{' + 全量 vue-tsc' if typecheck else ''}）",
    )
    vr = cli_mod.run_verification(
        effective_wt,
        changed,
        run_typecheck=typecheck,
        run_unit_test=unit_test,
    )
    _report_progress(
        settings,
        run_id,
        stage_key="verify",
        stage_status="done" if vr.passed else "failed",
        message=vr.summary,
        level="success" if vr.passed else "warning",
        changed_files=changed,
        diff_text=diff_text,
        verify_result=vr,
    )
    payload = {
        "passed": vr.passed,
        "changed_files": changed,
        "summary": vr.summary,
        "checks": [c.model_dump() for c in vr.checks],
    }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    if not vr.passed:
        raise typer.Exit(code=1)


@cli_mod.ops_app.command("deliver")
def ops_deliver(
    worktree: Optional[Path] = typer.Option(None, "--worktree", help="可选 worktree 路径（未传则默认使用当前目标仓库目录）"),
    branch: str = typer.Option(..., "--branch", help="当前 worktree 分支名"),
    scope: str = typer.Option(..., "--scope", help="Conventional Commit 作用域，如 订单开票"),
    subject: str = typer.Option(..., "--subject", help="Conventional Commit 简要描述"),
    issue_key: Optional[str] = typer.Option(None, "--issue-key", help="可选 Jira 单号"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于同步流程图状态"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径（默认按 run_id 自动识别）"),
    mr_title: Optional[str] = typer.Option(None, "--mr-title", help="可选 GitLab MR 标题"),
    mr_desc_file: Optional[Path] = typer.Option(None, "--mr-desc-file", help="可选 MR 描述文件路径"),
    submit_mr: bool = typer.Option(False, "--submit-mr", help="推送分支并创建 GitLab MR"),
    post_jira_comment: bool = typer.Option(False, "--post-jira-comment", help="创建 MR 后回写 Jira 评论"),
    new_branch: bool = typer.Option(False, "--new-branch", help="标记当前为新建临时分支（MR 合并后允许删除源分支）"),
) -> None:
    """执行规范化提交，并根据 --submit-mr 决定仅本地提交或推送创建 GitLab MR。"""
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    effective_wt = (worktree or settings.target_repo_path).resolve()
    sandbox = cli_mod.GitSandbox.from_existing_worktree(
        settings.target_repo_path,
        effective_wt,
        branch_name=branch,
        base_branch=settings.target_base_branch,
        reuse_existing=(False if new_branch else None),
    )
    reuse_existing = sandbox.reuse_existing_branch
    changed = sandbox.get_changed_files()
    diff_text = sandbox.get_diff()
    _report_progress(
        settings,
        run_id,
        stage_key="deliver",
        stage_status="running",
        run_status="running",
        changed_files=changed,
        diff_text=diff_text,
        message=f"正在提交到本地分支 {branch} 并准备交付" if not submit_mr else f"正在提交并推送 {branch}",
    )
    commit_msg = format_commit_message(scope=scope, subject=subject, issue_key=issue_key)
    dry_run = not submit_mr
    use_api = settings.gitlab_use_api

    desc = subject
    if mr_desc_file and mr_desc_file.is_file():
        desc = mr_desc_file.read_text(encoding="utf-8")
    if issue_key:
        desc = f"Jira: {settings.jira_base_url.rstrip('/')}/browse/{issue_key}\n\n{desc}"
    final_title = (mr_title or commit_msg)[:108]

    mr_push_options: dict[str, str] | None = None
    if not dry_run and not use_api and branch != settings.target_base_branch:
        mr_push_options = {
            "target": settings.target_base_branch,
            "title": final_title,
            "description": desc,
        }

    committed, pushed, sha = sandbox.commit_and_push(
        commit_msg,
        dry_run=dry_run,
        mr_push_options=mr_push_options,
        reuse_existing=reuse_existing,
    )

    mr_url = ""
    mr_iid: int | None = None
    jira_commented = False

    if not dry_run and pushed:
        if use_api:
            if branch != settings.target_base_branch:
                if not settings.gitlab_configured:
                    typer.echo(json.dumps({"error": "当前设置为 GitLab API 模式，但未配置 GITLAB_PRIVATE_TOKEN。"}, ensure_ascii=False))
                    raise typer.Exit(code=1)
                with cli_mod.GitLabClient(settings) as gl:
                    mr_url, mr_iid = gl.create_or_update_merge_request(
                        source_branch=branch,
                        target_branch=settings.target_base_branch,
                        title=final_title,
                        description=desc,
                        remove_source_branch=not reuse_existing,
                    )
        else:
            mr_url = sandbox.last_push_mr_url
            mr_iid = sandbox.last_push_mr_iid

        if post_jira_comment and issue_key and mr_url and settings.jira_configured:
            with cli_mod.JiraClient(settings) as jira:
                jira.add_comment(
                    issue_key,
                    f"Antigravity 自动修复工作流已提交补丁并创建 MR：{mr_url}（分支 `{branch}`，提交 `{sha}`），请人工 Review。",
                )
            jira_commented = True

    res = DeliverResult(
        committed=committed,
        pushed=pushed,
        dry_run=dry_run,
        branch_name=branch,
        commit_sha=sha,
        commit_message=commit_msg,
        mr_url=mr_url,
        mr_iid=mr_iid,
        jira_commented=jira_commented,
    )
    _report_progress(
        settings,
        run_id,
        stage_key="deliver",
        stage_status="done",
        run_status="completed",
        level="success",
        changed_files=changed,
        diff_text=diff_text,
        deliver_result=res,
        message=f"已完成交付：{mr_url}" if mr_url else f"已完成本地提交到 {branch} ({sha}，Dry-Run 未推送)",
    )
    typer.echo(res.model_dump_json(indent=2))


@cli_mod.ops_app.command("worktree-cleanup")
def ops_worktree_cleanup(
    worktree: Path = typer.Option(..., "--worktree", help="要清理的 worktree 路径"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="可选运行 ID，用于识别目标仓库"),
    repo: Optional[Path] = typer.Option(None, "--repo", help="可选目标仓库路径"),
) -> None:
    """安全清理临时 worktree 及其 node_modules 软链。"""
    settings = _resolve_cfg_for_ops(cli_mod.get_settings(), run_id=run_id, repo=repo)
    sandbox = cli_mod.GitSandbox.from_existing_worktree(settings.target_repo_path, worktree, base_branch=settings.target_base_branch)
    sandbox.cleanup()
    typer.echo(json.dumps({"cleaned": str(worktree.resolve())}, ensure_ascii=False))
