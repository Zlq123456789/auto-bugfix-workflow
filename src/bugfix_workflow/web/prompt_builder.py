"""Prompt construction and node description helpers for AutoFlow."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from bugfix_workflow.config import ANTIGRAVITY_MODEL_OPTIONS, Settings
from bugfix_workflow.models import (
    AUTO_TEMPLATE_ID,
    DEFAULT_STAGE_META,
    BugInput,
    RunOptions,
    RunRecord,
    StageProgress,
)


def _resolve_model_label(model_id: str) -> str:
    if not model_id or model_id == "client_default":
        return "跟随客户端默认"
    for opt in ANTIGRAVITY_MODEL_OPTIONS:
        if opt["id"] == model_id:
            return re.sub(r"（[^）]*）$", "", opt["label"]).strip()
    return model_id


def _build_antigravity_prompt(
    run_id: str,
    bug: BugInput,
    issue_md_path: Path,
    saved_images: list[str],
    opts: RunOptions,
    default_commit_branch: str = "",
    stages: list[StageProgress] | None = None,
    *,
    project_name: str = "",
    target_repo_path: Path | None = None,
    template_id: str = "",
    template_name: str = "",
    plugin_root: Path | None = None,
) -> str:
    submit_flag = "--submit-mr" if opts.submit_mr else "不传 --submit-mr（仅本地提交和校验）"
    tc_flag = (
        "verify 时加 --typecheck 运行全量类型检查"
        if opts.run_typecheck
        else "按 60-testing-review.mdc 仅跑变更文件定向 ESLint（verify 默认不跑全量 vue-tsc；非前端项目则跑对应测试/检查）"
    )
    jira_comment_flag = "并在提 MR 后加 --post-jira-comment" if opts.post_jira_comment else ""
    is_git_repo = bool(target_repo_path and (target_repo_path / ".git").exists()) if target_repo_path is not None else True
    branch_choice = (opts.commit_branch or default_commit_branch).strip()

    is_auto_plan = template_id == AUTO_TEMPLATE_ID and not stages
    enabled_stages = [st for st in (stages or []) if st.enabled]
    has_stage_list = bool(enabled_stages) and not is_auto_plan
    has_sandbox = (
        not has_stage_list
        or any(
            st.key == "sandbox"
            or bool(
                re.search(
                    r"worktree-create|创建隔离环境|隔离分支|独立\s*worktree",
                    f"{st.label}\n{st.description}\n{st.instruction}",
                    re.IGNORECASE,
                )
            )
            for st in enabled_stages
        )
    )
    has_verify = not has_stage_list or any(
        st.key == "verify"
        or bool(re.search(r"代码校验|校验测试|结果校验|verify", f"{st.label}\n{st.description}\n{st.instruction}", re.IGNORECASE))
        for st in enabled_stages
    )
    has_deliver = not has_stage_list or any(
        st.trigger_mode != "manual"
        and (
            st.key == "deliver"
            or st.action_type in ("git_push", "git_merge")
            or bool(re.search(r"提交交付|自检交付|本地交付|deliver", f"{st.label}\n{st.description}\n{st.instruction}", re.IGNORECASE))
        )
        for st in enabled_stages
    )

    if not is_git_repo:
        branch_hint = f"当前目标目录（{target_repo_path}）暂未初始化 Git 仓库，请直接在项目目录内排查执行并调用 step-update 上报进度（无需 worktree-create）"
    elif not has_sandbox:
        branch_hint = (
            f"当前流程未包含隔离环境（worktree）节点，请直接在当前项目工作区（目标分支 "
            f"{branch_choice if branch_choice and branch_choice != '__new__' else '当前检出分支'}）执行以下步骤，不要调用 worktree-create 或 worktree-cleanup"
        )
    elif branch_choice == "__new__" or not branch_choice:
        branch_hint = "worktree-create 时加 --new-branch 创建独立分支，deliver 时传入对应 --branch 且加 --new-branch"
    else:
        branch_hint = f"worktree-create 时传 --branch {branch_choice} 直接复用已有分支（不要新建 fix/... 分支），deliver 时同样传 --branch {branch_choice}"
    img_hint = (
        "请用 read_file 查看以下截图：\n" + "\n".join(f"- {p}" for p in saved_images)
        if saved_images
        else "无附件截图。"
    )

    is_default_bugfix = (not template_id or template_id == "builtin_bugfix") and bug.source == "jira"
    custom_notes: list[str] = []
    manual_notes: list[str] = []
    for st in stages or []:
        if not st.enabled:
            custom_notes.append(f"- [跳过节点 {st.key} ({st.label})]")
            continue
        extra = st.instruction.strip() or st.description.strip()
        if st.trigger_mode == "manual":
            manual_notes.append(f"- [手动触发节点（严禁自动执行）] {st.key} / {st.label} ({st.action_type}): {extra}")
            continue
        default_inst = DEFAULT_STAGE_META.get(st.key, {}).get("instruction", "")
        if not is_default_bugfix or st.is_custom or (st.instruction and st.instruction != default_inst):
            custom_notes.append(f"- [{st.key} / {st.label} ({st.action_type})]: {extra}")
    rules_block = ""
    if is_auto_plan:
        rules_block = (
            "\n6. 动态流程规划要求（空模板自动生成模式）：\n"
            "- 当前未预设固定流程节点，请先结合任务目标、对话上下文与目标仓库情况，规划 3~7 个清晰步骤（例如 analyze/implement/verify 等，非代码任务可不含修改/分支节点）。\n"
            f"- 立即调用 `bugfix_ops.sh plan-set --run-id {run_id} --stages-json '[...]'`（或 MCP 工具 `set_run_stages`）将规划好的节点列表写入 AutoFlow 流程图，每个节点包含 `key`、`label`、`description`、`instruction`。\n"
            f"- 随后按你生成的节点 `key` 依次执行，并在每步开始/完成时调用 `step-update --run-id {run_id} --stage <key> --stage-status running|done|failed` 实时更新流程图。"
        )
    elif custom_notes:
        heading = "流程节点清单与规则（请严格按所选模板阶段推进并上报）：" if not is_default_bugfix else "流程节点附加规则（以用户在视图中配置的为准）："
        rules_block = f"\n6. {heading}\n" + "\n".join(custom_notes)
    if manual_notes:
        rules_block += (
            "\n以下节点已设为「手动触发」门禁，严禁在自动流程中代为执行（禁止自动调用 git push / deliver --submit-mr 或执行该节点动作）；"
            "前置自动步骤完成后请立即停止，并将该节点保持等待状态（或调用 step-update --stage <key> --stage-status waiting），"
            "等待用户在 AutoFlow 面板手动点击执行：\n"
            + "\n".join(manual_notes)
        )

    proj_desc = project_name or (target_repo_path.name if target_repo_path else "")
    repo_line = f"（目标项目：{proj_desc}，仓库路径：{target_repo_path}）" if target_repo_path else (f"（目标项目：{proj_desc}）" if proj_desc else "")
    tpl_line = f"（流程模板：{template_name}）" if template_name else ""
    skill_md = (plugin_root or (Path.home() / ".gemini/config/plugins/ha-auto-bugfix")) / "skills/ha-auto-bugfix/SKILL.md"
    step1_tail = "并根据本次任务内容先自动规划并写入流程节点后再执行。" if is_auto_plan else "并按所选流程模板的节点步骤执行。"
    ops_cmds = (
        ["step-update"]
        + (["worktree-create"] if has_sandbox else [])
        + (["verify"] if has_verify else [])
        + (["deliver"] if has_deliver else [])
    )
    if template_id == AUTO_TEMPLATE_ID:
        branch_rule_line = f"5. 若任务涉及修改代码，分支要求：{branch_hint}；交付要求：{submit_flag}，{tc_flag}{jira_comment_flag}。（纯分析/非代码修改任务可跳过 worktree 与交付。）{rules_block}\n"
    elif has_deliver:
        branch_rule_line = f"5. 分支要求：{branch_hint}；交付要求：{submit_flag}，{tc_flag}{jira_comment_flag}。{rules_block}\n"
    elif has_verify:
        branch_rule_line = f"5. 工作区与分支要求：{branch_hint}；校验要求：{tc_flag}。{rules_block}\n"
    else:
        branch_rule_line = f"5. 工作区与分支要求：{branch_hint}。{rules_block}\n"

    return (
        f"请立即执行 AutoFlow 工作流任务（run_id={run_id}）{repo_line}{tpl_line}：\n"
        f"1. 首先用 read_file 读取 {skill_md} 了解工作流脚本规范，{step1_tail}\n"
        f"2. 读取任务详情文件：{issue_md_path}；规范按需加载：先读目标项目 GEMINI.md（若存在），再仅按本次改动涉及的组件/范围读取匹配的 .cursor/rules/*.mdc（避免全量读取无关规则）。\n"
        f"3. {img_hint}\n"
        f"4. 执行过程中在关键节点（{'、'.join(ops_cmds)}）传入 `--run-id {run_id}` 同步 AutoFlow 流程图与 Diff；"
        f"相邻轻节点可用 `--done-stages` 或单条 shell 命令合并上报；明确的小改动直接聚焦业务代码最小修复，避免深挖第三方 node_modules 源码。\n"
        f"{branch_rule_line}"
        f"7. 任务标题：{bug.issue_key + ' - ' if bug.issue_key else ''}{bug.title}"
    )


def derive_node_description(
    action_type: str,
    params: dict[str, Any],
    instruction: str,
    rec: RunRecord,
    run_cfg: Settings,
    fallback: str = "自定义规则 / 任务",
) -> str:
    inst_line = (instruction or "").strip().splitlines()[0] if (instruction or "").strip() else ""
    if action_type == "git_push":
        br = str(params.get("branch") or "").strip()
        return f"推送分支 {br} 到 origin" if br else "推送当前任务分支到 origin"
    if action_type == "git_merge":
        src = str(params.get("source_branch") or rec.options.commit_branch or run_cfg.target_commit_branch)
        tgt = str(params.get("target_branch") or "")
        return f"合并 {src} → {tgt or '目标分支'}"
    if action_type == "shell_cmd":
        cmd = str(params.get("command") or inst_line)
        return f"命令: {cmd[:36]}" if cmd else "执行自定义命令"
    return inst_line[:44] if inst_line else fallback


def rebuild_run_prompt(rec: RunRecord, run_cfg: Settings, project_name: str) -> None:
    run_dir = (run_cfg.runs_dir / rec.run_id).resolve()
    issue_md_path = run_dir / "issue.md"
    saved_images = [str(run_dir / "attachments" / name) for name in rec.attachments]
    rec.antigravity_prompt = _build_antigravity_prompt(
        rec.run_id,
        rec.bug,
        issue_md_path,
        saved_images,
        rec.options,
        default_commit_branch=run_cfg.target_commit_branch,
        stages=rec.stages,
        project_name=project_name or run_cfg.target_repo_path.name,
        target_repo_path=run_cfg.target_repo_path,
        template_id=rec.template_id,
        template_name=rec.template_name,
        plugin_root=run_cfg.plugin_root,
    )
