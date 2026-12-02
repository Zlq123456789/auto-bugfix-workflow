"""Tests for rule-compliant verification defaults and targeted ESLint execution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings
from bugfix_workflow.models import CommandCheckResult, RunOptions, VerifyResult
from bugfix_workflow.web.app import create_app
from bugfix_workflow.workspace import verifier


def test_defaults_disable_full_typecheck(tmp_path):
    assert Settings(target_repo_path=tmp_path).run_typecheck is False
    assert RunOptions().run_typecheck is False


def test_run_verification_prefers_local_eslint_and_skips_full_typecheck_by_default(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "Demo.vue").write_text("<template>ok</template>\n", encoding="utf-8")
    local_eslint = wt / "node_modules" / "eslint" / "bin" / "eslint.js"
    local_eslint.parent.mkdir(parents=True)
    local_eslint.write_text("// stub", encoding="utf-8")

    monkeypatch.setattr(verifier.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"node", "pnpm"} else None)

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd, cwd, capture_output, text, encoding, errors, timeout):
        recorded_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    res = verifier.run_verification(wt, ["src/Demo.vue"])
    assert res.passed is True
    assert len(res.checks) == 1
    assert res.checks[0].name == "eslint"
    assert recorded_cmds == [
        ["/usr/bin/node", str(local_eslint), "--max-warnings", "0", "src/Demo.vue"],
    ]


def test_run_verification_opt_in_typecheck_runs_pnpm_type_check(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "index.ts").write_text("export const x = 1;\n", encoding="utf-8")

    monkeypatch.setattr(verifier.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "pnpm" else None)

    recorded_cmds: list[list[str]] = []

    def fake_run(cmd, cwd, capture_output, text, encoding, errors, timeout):
        recorded_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    res = verifier.run_verification(wt, ["src/index.ts"], run_typecheck=True)
    assert res.passed is True
    assert [c.name for c in res.checks] == ["eslint", "typecheck"]
    assert recorded_cmds == [
        ["/usr/bin/pnpm", "exec", "eslint", "--max-warnings", "0", "src/index.ts"],
        ["/usr/bin/pnpm", "type:check"],
    ]


def test_ops_verify_cli_typecheck_flags(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    settings = Settings(target_repo_path=tmp_path, runs_dir=tmp_path / "runs")
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)

    class FakeSandbox:
        def get_changed_files(self):
            return ["src/A.vue"]

        def get_diff(self):
            return ""

    monkeypatch.setattr(cli_mod.GitSandbox, "from_existing_worktree", staticmethod(lambda *a, **kw: FakeSandbox()))

    seen_flags: list[bool] = []

    def fake_verify(wt_path, changed, run_typecheck=False, run_unit_test=False):
        seen_flags.append(run_typecheck)
        return VerifyResult(
            passed=True,
            checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0)],
            summary="All verification checks passed.",
        )

    monkeypatch.setattr(cli_mod, "run_verification", fake_verify)

    runner = CliRunner()
    res_default = runner.invoke(cli_mod.app, ["ops", "verify", "--worktree", str(wt)])
    assert res_default.exit_code == 0, res_default.output

    res_no_flag = runner.invoke(cli_mod.app, ["ops", "verify", "--worktree", str(wt), "--no-typecheck"])
    assert res_no_flag.exit_code == 0, res_no_flag.output

    res_opt_in = runner.invoke(cli_mod.app, ["ops", "verify", "--worktree", str(wt), "--typecheck"])
    assert res_opt_in.exit_code == 0, res_opt_in.output

    assert seen_flags == [False, False, True]


def test_web_manual_run_defaults_to_no_full_typecheck(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    settings = Settings(target_repo_path=repo, runs_dir=tmp_path / "runs")
    app = create_app(settings=settings, env_path=tmp_path / ".env")
    client = TestClient(app)

    rec = client.post("/api/runs/manual", data={"title": "校验默认规则测试", "description": "desc"}).json()
    assert rec["options"]["run_typecheck"] is False
    assert "不跑全量 vue-tsc" in rec["antigravity_prompt"]
    assert "60-testing-review.mdc" in rec["antigravity_prompt"]
