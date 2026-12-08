"""Tests for template impact analysis, residual cleanup, prompt sync, and optional --worktree."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings, get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.models import (
    BugInput,
    CommandCheckResult,
    RunOptions,
    StageProgress,
    VerifyResult,
    default_pipeline_stages,
)
from bugfix_workflow.template_analyzer import RemovedStageRef, analyze_template_impact
from bugfix_workflow.web.app import _build_antigravity_prompt, create_app


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    return repo


def test_analyze_impact_missing_sandbox_and_worktree_residuals() -> None:
    """Exact '统一按钮' scenario: sandbox deleted earlier, remaining nodes still reference worktree & old run-id."""
    stages = [
        StageProgress(
            key="rules",
            label="读取规范",
            description="读取 AutoFlow 规范、任务详情/截图与项目按钮状态色细则",
            instruction="读取 SKILL.md、issue.md、截图与 50-button-status.mdc 等匹配规则",
        ),
        StageProgress(
            key="locate",
            label="排查质量管理按钮",
            description="盘点质量策划、检验执行与不合格品管理页面按钮及手写样式",
            instruction="核对 28 个目标文件与基线 ESLint 状态",
        ),
        StageProgress(
            key="patch",
            label="统一按钮状态色与图标",
            description="按 50-button-status.mdc 改造按钮属性、补齐 preIcon 并清理手写按钮 CSS",
            instruction="在 worktree 内批量完成 28 个文件修改",
        ),
        StageProgress(
            key="verify",
            label="定向 ESLint 校验",
            description="对全部变更文件运行定向 ESLint（--max-warnings 0）",
            instruction="执行 bugfix_ops.sh verify --worktree <path> --run-id d499b1a7f176",
        ),
        StageProgress(
            key="deliver",
            label="复核与本地交付",
            description="执行 deliver --branch zlq-dev-bug（不传 --submit-mr）及 worktree-cleanup",
            instruction="执行 deliver --branch zlq-dev-bug（不传 --submit-mr）及 worktree-cleanup\n\n暂不提交git，等我确认",
        ),
    ]

    report = analyze_template_impact(stages, removed_stages=[])
    assert report.risk_level == "high"
    assert any(i.severity == "high" and "worktree" in i.title.lower() for i in report.impacts)
    assert any(i.category == "hygiene" for i in report.impacts)

    rw_by_key = {r.stage_key: r for r in report.node_rewrites}
    assert {"patch", "verify", "deliver"} <= set(rw_by_key.keys())

    assert "worktree" not in rw_by_key["patch"].suggested_instruction.lower()
    assert "当前工作区" in rw_by_key["patch"].suggested_instruction

    assert "--worktree" not in rw_by_key["verify"].suggested_instruction
    assert "d499b1a7f176" not in rw_by_key["verify"].suggested_instruction
    assert "--run-id <run_id>" in rw_by_key["verify"].suggested_instruction

    assert "worktree-cleanup" not in rw_by_key["deliver"].suggested_instruction
    assert "worktree-cleanup" not in rw_by_key["deliver"].suggested_description
    assert "暂不提交git，等我确认" in rw_by_key["deliver"].suggested_instruction


def test_analyze_impact_custom_deleted_node_and_disabled_node() -> None:
    """Deleting or disabling an arbitrary custom node flags and strips residual mentions."""
    stages = [
        StageProgress(
            key="step_prep",
            label="准备样式清单",
            description="生成 style-audit.json",
            instruction="运行 style-audit-scan 输出清单",
            enabled=False,
        ),
        StageProgress(
            key="step_fix",
            label="执行改造",
            description="参考「视觉基线比对」与「准备样式清单」完成修改",
            instruction="依据「视觉基线比对」结果和 style-audit-scan 清单修改按钮，并执行 `visual-diff-check`",
        ),
    ]
    removed = [
        RemovedStageRef(
            key="visual_baseline",
            label="视觉基线比对",
            description="运行 visual-diff-check 截图比对",
            instruction="执行 `visual-diff-check` 生成基线报告",
        )
    ]

    report = analyze_template_impact(stages, removed_stages=removed)
    assert report.risk_level in ("warning", "high")
    assert any(i.category == "residual_ref" for i in report.impacts)
    assert len(report.node_rewrites) == 1
    rw = report.node_rewrites[0]
    assert rw.stage_key == "step_fix"
    assert "视觉基线比对" not in rw.suggested_description
    assert "视觉基线比对" not in rw.suggested_instruction
    assert "visual-diff-check" not in rw.suggested_instruction
    assert "准备样式清单" not in rw.suggested_description
    assert "style-audit-scan" not in rw.suggested_instruction


def test_analyze_impact_ordering_and_clean_template() -> None:
    """Detect ordering violations and report clean state when no issues exist."""
    bad_order = [
        StageProgress(key="deliver", label="提交交付", instruction="提交代码"),
        StageProgress(key="patch", label="编写修复", instruction="修改组件"),
    ]
    bad_report = analyze_template_impact(bad_order)
    assert bad_report.risk_level == "high"
    assert any(i.category == "order" for i in bad_report.impacts)

    clean_stages = default_pipeline_stages()
    clean_report = analyze_template_impact(clean_stages)
    assert clean_report.risk_level == "ok"
    assert clean_report.node_rewrites == []


def test_analyze_impact_api_endpoint(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(repo),
        },
    )
    cfg = get_settings(env_file=env_file)
    app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    create_resp = client.post(
        "/api/workflow-templates",
        json={
            "name": "影响分析接口测试",
            "stages": [
                {"key": "patch", "label": "修改代码", "instruction": "在 worktree 内修改"},
                {"key": "deliver", "label": "交付", "instruction": "deliver 及 worktree-cleanup"},
            ],
        },
    )
    assert create_resp.status_code == 200
    tpl_id = create_resp.json()["template"]["id"]

    analyze_resp = client.post(
        f"/api/workflow-templates/{tpl_id}/analyze-impact",
        json={"removed_stages": [{"key": "sandbox", "label": "创建隔离环境"}]},
    )
    assert analyze_resp.status_code == 200
    data = analyze_resp.json()
    assert data["risk_level"] == "high"
    assert len(data["node_rewrites"]) == 2
    assert all("worktree" not in r["suggested_instruction"].lower() for r in data["node_rewrites"])


def test_build_antigravity_prompt_omits_worktree_when_sandbox_removed(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    bug = BugInput(source="manual", title="测试无隔离环境提示词", description="desc")
    opts = RunOptions(commit_branch="dev", submit_mr=False, run_typecheck=False)

    stages_without_sandbox = [
        StageProgress(key="rules", label="读取规范", instruction="读取项目规则"),
        StageProgress(key="patch", label="修改代码", instruction="直接修改当前工作区文件"),
        StageProgress(key="verify", label="代码校验", instruction="运行定向 ESLint"),
        StageProgress(key="deliver", label="本地交付", instruction="本地提交"),
    ]
    prompt_no_wt = _build_antigravity_prompt(
        "run123",
        bug,
        tmp_path / "issue.md",
        [],
        opts,
        default_commit_branch="dev",
        stages=stages_without_sandbox,
        target_repo_path=repo,
        template_id="tpl_custom",
        template_name="无隔离环境模板",
    )
    assert "step-update、verify、deliver" in prompt_no_wt
    assert "不要调用 worktree-create 或 worktree-cleanup" in prompt_no_wt
    assert "worktree-create 时" not in prompt_no_wt

    stages_with_sandbox = default_pipeline_stages()
    prompt_with_wt = _build_antigravity_prompt(
        "run123",
        bug,
        tmp_path / "issue.md",
        [],
        opts,
        default_commit_branch="dev",
        stages=stages_with_sandbox,
        target_repo_path=repo,
        template_id="builtin_bugfix",
        template_name="Bug 修复流程",
    )
    assert "step-update、worktree-create、verify、deliver" in prompt_with_wt
    assert "worktree-create 时传 --branch dev" in prompt_with_wt
    assert "规范按需加载" in prompt_with_wt
    assert "--done-stages" in prompt_with_wt

    from bugfix_workflow.web.prompt_builder import _resolve_model_label

    assert _resolve_model_label("gemini-4-neon-high") == "Gemini 4 Neon High"
    assert _resolve_model_label("gemini-4-hydrogen-high") == "Gemini 4 Hydrogen High"


def test_ops_verify_without_worktree_flag_uses_target_repo(tmp_path: Path, monkeypatch) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    settings = Settings(
        gemini_api_key="",
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    captured: dict[str, object] = {}

    def fake_verify(wt: Path, changed: list[str], run_typecheck: bool = True, run_unit_test: bool = False) -> VerifyResult:
        captured["wt"] = wt
        captured["changed"] = changed
        return VerifyResult(
            passed=True,
            checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0, output_tail="ok")],
            summary="All verification checks passed.",
        )

    monkeypatch.setattr(cli_mod, "run_verification", fake_verify)
    runner = CliRunner()
    res = runner.invoke(cli_mod.app, ["ops", "verify"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["passed"] is True
    assert captured["wt"] == repo.resolve()
    assert "README.md" in captured["changed"]


def test_index_html_impact_check_ui_and_js_syntax(tmp_path: Path) -> None:
    from bugfix_workflow.web.frontend import STATIC_DIR, JS_FILES, render_workbench_html

    html = render_workbench_html(inline=True)

    for marker in (
        'id="btnTplImpactCheck"',
        'id="btnTplRefresh"',
        'id="impactCheckModal"',
        "async function openTemplateImpactCheck(",
        "async function applyImpactCleanups(",
        "async function syncTemplateStudioIfUpdated(",
        "update_workflow_template",
        "template-update",
    ):
        assert marker in html

    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    assert scripts
    script_body = max(scripts, key=len)
    assert re.findall(r"\b(?:window\.)?(?:confirm|alert)\s*\(", script_body) == []

    js_file = tmp_path / "workbench_impact.js"
    js_file.write_text(script_body, encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    for rel in JS_FILES:
        mod_proc = subprocess.run(["node", "--check", str(STATIC_DIR / rel)], capture_output=True, text=True)
        assert mod_proc.returncode == 0, f"{rel}: {mod_proc.stderr}"


def test_ops_template_update_cli(tmp_path: Path, monkeypatch) -> None:
    """`bugfix ops template-update` updates a custom template's stages and persists to disk."""
    from bugfix_workflow.runner import WorkflowRunner

    repo = _init_git_repo(tmp_path)
    settings = Settings(
        gemini_api_key="",
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    runner_inst = WorkflowRunner(settings)
    created = runner_inst.create_workflow_template(
        name="统一按钮",
        stages=[
            StageProgress(key="patch", label="修改", instruction="在 worktree 内修改"),
            StageProgress(key="deliver", label="复核与本地交付", instruction="deliver 及 worktree-cleanup"),
        ],
    )

    new_stages = [
        {"key": "patch", "label": "统一按钮状态色与图标", "description": "改造按钮", "instruction": "直接在当前工作区修改目标文件"},
        {"key": "review", "label": "复核 Diff 待确认", "description": "等待人工确认", "instruction": "执行 git diff 复核，严禁提交"},
    ]
    cli_runner = CliRunner()
    res = cli_runner.invoke(
        cli_mod.app,
        [
            "ops",
            "template-update",
            "--template-id",
            created.id,
            "--stages-json",
            json.dumps(new_stages, ensure_ascii=False),
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert out["updated"] is True
    assert out["template_id"] == created.id
    assert [s["key"] for s in out["stages"]] == ["patch", "review"]

    persisted = runner_inst.get_workflow_template(created.id)
    assert persisted is not None
    assert [s.key for s in persisted.stages] == ["patch", "review"]
    assert "当前工作区" in persisted.stages[0].instruction


async def test_mcp_update_workflow_template_tool(tmp_path: Path, monkeypatch) -> None:
    """MCP tool `update_workflow_template` updates custom template stages cleanly."""
    import httpx
    import bugfix_workflow.mcp_server as mcp_mod

    repo = _init_git_repo(tmp_path)
    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(repo),
        },
    )
    cfg = get_settings(env_file=env_file)
    test_app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    test_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app),
        base_url="http://bugfix.local",
    )
    monkeypatch.setattr(mcp_mod, "_get_asgi_client", lambda: test_client)

    create_resp = await test_client.post(
        "/api/workflow-templates",
        json={
            "name": "MCP 写回测试模板",
            "stages": [
                {"key": "patch", "label": "修改", "instruction": "在 worktree 内修改"},
                {"key": "deliver", "label": "交付", "instruction": "worktree-cleanup"},
            ],
        },
    )
    assert create_resp.status_code == 200
    tpl_id = create_resp.json()["template"]["id"]

    res = await mcp_mod.mcp.call_tool(
        "update_workflow_template",
        {
            "template_id": tpl_id,
            "stages": [
                {"key": "patch", "label": "统一按钮", "description": "改造按钮", "instruction": "在当前工作区直接修改"},
                {"key": "review", "label": "复核 Diff", "description": "人工确认", "instruction": "输出 Diff 供确认"},
            ],
            "repo_path": str(repo),
        },
    )
    assert getattr(res, "is_error", False) is False
    sc = getattr(res, "structured_content", None) or {}
    assert sc["template_updated"] is True
    assert sc["template_id"] == tpl_id
    assert [s["key"] for s in sc["stages"]] == ["patch", "review"]
