"""View-driven per-node execution engine for editable workflow nodes."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Callable

from bugfix_workflow.config import ANTIGRAVITY_MODEL_OPTIONS, Settings
from bugfix_workflow.integrations.antigravity_client import (
    AntigravityClient,
    AntigravityClientError,
)
from bugfix_workflow.models import DeliverResult, RunRecord, StageProgress
from bugfix_workflow.project_context import ProjectContext, resolve_effective_settings
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.workspace.git_sandbox import (
    GitSandbox,
    parse_mr_url_from_push_output,
)

_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate_branch_name(name: str, label: str = "分支名") -> str:
    """Ensure a branch name is safe to pass to git without flags or traversal."""
    clean = (name or "").strip()
    if (
        not clean
        or clean == "__new__"
        or clean.startswith("-")
        or ".." in clean
        or not _BRANCH_RE.match(clean)
    ):
        raise ValueError(f"无效的{label}: {name!r}")
    return clean


def _resolve_model_label(model_id: str) -> str:
    for opt in ANTIGRAVITY_MODEL_OPTIONS:
        if opt["id"] == model_id:
            return opt["label"].replace("（推荐 / 默认）", "")
    return model_id


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )


def _format_cmd_output(cmd: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    out = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    return f"$ {' '.join(cmd)} (rc={proc.returncode})\n{out}".strip()


def build_node_ai_prompt(cfg: Settings, rec: RunRecord, stage: StageProgress) -> str:
    """Build a focused Antigravity execution prompt for a single workflow node."""
    run_dir = (cfg.runs_dir / rec.run_id).resolve()
    issue_md_path = run_dir / "issue.md"
    saved_images = [str(run_dir / "attachments" / name) for name in rec.attachments]
    is_git_repo = (cfg.target_repo_path / ".git").exists()
    branch = (
        (rec.deliver_result.branch_name if rec.deliver_result else "")
        or rec.options.commit_branch
        or cfg.target_commit_branch
    ).strip()
    branch_desc = (
        f"目标提交分支：{branch}，MR 目标分支：{cfg.target_base_branch}"
        if is_git_repo
        else "非 Git 仓库，直接工作区执行"
    )

    img_hint = (
        "附件截图：\n" + "\n".join(f"- {p}" for p in saved_images)
        if saved_images
        else "无附件截图。"
    )
    changed_hint = ", ".join(rec.changed_files) if rec.changed_files else "暂无"
    rule_text = stage.instruction.strip() or stage.description.strip() or stage.label
    ops_script = cfg.plugin_root / "skills" / "ha-auto-bugfix" / "scripts" / "bugfix_ops.sh"
    other_enabled = [s for s in rec.stages if s.enabled and s.key != stage.key]
    will_complete = all(s.status in ("done", "skipped") for s in other_enabled)
    run_status_arg = " --run-status completed" if will_complete else ""

    return (
        f"请执行指定流程节点任务（run_id={rec.run_id}，节点={stage.key} / {stage.label}）：\n"
        f"1. 仓库路径：{cfg.target_repo_path}（{branch_desc}）\n"
        f"2. 任务单据：{rec.bug.issue_key or rec.run_id} - {rec.bug.title}\n"
        f"   单据文件：{issue_md_path}\n"
        f"   当前已改动文件：{changed_hint}\n"
        f"   {img_hint}\n"
        f"3. 节点任务与规则要求：\n{rule_text}\n"
        f"4. 开始前请先运行：\n"
        f"   {ops_script} step-update "
        f"--run-id {rec.run_id} --stage {stage.key} --stage-status running --message \"正在执行 {stage.label}\"\n"
        f"5. 完成后请务必上报结果（并附简要输出日志）：\n"
        f"   {ops_script} step-update "
        f"--run-id {rec.run_id} --stage {stage.key} --stage-status done{run_status_arg} --message \"{stage.label} 已完成\" --output-log \"<执行结果摘要>\""
    )


def _run_git_push_with_meta(
    cfg: Settings, rec: RunRecord, stage: StageProgress
) -> tuple[bool, str, str, DeliverResult | None]:
    """Commit (if auto_commit enabled and changes exist) and push target branch to origin."""
    repo = cfg.target_repo_path.resolve()
    if not (repo / ".git").exists():
        return False, f"目标路径不是 Git 仓库: {repo}", "", None

    opt_branch = "" if rec.options.commit_branch == "__new__" else rec.options.commit_branch
    raw_branch = (
        str(stage.params.get("branch") or "")
        or (rec.deliver_result.branch_name if rec.deliver_result else "")
        or opt_branch
        or cfg.target_commit_branch
    ).strip()
    try:
        branch = validate_branch_name(raw_branch, "推送分支")
    except ValueError as exc:
        return False, str(exc), str(exc), None

    logs: list[str] = []
    auto_commit = bool(stage.params.get("auto_commit", False))

    if auto_commit:
        head_proc = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo)
        current_head = head_proc.stdout.strip()
        if current_head != branch:
            msg = f"自动提交跳过：主仓库当前在 {current_head}，与目标推送分支 {branch} 不一致。"
            return False, msg, msg, None

        status_proc = _run_cmd(["git", "status", "--porcelain=v1", "-uall"], repo)
        changed: list[str] = []
        for line in status_proc.stdout.splitlines():
            if not line.strip():
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            path_part = path_part.strip('"')
            if path_part == "node_modules" or path_part.startswith("node_modules/"):
                continue
            changed.append(path_part)

        if changed:
            add_proc = _run_cmd(["git", "add", "--", *changed], repo)
            logs.append(_format_cmd_output(["git", "add", "--", *changed], add_proc))
            if add_proc.returncode != 0:
                return False, "git add 失败", "\n".join(logs), None

            commit_msg = (
                str(stage.params.get("commit_message") or "").strip()
                or stage.instruction.strip()
                or f"fix: {rec.bug.title[:60]}"
            ).splitlines()[0][:108]
            commit_proc = _run_cmd(["git", "commit", "-m", commit_msg], repo)
            logs.append(_format_cmd_output(["git", "commit", "-m", commit_msg], commit_proc))
            if commit_proc.returncode != 0:
                return False, "git commit 失败", "\n".join(logs), None
        else:
            logs.append("工作区无未提交改动，直接推送已有提交。")

    ref_check = _run_cmd(["git", "rev-parse", "--verify", f"refs/heads/{branch}"], repo)
    if ref_check.returncode != 0:
        msg = f"本地不存在分支 {branch}，无法推送。"
        return False, msg, "\n".join([*logs, msg]), None

    push_cmd = ["git", "push", "origin", f"refs/heads/{branch}:refs/heads/{branch}"]
    create_mr = bool(stage.params.get("create_mr", False))
    mr_target = (str(stage.params.get("mr_target") or cfg.target_base_branch or "dev")).strip()
    if create_mr and mr_target and mr_target != branch:
        try:
            clean_target = validate_branch_name(mr_target, "MR 目标分支")
        except ValueError as exc:
            return False, str(exc), str(exc), None
        mr_title = (
            str(stage.params.get("mr_title") or "").strip()
            or f"fix: {rec.bug.issue_key + ' ' if rec.bug.issue_key else ''}{rec.bug.title}"
        )[:108]
        push_cmd.extend(
            [
                "-o",
                "merge_request.create",
                "-o",
                f"merge_request.target={clean_target}",
                "-o",
                f"merge_request.title={mr_title}",
            ]
        )

    push_proc = _run_cmd(push_cmd, repo)
    logs.append(_format_cmd_output(push_cmd, push_proc))
    if push_proc.returncode != 0:
        return False, f"推送分支 {branch} 失败", "\n".join(logs), None

    mr_url, mr_iid = parse_mr_url_from_push_output(f"{push_proc.stdout}\n{push_proc.stderr}")
    summary = f"已推送 {branch} 到 origin" + (f"（MR: {mr_url}）" if mr_url else "")
    if rec.deliver_result is not None:
        update_fields: dict[str, object] = {
            "pushed": True,
            "dry_run": False,
            "branch_name": branch,
        }
        if mr_url:
            update_fields["mr_url"] = mr_url
        if mr_iid is not None:
            update_fields["mr_iid"] = mr_iid
        deliver_res = rec.deliver_result.model_copy(update=update_fields)
    else:
        deliver_res = DeliverResult(
            committed=auto_commit,
            pushed=True,
            dry_run=False,
            branch_name=branch,
            mr_url=mr_url,
            mr_iid=mr_iid,
        )
    return True, summary, "\n".join(logs), deliver_res


def execute_git_push_node(cfg: Settings, rec: RunRecord, stage: StageProgress) -> tuple[bool, str, str]:
    """Commit (if auto_commit enabled and changes exist) and push target branch to origin."""
    ok, summary, log_text, _ = _run_git_push_with_meta(cfg, rec, stage)
    return ok, summary, log_text


def execute_git_merge_node(cfg: Settings, rec: RunRecord, stage: StageProgress) -> tuple[bool, str, str]:
    """Merge source_branch into target_branch inside an isolated temporary worktree."""
    repo = cfg.target_repo_path.resolve()
    if not (repo / ".git").exists():
        return False, f"目标路径不是 Git 仓库: {repo}", ""

    raw_source = (
        str(stage.params.get("source_branch") or "")
        or (rec.deliver_result.branch_name if rec.deliver_result else "")
        or rec.options.commit_branch
        or cfg.target_commit_branch
    ).strip()

    raw_target = str(stage.params.get("target_branch") or "").strip()
    if not raw_target and stage.instruction:
        match = re.search(r"(?:合并到|合入|merge\s+into|to)\s*([A-Za-z0-9._/-]+)", stage.instruction, re.IGNORECASE)
        if match:
            raw_target = match.group(1)

    try:
        source_branch = validate_branch_name(raw_source, "源分支")
        target_branch = validate_branch_name(raw_target, "目标合并分支")
    except ValueError as exc:
        return False, str(exc), str(exc)

    if source_branch == target_branch:
        msg = f"源分支与目标分支相同 ({source_branch})，无需合并。"
        return False, msg, msg

    logs: list[str] = []
    has_origin = bool(_run_cmd(["git", "remote"], repo).stdout.strip())
    if has_origin:
        for br in (source_branch, target_branch):
            fp = _run_cmd(["git", "fetch", "origin", br], repo)
            if fp.returncode == 0:
                logs.append(_format_cmd_output(["git", "fetch", "origin", br], fp))

    def _pick_newest_ref(branch_name: str) -> str | None:
        lref = f"refs/heads/{branch_name}"
        rref = f"refs/remotes/origin/{branch_name}"
        has_l = _run_cmd(["git", "rev-parse", "--verify", lref], repo).returncode == 0
        has_r = _run_cmd(["git", "rev-parse", "--verify", rref], repo).returncode == 0
        if has_l and has_r:
            anc = _run_cmd(["git", "merge-base", "--is-ancestor", lref, rref], repo)
            return rref if anc.returncode == 0 else branch_name
        if has_l:
            return branch_name
        if has_r:
            return rref
        return None

    source_ref = _pick_newest_ref(source_branch)
    target_ref = _pick_newest_ref(target_branch)
    if not source_ref:
        msg = f"未找到源分支 {source_branch}（本地与 origin 均不存在）。"
        return False, msg, "\n".join([*logs, msg])
    if not target_ref:
        msg = f"未找到目标分支 {target_branch}（本地与 origin 均不存在）。"
        return False, msg, "\n".join([*logs, msg])

    cfg.worktree_root.mkdir(parents=True, exist_ok=True)
    merge_wt = (cfg.worktree_root / f"merge-{rec.run_id}-{uuid.uuid4().hex[:6]}").resolve()
    push_after_merge = bool(stage.params.get("push_after_merge", True))

    try:
        add_proc = _run_cmd(["git", "worktree", "add", "--detach", str(merge_wt), target_ref], repo)
        logs.append(_format_cmd_output(["git", "worktree", "add", "--detach", str(merge_wt), target_ref], add_proc))
        if add_proc.returncode != 0:
            return False, f"创建临时合并 worktree 失败: {target_branch}", "\n".join(logs)

        merge_cmd = ["git", "merge", "--no-edit", source_ref]
        merge_proc = _run_cmd(merge_cmd, merge_wt)
        logs.append(_format_cmd_output(merge_cmd, merge_proc))
        if merge_proc.returncode != 0:
            conflicts = _run_cmd(["git", "diff", "--name-only", "--diff-filter=U"], merge_wt).stdout.strip()
            _run_cmd(["git", "merge", "--abort"], merge_wt)
            conflict_note = f"\n冲突文件:\n{conflicts}" if conflicts else ""
            return False, f"合并 {source_branch} -> {target_branch} 发生冲突，已中止", "\n".join(logs) + conflict_note

        merged_sha = _run_cmd(["git", "rev-parse", "HEAD"], merge_wt).stdout.strip()

        # Sync local target branch safely without breaking checked-out worktrees
        sandbox_helper = GitSandbox(repo, cfg.worktree_root, base_branch=cfg.target_base_branch)
        sandbox_helper._sync_local_branch_ref(target_branch, merged_sha)
        if sandbox_helper.warnings:
            logs.extend(sandbox_helper.warnings)

        if push_after_merge and has_origin:
            push_cmd = ["git", "push", "origin", f"HEAD:refs/heads/{target_branch}"]
            push_proc = _run_cmd(push_cmd, merge_wt)
            logs.append(_format_cmd_output(push_cmd, push_proc))
            if push_proc.returncode != 0:
                return False, f"合并成功但推送 {target_branch} 失败", "\n".join(logs)

        summary = (
            f"已将 {source_branch} 合并到 {target_branch}（{merged_sha[:8]}）"
            + (" 并推送到 origin" if push_after_merge and has_origin else "（仅本地）")
        )
        return True, summary, "\n".join(logs)
    finally:
        if merge_wt.exists():
            _run_cmd(["git", "worktree", "remove", "--force", str(merge_wt)], repo)
            if merge_wt.exists():
                shutil.rmtree(merge_wt, ignore_errors=True)
        _run_cmd(["git", "worktree", "prune"], repo)


def execute_shell_cmd_node(cfg: Settings, _rec: RunRecord, stage: StageProgress) -> tuple[bool, str, str]:
    """Execute a user-specified shell command inside target_repo_path."""
    cmd = (str(stage.params.get("command") or "") or stage.instruction or "").strip()
    if not cmd:
        return False, "命令内容为空，请填写要执行的 Shell 命令。", ""
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(cfg.target_repo_path.resolve()),
        capture_output=True,
        text=True,
        timeout=120,
        encoding="utf-8",
        errors="replace",
    )
    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    log_text = f"$ {cmd} (rc={proc.returncode})\n{combined}".strip()[-8000:]
    ok = proc.returncode == 0
    return ok, f"命令执行{'成功' if ok else f'失败 (rc={proc.returncode})'}", log_text


def _dispatch_ai_stage(
    cfg: Settings,
    runner: WorkflowRunner,
    rec: RunRecord,
    stage: StageProgress,
    *,
    execution_mode: str,
    model: str,
    make_ag_client: Callable[[], AntigravityClient],
) -> tuple[RunRecord, bool]:
    """Execute or queue a single ai_task stage. Returns (updated_record, started_async)."""
    prompt = build_node_ai_prompt(cfg, rec, stage)
    if execution_mode == "web":
        ag_client = make_ag_client()
        if ag_client.is_available:
            chosen_model = (model or rec.options.model or cfg.antigravity_model or "gemini-4-neon-high").strip()
            try:
                conv_id = ag_client.create_conversation(
                    title=f"{rec.bug.issue_key or rec.run_id} · {stage.label}",
                    prompt_text=prompt,
                    tags=["auto-bugfix", f"run:{rec.run_id}", f"node:{stage.key}"],
                    model=chosen_model,
                    project_id=cfg.antigravity_target_project_id or None,
                )
                updated = runner.update_run_progress(
                    rec.run_id,
                    stage_key=stage.key,
                    stage_status="running",
                    run_status="running",
                    level="info",
                    model_source="web",
                    model_label=_resolve_model_label(chosen_model),
                    message=f"已向 Antigravity 派发节点「{stage.label}」（会话 {conv_id[:8]}）",
                    output_log=prompt,
                )
                return updated or rec, True
            except AntigravityClientError as exc:
                updated = runner.update_run_progress(
                    rec.run_id,
                    stage_key=stage.key,
                    stage_status="waiting",
                    level="warning",
                    message=f"自动派发节点「{stage.label}」失败，已生成可执行指令：{exc}",
                    output_log=prompt,
                )
                return updated or rec, False

    updated = runner.update_run_progress(
        rec.run_id,
        stage_key=stage.key,
        stage_status="waiting",
        run_status="ready" if rec.status in ("completed", "handoff", "failed") else None,
        level="info",
        model_source="client",
        model_label="跟随客户端当前模型",
        message=f"节点「{stage.label}」已生成客户端执行指令，请在详情抽屉复制或在 Antigravity 会话中执行。",
        output_log=prompt,
    )
    return updated or rec, False


def _run_deterministic_sequence(
    cfg: Settings,
    runner: WorkflowRunner,
    run_id: str,
    queue_keys: list[str],
    *,
    execution_mode: str,
    model: str,
    make_ag_client: Callable[[], AntigravityClient],
) -> None:
    for idx, key in enumerate(queue_keys):
        latest = runner.get_run(run_id)
        if not latest:
            return
        stage = next((s for s in latest.stages if s.key == key), None)
        if not stage or not stage.enabled:
            continue

        if stage.action_type == "ai_task":
            _dispatch_ai_stage(
                cfg,
                runner,
                latest,
                stage,
                execution_mode=execution_mode,
                model=model,
                make_ag_client=make_ag_client,
            )
            return

        if idx > 0:
            runner.update_run_progress(
                run_id,
                stage_key=stage.key,
                stage_status="running",
                run_status="running",
                level="info",
                message=f"正在执行节点「{stage.label}」...",
            )

        deliver_res: DeliverResult | None = None
        try:
            if stage.action_type == "git_push":
                ok, summary, log_text, deliver_res = _run_git_push_with_meta(cfg, latest, stage)
            elif stage.action_type == "git_merge":
                ok, summary, log_text = execute_git_merge_node(cfg, latest, stage)
            else:
                ok, summary, log_text = execute_shell_cmd_node(cfg, latest, stage)
        except Exception as exc:  # noqa: BLE001
            ok, summary, log_text = False, f"节点执行异常: {exc}", str(exc)

        is_last = key == queue_keys[-1]
        final_run_status = "completed" if (ok and is_last) else ("failed" if not ok else None)
        runner.update_run_progress(
            run_id,
            stage_key=stage.key,
            stage_status="done" if ok else "failed",
            run_status=final_run_status,
            level="success" if ok else "error",
            message=summary,
            deliver_result=deliver_res if ok else None,
            output_log=log_text,
            error=summary if not ok else None,
        )
        if not ok:
            return


def run_node_chain(
    cfg: Settings,
    runner: WorkflowRunner,
    run_id: str,
    node_key: str,
    *,
    continue_after: bool = False,
    execution_mode: str = "web",
    model: str = "",
    make_ag_client: Callable[[], AntigravityClient] | None = None,
) -> RunRecord | None:
    """Execute one workflow node (or a chain starting from node_key)."""
    rec = runner.get_run(run_id)
    if not rec:
        return None
    if rec.project_id or rec.repo_path:
        cfg, _, _ = resolve_effective_settings(
            cfg,
            ProjectContext(
                project_id=rec.project_id,
                project_name=rec.project_name,
                repo_path=rec.repo_path,
            ),
            runs_dir=runner.runs_dir,
        )
    ag_factory = make_ag_client or AntigravityClient

    start_idx = next((idx for idx, s in enumerate(rec.stages) if s.key == node_key), -1)
    if start_idx < 0:
        raise ValueError(f"未找到节点: {node_key}")

    target_stage = rec.stages[start_idx]
    if not target_stage.enabled:
        updated = runner.update_run_progress(
            run_id,
            stage_key=target_stage.key,
            stage_status="skipped",
            level="warning",
            message=f"节点「{target_stage.label}」已被禁用，已跳过。",
        )
        return updated

    if target_stage.action_type == "ai_task":
        updated, _ = _dispatch_ai_stage(
            cfg,
            runner,
            rec,
            target_stage,
            execution_mode=execution_mode,
            model=model,
            make_ag_client=ag_factory,
        )
        return updated

    if continue_after:
        queue_keys = [target_stage.key]
        for s in rec.stages[start_idx + 1:]:
            if not s.enabled:
                continue
            if s.trigger_mode == "manual":
                break
            queue_keys.append(s.key)
    else:
        queue_keys = [target_stage.key]

    marked = runner.update_run_progress(
        run_id,
        stage_key=target_stage.key,
        stage_status="running",
        run_status="running",
        level="info",
        message=f"准备执行节点「{target_stage.label}」...",
    )

    thread = threading.Thread(
        target=_run_deterministic_sequence,
        args=(cfg, runner, run_id, queue_keys),
        kwargs={
            "execution_mode": execution_mode,
            "model": model,
            "make_ag_client": ag_factory,
        },
        name=f"node-exec-{run_id}-{node_key}",
        daemon=True,
    )
    thread.start()
    return marked or rec
