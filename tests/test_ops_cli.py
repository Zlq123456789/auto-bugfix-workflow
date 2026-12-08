"""Tests for zero-key `bugfix ops` CLI subcommands."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings
from bugfix_workflow.models import BugInput, CommandCheckResult, ImageInput, VerifyResult


def _init_temp_repo(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "Demo.vue").write_text("<template><div>broken</div></template>\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "dev"], check=True, capture_output=True)
    return repo, bare


def test_ops_worktree_verify_deliver_cleanup_zero_key(tmp_path: Path, monkeypatch) -> None:
    repo, bare = _init_temp_repo(tmp_path)
    settings = Settings(
        gemini_api_key="",
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
        gitlab_private_token="gl-token",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    def fake_verify(wt: Path, changed: list[str], run_typecheck: bool = True, run_unit_test: bool = False) -> VerifyResult:
        return VerifyResult(
            passed=True,
            checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0, output_tail="ok")],
            summary="All verification checks passed.",
        )

    class FakeGitLab:
        def __init__(self, _settings: Settings) -> None:
            pass

        def __enter__(self) -> "FakeGitLab":
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def create_or_update_merge_request(
            self,
            source_branch: str,
            target_branch: str,
            title: str,
            description: str,
            remove_source_branch: bool = True,
        ):
            assert source_branch.startswith("fix/HAFACTORY-88-")
            assert target_branch == "dev"
            assert remove_source_branch is True
            return "http://172.16.252.110:8090/mr/88", 88

    monkeypatch.setattr(cli_mod, "run_verification", fake_verify)
    monkeypatch.setattr(cli_mod, "GitLabClient", FakeGitLab)

    runner = CliRunner()

    # 1. Create worktree without GEMINI_API_KEY (explicit --new-branch)
    res_create = runner.invoke(
        cli_mod.app,
        ["ops", "worktree-create", "--issue-key", "HAFACTORY-88", "--run-id", "run88", "--new-branch"],
    )
    assert res_create.exit_code == 0, res_create.output
    created = json.loads(res_create.stdout)
    wt_path = Path(created["worktree_path"])
    branch = created["branch_name"]
    assert created["reuse_existing"] is False
    assert wt_path.is_dir()

    # 2. Edit file inside worktree and verify
    (wt_path / "src" / "Demo.vue").write_text("<template><div>fixed</div></template>\n", encoding="utf-8")
    res_verify = runner.invoke(cli_mod.app, ["ops", "verify", "--worktree", str(wt_path)])
    assert res_verify.exit_code == 0, res_verify.output
    verified = json.loads(res_verify.stdout)
    assert verified["passed"] is True
    assert verified["changed_files"] == ["src/Demo.vue"]

    # 3. Deliver with --submit-mr
    res_deliver = runner.invoke(
        cli_mod.app,
        [
            "ops",
            "deliver",
            "--worktree",
            str(wt_path),
            "--branch",
            branch,
            "--scope",
            "演示",
            "--subject",
            "修复展示内容",
            "--issue-key",
            "HAFACTORY-88",
            "--submit-mr",
        ],
    )
    assert res_deliver.exit_code == 0, res_deliver.output
    delivered = json.loads(res_deliver.stdout)
    assert delivered["committed"] is True
    assert delivered["pushed"] is True
    assert delivered["mr_url"] == "http://172.16.252.110:8090/mr/88"
    assert delivered["mr_iid"] == 88

    # Confirm branch pushed to bare remote
    branches = subprocess.run(
        ["git", "--git-dir", str(bare), "branch"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert branch in branches

    # 4. Cleanup worktree
    res_clean = runner.invoke(cli_mod.app, ["ops", "worktree-cleanup", "--worktree", str(wt_path)])
    assert res_clean.exit_code == 0, res_clean.output
    assert not wt_path.exists()


def test_ops_default_reuses_zlq_dev_bug_without_new_branch(tmp_path: Path, monkeypatch) -> None:
    repo, bare = _init_temp_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "zlq-dev-bug"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "zlq-dev-bug"], check=True, capture_output=True)

    settings = Settings(
        gemini_api_key="",
        target_repo_path=repo,
        target_commit_branch="zlq-dev-bug",
        target_base_branch="dev",
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
        gitlab_private_token="gl-token",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    seen_mr: dict[str, object] = {}

    class FakeGitLabReuse:
        def __init__(self, _settings: Settings) -> None:
            pass

        def __enter__(self) -> "FakeGitLabReuse":
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def create_or_update_merge_request(
            self,
            source_branch: str,
            target_branch: str,
            title: str,
            description: str,
            remove_source_branch: bool = True,
        ):
            seen_mr.update(
                source_branch=source_branch,
                target_branch=target_branch,
                remove_source_branch=remove_source_branch,
            )
            return "http://172.16.252.110:8090/mr/90", 90

    monkeypatch.setattr(cli_mod, "GitLabClient", FakeGitLabReuse)

    runner = CliRunner()
    res_create = runner.invoke(
        cli_mod.app,
        ["ops", "worktree-create", "--issue-key", "HAFACTORY-90", "--run-id", "run90"],
    )
    assert res_create.exit_code == 0, res_create.output
    created = json.loads(res_create.stdout)
    assert created["branch_name"] == "zlq-dev-bug"
    assert created["reuse_existing"] is True

    wt_path = Path(created["worktree_path"])
    (wt_path / "src" / "Demo.vue").write_text("<template><div>fixed-on-reuse</div></template>\n", encoding="utf-8")

    res_deliver = runner.invoke(
        cli_mod.app,
        [
            "ops",
            "deliver",
            "--worktree",
            str(wt_path),
            "--branch",
            "zlq-dev-bug",
            "--scope",
            "演示",
            "--subject",
            "复用分支提交",
            "--issue-key",
            "HAFACTORY-90",
            "--submit-mr",
        ],
    )
    assert res_deliver.exit_code == 0, res_deliver.output
    delivered = json.loads(res_deliver.stdout)
    assert delivered["branch_name"] == "zlq-dev-bug"
    assert delivered["pushed"] is True
    assert delivered["mr_iid"] == 90
    assert seen_mr == {
        "source_branch": "zlq-dev-bug",
        "target_branch": "dev",
        "remove_source_branch": False,
    }

    bare_msg = subprocess.run(
        ["git", "--git-dir", str(bare), "log", "-1", "--pretty=%s", "zlq-dev-bug"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert "HAFACTORY-90" in bare_msg
    runner.invoke(cli_mod.app, ["ops", "worktree-cleanup", "--worktree", str(wt_path)])


def test_ops_jira_fetch_decodes_attachments(tmp_path: Path, monkeypatch) -> None:
    import base64

    settings = Settings(
        gemini_api_key="",
        jira_auth_type="pat",
        jira_token="pat-123",
        runs_dir=tmp_path / "runs",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    png_bytes = b"\x89PNG\r\n\x1a\nhello"

    class FakeJira:
        def __init__(self, _settings: Settings) -> None:
            pass

        def __enter__(self) -> "FakeJira":
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def get_issue_as_bug_input(self, issue_key: str) -> BugInput:
            return BugInput(
                source="jira",
                issue_key=issue_key,
                title="列表分页遮挡",
                description="见附件截图",
                comments=["[qa]: 必现"],
                images=[
                    ImageInput(
                        filename="bug screen.png",
                        mime_type="image/png",
                        data_base64=base64.b64encode(png_bytes).decode("ascii"),
                    )
                ],
                issue_url=f"http://jira.imeshcloud.com/browse/{issue_key}",
            )

    monkeypatch.setattr(cli_mod, "JiraClient", FakeJira)

    runner = CliRunner()
    res = runner.invoke(cli_mod.app, ["ops", "jira-fetch", "HAFACTORY-99"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["issue_key"] == "HAFACTORY-99"
    assert Path(data["issue_md"]).is_file()
    assert len(data["attachments"]) == 1
    att_path = Path(data["attachments"][0])
    assert att_path.read_bytes() == png_bytes


def test_ops_plan_set_and_dynamic_step_update(tmp_path: Path, monkeypatch) -> None:
    from bugfix_workflow.models import AUTO_TEMPLATE_ID, RunOptions, RunRecord
    from bugfix_workflow.runner import WorkflowRunner

    repo = tmp_path / "repo"
    repo.mkdir()
    settings = Settings(
        gemini_api_key="",
        runs_dir=tmp_path / "runs",
        worktree_root=tmp_path / "wt",
        target_repo_path=repo,
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    runner_store = WorkflowRunner(settings)
    rec = RunRecord(
        run_id="auto1234",
        template_id=AUTO_TEMPLATE_ID,
        template_name="空模板（按对话自动生成）",
        status="ready",
        current_node="",
        bug=BugInput(source="manual", title="CLI 动态规划测试", description="验证 plan-set"),
        options=RunOptions(dry_run=True),
        stages=[],
    )
    runner_store.save_record(rec)

    cli_runner = CliRunner()
    stages_payload = json.dumps(
        [
            {"key": "analyze", "label": "分析任务", "description": "梳理上下文"},
            {"key": "execute", "label": "执行修改", "description": "完成改动"},
        ],
        ensure_ascii=False,
    )
    plan_res = cli_runner.invoke(
        cli_mod.app,
        ["ops", "plan-set", "--run-id", "auto1234", "--stages-json", stages_payload],
    )
    assert plan_res.exit_code == 0, plan_res.output
    plan_out = json.loads(plan_res.stdout)
    assert plan_out["updated"] is True
    assert plan_out["stage_count"] == 2

    step_res = cli_runner.invoke(
        cli_mod.app,
        [
            "ops",
            "step-update",
            "--run-id",
            "auto1234",
            "--stage",
            "verify_extra",
            "--label",
            "补充校验",
            "--stage-status",
            "done",
            "--message",
            "校验完成",
            "--run-status",
            "completed",
        ],
    )
    assert step_res.exit_code == 0, step_res.output
    loaded = runner_store.get_run("auto1234")
    assert loaded is not None
    assert [s.key for s in loaded.stages] == ["analyze", "execute", "verify_extra"]
    assert loaded.stages[2].label == "补充校验"
    assert loaded.status == "completed"


def test_ops_step_update_done_stages_batch(tmp_path: Path, monkeypatch) -> None:
    from bugfix_workflow.models import RunOptions, RunRecord, default_pipeline_stages
    from bugfix_workflow.runner import WorkflowRunner

    repo = tmp_path / "repo"
    repo.mkdir()
    settings = Settings(
        gemini_api_key="",
        runs_dir=tmp_path / "runs",
        worktree_root=tmp_path / "wt",
        target_repo_path=repo,
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    runner_store = WorkflowRunner(settings)
    rec = RunRecord(
        run_id="batch1234",
        template_id="builtin_bugfix",
        template_name="Bug 修复流程",
        status="running",
        current_node="intake",
        bug=BugInput(source="manual", title="批量更新测试", description="验证 --done-stages"),
        options=RunOptions(dry_run=True),
        stages=default_pipeline_stages(),
    )
    runner_store.save_record(rec)

    cli_runner = CliRunner()
    res = cli_runner.invoke(
        cli_mod.app,
        [
            "ops",
            "step-update",
            "--run-id",
            "batch1234",
            "--done-stages",
            "intake,rules,locate",
            "--stage",
            "locate",
            "--stage-status",
            "running",
            "--message",
            "开始定位根因",
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert out["done_stages"] == ["intake", "rules"]

    loaded = runner_store.get_run("batch1234")
    assert loaded is not None
    status_by_key = {s.key: s.status for s in loaded.stages}
    assert status_by_key["intake"] == "done"
    assert status_by_key["rules"] == "done"
    assert status_by_key["locate"] == "running"


