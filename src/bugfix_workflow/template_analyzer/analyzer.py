"""Static workflow template impact analysis and residual-reference cleanup."""

from __future__ import annotations

import re
from typing import Any, Callable, Literal

from bugfix_workflow.models import StageProgress
from bugfix_workflow.template_analyzer.models import (
    RemovedStageRef,
    StageRewriteSuggestion,
    TemplateImpactItem,
    TemplateImpactReport,
)
from bugfix_workflow.template_analyzer.rewriters import (
    _DELIVER_STAGE_RE,
    _INTAKE_STAGE_RE,
    _PATCH_STAGE_RE,
    _SANDBOX_REF_RE,
    _SANDBOX_STAGE_RE,
    _VERIFY_STAGE_RE,
    _extract_custom_terms,
    _has_capability,
    _normalize_hardcoded_run_id,
    _stage_text,
    _strip_custom_term,
    _strip_intake_refs,
    _strip_patch_refs,
    _strip_sandbox_refs,
    _strip_verify_refs,
)


def _mark_stage(rewrite_acc: dict[str, dict[str, Any]], key: str, terms: list[str], reason: str) -> None:
    entry = rewrite_acc[key]
    for t in terms:
        if t and t not in entry["matched_terms"]:
            entry["matched_terms"].append(t)
    if reason and reason not in entry["reasons"]:
        entry["reasons"].append(reason)


def _rewrite_entry_fields(
    entry: dict[str, Any],
    strip_fn: Callable[[str], tuple[str, list[str]]],
    *,
    include_params: bool = False,
) -> list[str]:
    d_new, d_terms = strip_fn(entry["desc"])
    i_new, i_terms = strip_fn(entry["inst"])
    p_terms: list[str] = []
    p_new = dict(entry["params"])
    if include_params:
        for pk, pv in list(p_new.items()):
            if isinstance(pv, str):
                pv_new, pv_matched = strip_fn(pv)
                if pv_matched:
                    p_new[pk] = pv_new
                    p_terms.extend(pv_matched)
    all_terms = d_terms + i_terms + p_terms
    if all_terms:
        entry["desc"] = d_new
        entry["inst"] = i_new
        if include_params:
            entry["params"] = p_new
    return all_terms


def _check_sandbox_impact(
    enabled_stages: list[StageProgress],
    rewrite_acc: dict[str, dict[str, Any]],
    impacts: list[TemplateImpactItem],
    *,
    has_sandbox: bool,
    sandbox_removed: bool,
) -> None:
    if has_sandbox:
        return
    sandbox_affected: list[str] = []
    has_cli_worktree_flag = False
    for st in enabled_stages:
        all_terms = _rewrite_entry_fields(rewrite_acc[st.key], _strip_sandbox_refs, include_params=True)
        if all_terms:
            sandbox_affected.append(st.key)
            if any(t in ("--worktree", "worktree-cleanup", "worktree-create") for t in all_terms):
                has_cli_worktree_flag = True
            _mark_stage(rewrite_acc, st.key, all_terms, "流程已无隔离环境节点，移除 worktree 依赖并改为当前工作区")

    if sandbox_affected:
        impacts.append(
            TemplateImpactItem(
                severity="high" if has_cli_worktree_flag else "warning",
                category="dependency",
                title="缺失「隔离环境 / Worktree」节点，后续步骤仍引用 worktree",
                detail=(
                    "当前流程已不包含创建隔离环境（worktree-create）步骤，但仍有 "
                    f"{len(sandbox_affected)} 个节点引用了 worktree / --worktree / worktree-cleanup。"
                    "执行时若传入不存在的 --worktree 或执行 worktree-cleanup 可能导致命令失败或误操作；"
                    "建议清理为直接在当前工作区执行。"
                ),
                affected_stage_keys=sandbox_affected,
                source_node="sandbox",
            )
        )
    elif sandbox_removed:
        impacts.append(
            TemplateImpactItem(
                severity="info",
                category="dependency",
                title="流程将在当前工作区直接执行（无隔离环境）",
                detail="未包含隔离环境节点时，后续修改、校验与交付将直接在目标项目当前分支工作区内进行，不会创建或清理独立 worktree。",
                affected_stage_keys=[],
                source_node="sandbox",
            )
        )


def _check_custom_residual_refs(
    enabled_stages: list[StageProgress],
    custom_targets: list[RemovedStageRef],
    rewrite_acc: dict[str, dict[str, Any]],
    impacts: list[TemplateImpactItem],
) -> None:
    for rem in custom_targets:
        terms = _extract_custom_terms(rem, enabled_stages)
        if not terms:
            continue
        affected_for_rem: list[str] = []
        for st in enabled_stages:
            entry = rewrite_acc[st.key]
            matched_here: list[str] = []
            for term in terms:
                is_key = term == rem.key
                new_desc, hit_d = _strip_custom_term(entry["desc"], term, is_key=is_key)
                new_inst, hit_i = _strip_custom_term(entry["inst"], term, is_key=is_key)
                hit_p = False
                new_params = dict(entry["params"])
                for pk, pv in list(new_params.items()):
                    if isinstance(pv, str):
                        pv_new, hp = _strip_custom_term(pv, term, is_key=is_key)
                        if hp:
                            new_params[pk] = pv_new
                            hit_p = True
                if hit_d or hit_i or hit_p:
                    entry["desc"] = new_desc
                    entry["inst"] = new_inst
                    entry["params"] = new_params
                    matched_here.append(term)
            if matched_here:
                affected_for_rem.append(st.key)
                _mark_stage(
                    rewrite_acc,
                    st.key,
                    matched_here,
                    f"清理对已删除/禁用节点「{rem.label or rem.key}」的引用",
                )
        if affected_for_rem:
            impacts.append(
                TemplateImpactItem(
                    severity="warning",
                    category="residual_ref",
                    title=f"其他节点仍引用了已删除/禁用节点「{rem.label or rem.key}」",
                    detail=f"共 {len(affected_for_rem)} 个节点的说明或参数中仍包含「{rem.label or rem.key}」相关字样，可一键清理。",
                    affected_stage_keys=affected_for_rem,
                    source_node=rem.key,
                )
            )


def _check_stage_order_and_hygiene(
    enabled_stages: list[StageProgress],
    rewrite_acc: dict[str, dict[str, Any]],
    impacts: list[TemplateImpactItem],
) -> None:
    pos_map = {st.key: idx for idx, st in enumerate(enabled_stages)}
    if "patch" in pos_map and "verify" in pos_map and pos_map["verify"] < pos_map["patch"]:
        impacts.append(
            TemplateImpactItem(
                severity="high",
                category="order",
                title="节点顺序异常：校验节点位于修改节点之前",
                detail="当前「校验」排在「修改」之前，建议上移/下移节点调整为先修改后校验。",
                affected_stage_keys=["verify", "patch"],
            )
        )
    if "patch" in pos_map and "deliver" in pos_map and pos_map["deliver"] < pos_map["patch"]:
        impacts.append(
            TemplateImpactItem(
                severity="high",
                category="order",
                title="节点顺序异常：交付节点位于修改节点之前",
                detail="当前「交付」排在「修改」之前，可能导致在改动完成前就执行提交。",
                affected_stage_keys=["deliver", "patch"],
            )
        )
    if "verify" in pos_map and "deliver" in pos_map and pos_map["deliver"] < pos_map["verify"]:
        impacts.append(
            TemplateImpactItem(
                severity="warning",
                category="order",
                title="节点顺序提示：交付节点位于校验节点之前",
                detail="当前「交付」在「校验」之前执行，建议调整顺序确保先校验再交付。",
                affected_stage_keys=["deliver", "verify"],
            )
        )

    hardcoded_run_id_stages: list[str] = []
    for st in enabled_stages:
        entry = rewrite_acc[st.key]
        d_new, hit_d = _normalize_hardcoded_run_id(entry["desc"])
        i_new, hit_i = _normalize_hardcoded_run_id(entry["inst"])
        hit_p = False
        p_new = dict(entry["params"])
        for pk, pv in list(p_new.items()):
            if isinstance(pv, str):
                pv_new, hp = _normalize_hardcoded_run_id(pv)
                if hp:
                    p_new[pk] = pv_new
                    hit_p = True
        if hit_d or hit_i or hit_p:
            hardcoded_run_id_stages.append(st.key)
            entry["desc"] = d_new
            entry["inst"] = i_new
            entry["params"] = p_new
            _mark_stage(rewrite_acc, st.key, ["--run-id <旧任务ID>"], "将写死的历史 --run-id 替换为通用占位符 <run_id>")

    if hardcoded_run_id_stages:
        impacts.append(
            TemplateImpactItem(
                severity="warning",
                category="hygiene",
                title="节点包含写死的历史任务 --run-id",
                detail="模板复用时会为每个新任务生成新的 run_id，写死的历史 --run-id 可能导致状态同步到旧任务。",
                affected_stage_keys=hardcoded_run_id_stages,
            )
        )


def analyze_template_impact(
    stages: list[StageProgress],
    removed_stages: list[RemovedStageRef] | None = None,
) -> TemplateImpactReport:
    """Analyze how deleted or disabled nodes impact remaining stages and propose clean rewrites."""
    removed_list = list(removed_stages or [])
    enabled_stages = [st for st in stages if st.enabled is not False]
    disabled_stages = [st for st in stages if st.enabled is False]

    impacts: list[TemplateImpactItem] = []
    removed_or_missing: list[dict[str, str]] = []
    seen_missing_keys: set[str] = set()

    def _register_missing(key: str, label: str, reason: str) -> None:
        if key in seen_missing_keys:
            return
        seen_missing_keys.add(key)
        removed_or_missing.append({"key": key, "label": label, "reason": reason})

    for rem in removed_list:
        _register_missing(rem.key, rem.label or rem.key, "已从模板删除")
    for dis in disabled_stages:
        _register_missing(dis.key, dis.label or dis.key, "当前已禁用")

    has_sandbox = _has_capability(enabled_stages, "sandbox", _SANDBOX_STAGE_RE)
    has_intake = _has_capability(enabled_stages, "intake", _INTAKE_STAGE_RE)
    has_rules = _has_capability(enabled_stages, "rules", re.compile(r"读取规范|规范加载", re.IGNORECASE))
    has_locate = _has_capability(enabled_stages, "locate", re.compile(r"定位根因|方案设计|调研分析", re.IGNORECASE))
    has_patch = _has_capability(enabled_stages, "patch", _PATCH_STAGE_RE)
    has_verify = _has_capability(enabled_stages, "verify", _VERIFY_STAGE_RE)
    has_deliver = _has_capability(enabled_stages, "deliver", _DELIVER_STAGE_RE)

    removed_keys = {r.key for r in removed_list}
    disabled_keys = {d.key for d in disabled_stages}
    sandbox_removed = (
        not has_sandbox
        and (
            "sandbox" in removed_keys
            or "sandbox" in disabled_keys
            or any(_SANDBOX_STAGE_RE.search(_stage_text(r)) for r in removed_list)
            or any(_SANDBOX_STAGE_RE.search(_stage_text(d)) for d in disabled_stages)
            or any(_SANDBOX_REF_RE.search(_stage_text(s)) for s in enabled_stages)
        )
    )
    if sandbox_removed:
        _register_missing("sandbox", "隔离环境 / Worktree", "流程中无启用状态的隔离环境节点")

    rewrite_acc: dict[str, dict[str, Any]] = {
        st.key: {
            "stage": st,
            "desc": st.description or "",
            "inst": st.instruction or "",
            "params": dict(st.params or {}),
            "matched_terms": [],
            "reasons": [],
        }
        for st in enabled_stages
    }

    _check_sandbox_impact(
        enabled_stages,
        rewrite_acc,
        impacts,
        has_sandbox=has_sandbox,
        sandbox_removed=sandbox_removed,
    )

    intake_absent_explicit = (
        not has_intake
        and (
            "intake" in removed_keys
            or "intake" in disabled_keys
            or any(_INTAKE_STAGE_RE.search(_stage_text(r)) for r in removed_list)
        )
    )
    if intake_absent_explicit:
        intake_affected: list[str] = []
        for st in enabled_stages:
            all_terms = _rewrite_entry_fields(rewrite_acc[st.key], _strip_intake_refs)
            if all_terms:
                intake_affected.append(st.key)
                _mark_stage(rewrite_acc, st.key, all_terms, "已移除单据读取节点，清理 Jira 单据/回写引用")
        if intake_affected:
            impacts.append(
                TemplateImpactItem(
                    severity="warning",
                    category="residual_ref",
                    title="已移除「单据/输入」节点，后续步骤仍引用 Jira 单据或回写",
                    detail="建议清理对 Jira 单据拉取或回写评论的引用，避免任务缺少单号上下文。",
                    affected_stage_keys=intake_affected,
                    source_node="intake",
                )
            )

    patch_explicitly_removed = (
        not has_patch
        and (
            "patch" in removed_keys
            or "patch" in disabled_keys
            or any(_PATCH_STAGE_RE.search(_stage_text(r)) for r in removed_list)
        )
    )
    if not has_patch and (has_verify or has_deliver or patch_explicitly_removed):
        patch_affected = [
            st.key
            for st in enabled_stages
            if st.key in ("verify", "deliver")
            or _VERIFY_STAGE_RE.search(_stage_text(st))
            or _DELIVER_STAGE_RE.search(_stage_text(st))
        ]
        for st_key in patch_affected:
            all_terms = _rewrite_entry_fields(rewrite_acc[st_key], _strip_patch_refs)
            if all_terms:
                _mark_stage(rewrite_acc, st_key, all_terms, "已无修改/编写修复节点，移除回退重试描述")
        impacts.append(
            TemplateImpactItem(
                severity="warning",
                category="dependency",
                title="缺少「编写修复 / 修改实现」节点",
                detail="后续仍包含校验或交付节点，但流程中没有明确的代码修改步骤；若仅做只读分析建议同步移除或调整校验/交付节点。",
                affected_stage_keys=patch_affected,
                source_node="patch",
            )
        )

    verify_explicitly_removed = (
        not has_verify
        and (
            "verify" in removed_keys
            or "verify" in disabled_keys
            or any(_VERIFY_STAGE_RE.search(_stage_text(r)) for r in removed_list)
        )
    )
    if verify_explicitly_removed and (has_patch or has_deliver):
        verify_affected: list[str] = []
        for st in enabled_stages:
            all_terms = _rewrite_entry_fields(rewrite_acc[st.key], _strip_verify_refs)
            if all_terms:
                verify_affected.append(st.key)
                _mark_stage(rewrite_acc, st.key, all_terms, "已移除校验节点，调整校验前置表述")
        impacts.append(
            TemplateImpactItem(
                severity="warning",
                category="dependency",
                title="已移除「代码校验」节点，交付前将缺少自动校验门禁",
                detail="修改与交付之间不再经过 ESLint/单测校验环节，请确认由人工复核或其他节点覆盖。",
                affected_stage_keys=verify_affected or [st.key for st in enabled_stages if st.key in ("patch", "deliver")],
                source_node="verify",
            )
        )

    if not has_rules and ("rules" in removed_keys or "rules" in disabled_keys) and has_patch:
        impacts.append(
            TemplateImpactItem(
                severity="info",
                category="dependency",
                title="已移除「读取规范」节点",
                detail="流程将不再有独立的规范加载步骤，系统仍会在总执行指令中提醒读取 GEMINI.md / .cursor/rules。",
                affected_stage_keys=[st.key for st in enabled_stages if st.key == "patch"],
                source_node="rules",
            )
        )
    if not has_locate and ("locate" in removed_keys or "locate" in disabled_keys) and has_patch:
        impacts.append(
            TemplateImpactItem(
                severity="warning",
                category="dependency",
                title="已移除「定位根因 / 方案设计」节点",
                detail="流程将直接进入修改阶段，缺少显式的代码检索与方案分析阶段。",
                affected_stage_keys=[st.key for st in enabled_stages if st.key == "patch"],
                source_node="locate",
            )
        )

    custom_targets: list[RemovedStageRef] = list(removed_list) + [
        RemovedStageRef(
            key=d.key,
            label=d.label,
            description=d.description,
            instruction=d.instruction,
            action_type=d.action_type,
        )
        for d in disabled_stages
    ]
    _check_custom_residual_refs(enabled_stages, custom_targets, rewrite_acc, impacts)
    _check_stage_order_and_hygiene(enabled_stages, rewrite_acc, impacts)

    node_rewrites: list[StageRewriteSuggestion] = []
    for st in enabled_stages:
        entry = rewrite_acc[st.key]
        orig_desc = st.description or ""
        orig_inst = st.instruction or ""
        orig_params = dict(st.params or {})
        sug_desc = entry["desc"]
        sug_inst = entry["inst"]
        sug_params = entry["params"]

        if sug_inst != orig_inst and sug_desc == orig_desc and orig_desc and orig_inst.startswith(orig_desc[:24]):
            first_line = sug_inst.splitlines()[0] if sug_inst else ""
            if first_line:
                sug_desc = first_line[:44]

        changed = sug_desc != orig_desc or sug_inst != orig_inst or sug_params != orig_params
        if changed:
            node_rewrites.append(
                StageRewriteSuggestion(
                    stage_key=st.key,
                    stage_label=st.label,
                    matched_terms=entry["matched_terms"],
                    reasons=entry["reasons"],
                    original_description=orig_desc,
                    suggested_description=sug_desc,
                    original_instruction=orig_inst,
                    suggested_instruction=sug_inst,
                    original_params=orig_params,
                    suggested_params=sug_params,
                    changed=True,
                )
            )

    high_count = sum(1 for i in impacts if i.severity == "high")
    warn_count = sum(1 for i in impacts if i.severity == "warning")
    if high_count > 0:
        risk_level: Literal["ok", "warning", "high"] = "high"
    elif warn_count > 0 or node_rewrites:
        risk_level = "warning"
    else:
        risk_level = "ok"

    if risk_level == "ok":
        summary = "流程结构与节点描述一致，未发现残留引用或阻断性依赖问题。"
    else:
        parts: list[str] = []
        if impacts:
            parts.append(f"发现 {len(impacts)} 项流程影响")
        if node_rewrites:
            parts.append(f"可一键清理 {len(node_rewrites)} 个节点的残留描述")
        summary = "，".join(parts) + "。"

    if not has_sandbox:
        prompt_sync_note = "创建任务生成执行指令时，系统也会同步跳过 worktree-create，直接引导在当前工作区分支执行。"
    else:
        prompt_sync_note = "创建任务时将按当前已启用的模板节点清单生成执行指令，已删除的节点不会再出现在任务流程中。"

    return TemplateImpactReport(
        risk_level=risk_level,
        summary=summary,
        removed_or_missing=removed_or_missing,
        impacts=impacts,
        node_rewrites=node_rewrites,
        prompt_sync_note=prompt_sync_note,
    )
