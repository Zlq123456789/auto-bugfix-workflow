"""Tests for .env persistence, Jira test_connection, GitLab push options, Web progress & attachments."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings, get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.integrations.jira_client import JiraClient, JiraClientError
from bugfix_workflow.models import CommandCheckResult, VerifyResult
from bugfix_workflow.web.app import create_app
from bugfix_workflow.workspace.git_sandbox import GitSandbox, parse_mr_url_from_push_output


def test_update_env_file_permissions_and_quoting(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "JIRA_AUTH_TYPE": "basic",
            "JIRA_USERNAME": "alice",
            "JIRA_PASSWORD": "p@ss word#1",
        },
    )
    mode = stat.S_IMODE(os.stat(env_file).st_mode)
    assert mode == 0o600

    loaded = get_settings(env_file=env_file)
    assert loaded.jira_auth_type == "basic"
    assert loaded.jira_username == "alice"
    assert loaded.jira_password == "p@ss word#1"

    update_env_file(env_file, {"JIRA_USERNAME": "bob"})
    reloaded = get_settings(env_file=env_file)
    assert reloaded.jira_username == "bob"
    assert reloaded.jira_password == "p@ss word#1"


def test_jira_test_connection_basic_auth() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/2/myself":
            if request.headers.get("Authorization", "").startswith("Basic "):
                return httpx.Response(200, json={"name": "zlq", "displayName": "张某", "emailAddress": "z@example.com"})
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(404)

    ok_cfg = Settings(jira_auth_type="basic", jira_username="zlq", jira_password="secret")
    with JiraClient(ok_cfg, transport=httpx.MockTransport(handler)) as client:
        info = client.test_connection()
    assert info["display_name"] == "张某"

    bad_cfg = Settings(jira_auth_type="pat", jira_token="")
    with JiraClient(bad_cfg, transport=httpx.MockTransport(handler)) as client:
        try:
            client.test_connection()
            raise AssertionError("Expected JiraClientError")
        except JiraClientError as exc:
            assert "401" in str(exc)


def test_parse_mr_url_and_push_options_deliver(tmp_path: Path, monkeypatch) -> None:
    url, iid = parse_mr_url_from_push_output(
        "remote: View merge request for fix/HAFACTORY-1:\n"
        "remote:   http://172.16.252.110:8090/mes-car/ha-car-factory/ha-car-factory-web/-/merge_requests/42\n"
    )
    assert url == "http://172.16.252.110:8090/mes-car/ha-car-factory/ha-car-factory-web/-/merge_requests/42"
    assert iid == 42

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "Demo.vue").write_text("<template><div>1</div></template>\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "dev"], check=True, capture_output=True)

    subprocess.run(["git", "--git-dir", str(bare), "config", "receive.advertisePushOptions", "true"], check=True)
    hook = bare / "hooks" / "post-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "echo 'To create a merge request, visit:'\n"
        "echo '  http://172.16.252.110:8090/mes-car/ha-car-factory/ha-car-factory-web/-/merge_requests/77'\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    settings = Settings(
        gemini_api_key="",
        gitlab_private_token="",
        gitlab_mr_mode="auto",
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    monkeypatch.setattr(cli_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli_mod,
        "run_verification",
        lambda *_a, **_kw: VerifyResult(
            passed=True,
            checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0, output_tail="ok")],
            summary="ok",
        ),
    )

    runner = CliRunner()
    created = json.loads(
        runner.invoke(cli_mod.app, ["ops", "worktree-create", "--issue-key", "HAFACTORY-77", "--run-id", "r77"]).stdout
    )
    wt = Path(created["worktree_path"])
    (wt / "src" / "Demo.vue").write_text("<template><div>2</div></template>\n", encoding="utf-8")

    deliver_res = runner.invoke(
        cli_mod.app,
        [
            "ops",
            "deliver",
            "--worktree",
            str(wt),
            "--branch",
            created["branch_name"],
            "--scope",
            "测试",
            "--subject",
            "测试 Push Options",
            "--issue-key",
            "HAFACTORY-77",
            "--submit-mr",
        ],
    )
    assert deliver_res.exit_code == 0, deliver_res.output
    delivered = json.loads(deliver_res.stdout)
    assert delivered["pushed"] is True
    assert delivered["mr_iid"] == 77
    assert delivered["mr_url"].endswith("/merge_requests/77")

    GitSandbox.from_existing_worktree(repo, wt).cleanup()


def test_web_settings_ready_status_progress_attachments_and_delete(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    runs_dir = tmp_path / "runs"
    wt_dir = tmp_path / "wt"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(runs_dir),
            "WORKTREE_ROOT": str(wt_dir),
            "TARGET_REPO_PATH": str(tmp_path),
        },
    )
    cfg = get_settings(env_file=env_file)
    app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    save_resp = client.post(
        "/api/settings",
        json={
            "jira_auth_type": "basic",
            "jira_username": "zlq",
            "jira_password": "my-secret-password",
            "gitlab_mr_mode": "push_options",
            "test_jira": False,
        },
    )
    assert save_resp.status_code == 200
    body = save_resp.json()
    assert body["saved"] is True
    assert body["settings"]["jira_configured"] is True
    assert "my-secret-password" not in json.dumps(body)

    save_again = client.post(
        "/api/settings",
        json={
            "jira_auth_type": "basic",
            "jira_username": "zlq2",
            "jira_password": "",
            "gitlab_mr_mode": "push_options",
        },
    )
    assert save_again.status_code == 200
    assert get_settings(env_file=env_file).jira_password == "my-secret-password"

    # Zero-key task starts as status="ready", NOT "completed"
    manual_resp = client.post(
        "/api/runs/manual",
        data={"title": "表格高度塌陷", "description": "弹窗内表格高度为0", "submit_mr": "true"},
        files={"images": ("ui.png", b"\x89PNG\r\n\x1a\n123", "image/png")},
    )
    assert manual_resp.status_code == 200
    rec = manual_resp.json()
    run_id = rec["run_id"]
    assert rec["status"] == "ready"
    assert len(rec["stages"]) == 8
    assert rec["stages"][0]["status"] == "done"
    assert rec["stages"][1]["status"] == "waiting"
    assert rec["attachments"] == ["1_ui.png"]

    # Attachment endpoint works and blocks path traversal
    att_ok = client.get(f"/api/runs/{run_id}/attachments/1_ui.png")
    assert att_ok.status_code == 200
    assert att_ok.content == b"\x89PNG\r\n\x1a\n123"
    att_bad = client.get(f"/api/runs/{run_id}/attachments/..%2Fissue.json")
    assert att_bad.status_code in (400, 404)
    att_dotdot = client.get(f"/api/runs/{run_id}/attachments/..secret.png")
    assert att_dotdot.status_code == 400

    # Progress endpoint updates stage to running -> done + diff_text
    prog_resp = client.post(
        f"/api/runs/{run_id}/progress",
        json={
            "stage_key": "patch",
            "stage_status": "running",
            "message": "正在修改表格高度配置",
            "diff_text": "--- a/src/A.vue\n+++ b/src/A.vue\n+height: 400",
        },
    )
    assert prog_resp.status_code == 200
    prog_rec = prog_resp.json()
    assert prog_rec["status"] == "running"
    assert next(s for s in prog_rec["stages"] if s["key"] == "patch")["status"] == "running"
    assert next(s for s in prog_rec["stages"] if s["key"] == "locate")["status"] == "done"
    assert "+height: 400" in prog_rec["diff_text"]

    # CLI step-update works on disk
    monkeypatch.setattr(cli_mod, "get_settings", lambda: get_settings(env_file=env_file))
    cli_runner = CliRunner()
    step_res = cli_runner.invoke(
        cli_mod.app,
        [
            "ops",
            "step-update",
            "--run-id",
            run_id,
            "--stage",
            "deliver",
            "--stage-status",
            "done",
            "--run-status",
            "completed",
            "--message",
            "已完成交付",
        ],
    )
    assert step_res.exit_code == 0, step_res.output
    updated = client.get(f"/api/runs/{run_id}").json()
    assert updated["status"] == "completed"
    assert updated["stages"][-1]["status"] == "done"

    # Delete run cleanly
    del_resp = client.delete(f"/api/runs/{run_id}")
    assert del_resp.status_code == 200
    assert client.get(f"/api/runs/{run_id}").status_code == 404
