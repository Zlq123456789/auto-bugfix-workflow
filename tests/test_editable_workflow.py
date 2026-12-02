"""Tests for view-driven editable workflow nodes, templates, and node execution."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from bugfix_workflow.config import get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.web.app import create_app


def _init_git_fixture(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "dev"], check=True, capture_output=True)

    # Create ha-test and zlq-dev-bug
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "ha-test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "ha-test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "zlq-dev-bug"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "zlq-dev-bug"], check=True, capture_output=True)
    return repo, bare


def _wait_stage_terminal(client: TestClient, run_id: str, node_key: str, timeout_s: float = 10.0) -> dict:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        data = client.get(f"/api/runs/{run_id}").json()
        st = next(s for s in data["stages"] if s["key"] == node_key)
        if st["status"] in ("done", "failed", "skipped"):
            return data
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for node {node_key} to finish")


def test_editable_nodes_crud_templates_and_prompt_sync(tmp_path: Path) -> None:
    repo, _bare = _init_git_fixture(tmp_path)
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
        "/api/runs/manual",
        data={"title": "节点可编辑测试", "description": "desc", "execution_mode": "client"},
    )
    assert create_resp.status_code == 200
    run_id = create_resp.json()["run_id"]
    assert len(create_resp.json()["stages"]) == 8

    # Add a custom node after deliver (node 8)
    add_resp = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "额外人工复核",
            "action_type": "ai_task",
            "instruction": "核对移动端样式兼容性",
        },
    )
    assert add_resp.status_code == 200
    add_data = add_resp.json()
    custom_key = add_data["created_key"]
    run_after_add = add_data["run"]
    assert len(run_after_add["stages"]) == 9
    assert run_after_add["stages"][-1]["key"] == custom_key
    assert run_after_add["stages"][-1]["is_custom"] is True
    assert "额外人工复核" in run_after_add["antigravity_prompt"]
    assert "核对移动端样式兼容性" in run_after_add["antigravity_prompt"]

    # Edit built-in node rule + verify prompt reflects it
    patch_resp = client.patch(
        f"/api/runs/{run_id}/nodes/verify",
        json={"instruction": "必须运行 pnpm test:unit"},
    )
    assert patch_resp.status_code == 200
    assert "必须运行 pnpm test:unit" in patch_resp.json()["antigravity_prompt"]

    # Save workflow template and verify a new run inherits the 9-node structure
    tpl_resp = client.post("/api/workflow-template", json={"run_id": run_id})
    assert tpl_resp.status_code == 200
    assert len(tpl_resp.json()["stages"]) == 9

    run2_resp = client.post(
        "/api/runs/manual",
        data={"title": "复用模板任务", "description": "d2", "execution_mode": "client"},
    )
    assert run2_resp.status_code == 200
    run2 = run2_resp.json()
    assert len(run2["stages"]) == 9
    assert run2["stages"][-1]["label"] == "额外人工复核"

    # Built-in node cannot be deleted; custom node can be deleted
    del_builtin = client.delete(f"/api/runs/{run_id}/nodes/deliver")
    assert del_builtin.status_code == 400
    del_custom = client.delete(f"/api/runs/{run_id}/nodes/{custom_key}")
    assert del_custom.status_code == 200
    assert len(del_custom.json()["stages"]) == 8

    # Reset template restores 8 nodes
    reset_resp = client.delete("/api/workflow-template")
    assert reset_resp.status_code == 200
    assert len(reset_resp.json()["stages"]) == 8


def test_execute_git_push_merge_chain_and_conflict(tmp_path: Path) -> None:
    repo, bare = _init_git_fixture(tmp_path)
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

    run_id = client.post(
        "/api/runs/manual",
        data={"title": "提交并合并分支测试", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]

    # Create a local change on zlq-dev-bug in repo (simulating completed fix)
    (repo / "feature.txt").write_text("bugfix content\n", encoding="utf-8")

    # Add Node 9: git_push (with auto_commit=True) after deliver
    push_node = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "提交并推送 Git",
            "action_type": "git_push",
            "instruction": "fix(test): 提交并推送测试分支",
            "params": {
                "branch": "zlq-dev-bug",
                "auto_commit": True,
                "commit_message": "fix(test): 提交并推送测试分支",
                "create_mr": False,
            },
        },
    ).json()
    push_key = push_node["created_key"]

    # Add Node 10: git_merge zlq-dev-bug -> ha-test after Node 9
    merge_node = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": push_key,
            "label": "合并到 ha-test",
            "action_type": "git_merge",
            "instruction": "将 zlq-dev-bug 合并到 ha-test 并推送",
            "params": {
                "source_branch": "zlq-dev-bug",
                "target_branch": "ha-test",
                "push_after_merge": True,
            },
        },
    ).json()
    merge_key = merge_node["created_key"]

    # Execute chain starting from push_key with continue_after=True
    exec_resp = client.post(
        f"/api/runs/{run_id}/nodes/{push_key}/execute",
        json={"continue_after": True},
    )
    assert exec_resp.status_code == 200

    final_data = _wait_stage_terminal(client, run_id, merge_key)
    st_push = next(s for s in final_data["stages"] if s["key"] == push_key)
    st_merge = next(s for s in final_data["stages"] if s["key"] == merge_key)
    assert st_push["status"] == "done", st_push
    assert st_merge["status"] == "done", st_merge
    assert "feature.txt" in subprocess.run(
        ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "ha-test"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    # Now test merge conflict scenario on a conflicting change in ha-test
    subprocess.run(["git", "-C", str(repo), "checkout", "ha-test"], check=True, capture_output=True)
    (repo / "README.md").write_text("ha-test conflict line\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: conflict on ha-test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "origin", "ha-test"], check=True, capture_output=True)

    subprocess.run(["git", "-C", str(repo), "checkout", "zlq-dev-bug"], check=True, capture_output=True)
    (repo / "README.md").write_text("zlq-dev-bug conflict line\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "fix: conflict on zlq-dev-bug"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "origin", "zlq-dev-bug"], check=True, capture_output=True)

    client.post(f"/api/runs/{run_id}/nodes/{merge_key}/execute", json={"continue_after": False})
    conflict_data = _wait_stage_terminal(client, run_id, merge_key)
    st_conflict = next(s for s in conflict_data["stages"] if s["key"] == merge_key)
    assert st_conflict["status"] == "failed"
    assert "冲突" in st_conflict["detail"]
    assert "README.md" in st_conflict["output_log"]
    # Main repo must remain clean and on zlq-dev-bug
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True).stdout.strip() == "zlq-dev-bug"


def test_execute_ai_task_and_shell_cmd_nodes(tmp_path: Path) -> None:
    repo, _bare = _init_git_fixture(tmp_path)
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

    dispatched: list[dict[str, object]] = []

    def ag_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/CreateConversation"):
            dispatched.append(body)
            return httpx.Response(200, json={"conversation": {"id": "conv-node-1"}})
        return httpx.Response(404)

    app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(
            ls_address="127.0.0.1:50000",
            csrf_token="token",
            transport=httpx.MockTransport(ag_handler),
        ),
    )
    client = TestClient(app)

    run_id = client.post(
        "/api/runs/manual",
        data={"title": "单节点执行测试", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]

    # 1. AI node in web mode dispatches to Antigravity
    ai_exec = client.post(
        f"/api/runs/{run_id}/nodes/review/execute",
        json={"execution_mode": "web", "model": "gemini-4-neon-high"},
    )
    assert ai_exec.status_code == 200
    assert len(dispatched) == 1
    assert "Diff 自检" in dispatched[0]["title"]

    # 2. AI node in client mode sets waiting and records prompt in output_log
    client_exec = client.post(
        f"/api/runs/{run_id}/nodes/locate/execute",
        json={"execution_mode": "client"},
    )
    assert client_exec.status_code == 200
    locate_stage = next(s for s in client_exec.json()["stages"] if s["key"] == "locate")
    assert locate_stage["status"] == "waiting"
    assert "bugfix_ops.sh step-update" in locate_stage["output_log"]

    # 3. Shell command node executes and captures stdout
    shell_node = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "打印状态",
            "action_type": "shell_cmd",
            "params": {"command": "echo hello-editable-node"},
        },
    ).json()
    shell_key = shell_node["created_key"]
    client.post(f"/api/runs/{run_id}/nodes/{shell_key}/execute", json={})
    shell_data = _wait_stage_terminal(client, run_id, shell_key)
    shell_stage = next(s for s in shell_data["stages"] if s["key"] == shell_key)
    assert shell_stage["status"] == "done"
    assert "hello-editable-node" in shell_stage["output_log"]


def test_multi_templates_crud_selection_and_isolation(tmp_path: Path) -> None:
    import json
    from fastapi.testclient import TestClient
    from bugfix_workflow.config import Settings
    from bugfix_workflow.web.app import create_app

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir(parents=True, exist_ok=True)
    repo_b.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        runs_dir=tmp_path / "runs",
        worktree_root=tmp_path / "wt",
        target_repo_path=repo_a,
        dry_run=True,
    )
    app = create_app(settings=settings, env_path=tmp_path / ".env")
    client = TestClient(app)

    headers_a = {
        "x-bugfix-context": json.dumps(
            {"project_id": "proj-a", "project_name": "Project A", "repo_path": str(repo_a)}
        )
    }
    headers_b = {
        "x-bugfix-context": json.dumps(
            {"project_id": "proj-b", "project_name": "Project B", "repo_path": str(repo_b)}
        )
    }

    # 1. Default built-in templates list
    res_list = client.get("/api/workflow-templates", headers=headers_a)
    assert res_list.status_code == 200
    data_list = res_list.json()
    assert data_list["default_template_id"] == "builtin_bugfix"
    by_id = {tpl["id"]: tpl for tpl in data_list["templates"]}
    assert {"builtin_bugfix", "builtin_feature", "builtin_minimal"}.issubset(by_id.keys())
    assert len(by_id["builtin_bugfix"]["stages"]) == 8
    assert len(by_id["builtin_feature"]["stages"]) == 7
    assert len(by_id["builtin_minimal"]["stages"]) == 4

    # 2. Built-in templates cannot be modified or deleted directly
    assert client.put(
        "/api/workflow-templates/builtin_bugfix",
        json={"name": "hacked"},
        headers=headers_a,
    ).status_code == 400
    assert client.delete(
        "/api/workflow-templates/builtin_bugfix",
        headers=headers_a,
    ).status_code == 400

    # 3. Create blank template and clone from builtin_feature
    res_blank = client.post(
        "/api/workflow-templates",
        json={
            "name": "空白自定义模板",
            "description": "从零开始",
            "base_template_id": "blank",
            "set_default": False,
        },
        headers=headers_a,
    )
    assert res_blank.status_code == 200
    blank_tpl = res_blank.json()["template"]
    blank_id = blank_tpl["id"]
    assert len(blank_tpl["stages"]) == 1
    assert blank_tpl["stages"][0]["key"] == "step_1"
    assert blank_tpl["stages"][0]["label"] == "任务执行"
    assert blank_tpl["stages"][0]["is_custom"] is True

    res_feat_clone = client.post(
        "/api/workflow-templates",
        json={
            "name": "需求二开模板",
            "description": "基于需求研发复制",
            "base_template_id": "builtin_feature",
            "set_default": False,
        },
        headers=headers_a,
    )
    assert res_feat_clone.status_code == 200
    feat_clone = res_feat_clone.json()["template"]
    assert len(feat_clone["stages"]) == 7

    # 4. Update custom blank template and set as default for Project A
    updated_stages = [
        {
            "key": "custom_prep",
            "label": "自定义准备",
            "node_type": "ai_task",
            "prompt": "准备上下文",
            "enabled": True,
            "is_custom": True,
        },
        {
            "key": "custom_verify",
            "label": "执行验证",
            "node_type": "shell_cmd",
            "command": "echo ok",
            "enabled": True,
            "is_custom": True,
        },
    ]
    res_upd = client.put(
        f"/api/workflow-templates/{blank_id}",
        json={
            "name": "空白自定义模板v2",
            "description": "已更新节点",
            "stages": updated_stages,
        },
        headers=headers_a,
    )
    assert res_upd.status_code == 200
    assert res_upd.json()["template"]["name"] == "空白自定义模板v2"
    assert [s["key"] for s in res_upd.json()["template"]["stages"]] == ["custom_prep", "custom_verify"]

    res_def = client.post(f"/api/workflow-templates/{blank_id}/default", headers=headers_a)
    assert res_def.status_code == 200
    assert res_def.json()["default_template_id"] == blank_id

    # Project B must stay isolated and not see Project A's custom templates or default
    res_list_b = client.get("/api/workflow-templates", headers=headers_b)
    assert res_list_b.status_code == 200
    data_b = res_list_b.json()
    assert data_b["default_template_id"] == "builtin_bugfix"
    assert blank_id not in {t["id"] for t in data_b["templates"]}

    # 5. Create runs using explicit template_id (builtin_feature & custom non-intake template)
    res_run_feat = client.post(
        "/api/runs/manual",
        data={
            "title": "开发模板选择页",
            "description": "实现模板选择功能",
            "template_id": "builtin_feature",
            "auto_claim": "false",
        },
        headers=headers_a,
    )
    assert res_run_feat.status_code == 200
    run_feat = res_run_feat.json()
    assert run_feat["template_id"] == "builtin_feature"
    assert run_feat["template_name"] == by_id["builtin_feature"]["name"]
    assert len(run_feat["stages"]) == 7

    res_run_custom = client.post(
        "/api/runs/manual",
        data={
            "title": "自定义流程任务",
            "description": "无 intake 首节点",
            "template_id": blank_id,
            "auto_claim": "false",
        },
        headers=headers_a,
    )
    assert res_run_custom.status_code == 200
    run_custom = res_run_custom.json()
    assert run_custom["template_id"] == blank_id
    assert run_custom["template_name"] == "空白自定义模板v2"
    assert run_custom["stages"][0]["key"] == "custom_prep"
    assert run_custom["stages"][0]["status"] == "waiting"

    # 6. Clone template from an existing run_id
    res_from_run = client.post(
        "/api/workflow-templates",
        json={
            "name": "从任务沉淀模板",
            "description": "来自 run_id",
            "run_id": run_feat["run_id"],
        },
        headers=headers_a,
    )
    assert res_from_run.status_code == 200
    assert len(res_from_run.json()["template"]["stages"]) == 7

    # 7. Deleting the current custom default resets default_template_id to builtin_bugfix
    res_del = client.delete(f"/api/workflow-templates/{blank_id}", headers=headers_a)
    assert res_del.status_code == 200
    del_data = res_del.json()
    assert del_data["deleted"] is True
    assert del_data["default_template_id"] == "builtin_bugfix"
    assert blank_id not in {t["id"] for t in del_data["templates"]}
