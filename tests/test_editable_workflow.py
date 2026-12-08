"""Tests for view-driven editable workflow nodes, templates, and node execution."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from bugfix_workflow.config import Settings, get_settings, update_env_file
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


def test_builtin_auto_empty_template_and_dynamic_stages(tmp_path: Path) -> None:
    repo = tmp_path / "repo-auto"
    repo.mkdir()
    settings = Settings(
        gemini_api_key="",
        runs_dir=tmp_path / "runs",
        worktree_root=tmp_path / "worktrees",
        target_repo_path=repo,
    )
    app = create_app(
        settings=settings,
        env_path=tmp_path / ".env",
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    # 1. builtin_auto is listed as an empty built-in template
    tpl_res = client.get("/api/workflow-templates")
    assert tpl_res.status_code == 200
    by_id = {t["id"]: t for t in tpl_res.json()["templates"]}
    assert "builtin_auto" in by_id
    assert by_id["builtin_auto"]["stages"] == []

    # 2. Manual task with builtin_auto starts empty and prompts AI to plan stages
    run_res = client.post(
        "/api/runs/manual",
        data={
            "title": "梳理认证模块并补齐单测",
            "description": "不选模板，按任务自动生成流程",
            "template_id": "builtin_auto",
            "auto_claim": "false",
        },
    )
    assert run_res.status_code == 200
    run = run_res.json()
    run_id = run["run_id"]
    assert run["template_id"] == "builtin_auto"
    assert run["stages"] == []
    assert run["current_node"] == ""
    assert "plan-set" in run["antigravity_prompt"]

    # 3. PUT /api/runs/{run_id}/stages populates planned nodes
    set_res = client.put(
        f"/api/runs/{run_id}/stages",
        json={
            "stages": [
                {"key": "inspect_auth", "label": "排查认证逻辑", "description": "阅读鉴权与中间件"},
                {"key": "add_tests", "label": "补充单元测试", "instruction": "覆盖过期与刷新边界"},
            ],
            "message": "已生成 2 步流程",
        },
    )
    assert set_res.status_code == 200
    updated = set_res.json()
    assert updated["status"] == "running"
    assert updated["current_node"] == "inspect_auth"
    assert [s["key"] for s in updated["stages"]] == ["inspect_auth", "add_tests"]
    assert all(s["is_custom"] is True for s in updated["stages"])

    # 4. POST /api/runs/{run_id}/progress can also append a new dynamic node on builtin_auto
    prog_res = client.post(
        f"/api/runs/{run_id}/progress",
        json={
            "stage_key": "summary",
            "stage_status": "done",
            "stage_label": "输出结论",
            "message": "全部测试通过",
            "run_status": "completed",
        },
    )
    assert prog_res.status_code == 200
    prog_data = prog_res.json()
    assert [s["key"] for s in prog_data["stages"]] == ["inspect_auth", "add_tests", "summary"]
    assert prog_data["stages"][2]["label"] == "输出结论"
    assert prog_data["stages"][2]["status"] == "done"
    assert prog_data["status"] == "completed"

    # 5. POST /api/runs/auto creates a dynamic run in one call
    auto_res = client.post(
        "/api/runs/auto",
        json={
            "title": "纯对话发起的动态任务",
            "description": "生成接口文档",
            "stages": [
                {"key": "scan_api", "label": "扫描路由"},
                {"key": "write_doc", "label": "生成文档"},
            ],
        },
    )
    assert auto_res.status_code == 200
    auto_run = auto_res.json()
    assert auto_run["template_id"] == "builtin_auto"
    assert auto_run["status"] == "running"
    assert [s["key"] for s in auto_run["stages"]] == ["scan_api", "write_doc"]


def test_template_node_deletion_uses_in_dom_modal_and_persists(tmp_path: Path) -> None:
    """Verify UI avoids blocked native modals and backend persists template node deletion."""
    from bugfix_workflow.web.frontend import STATIC_DIR, JS_FILES, render_workbench_html

    html = render_workbench_html(inline=True)

    assert 'id="appConfirmModal"' in html
    assert "function showConfirmDialog(" in html
    assert "function showToast(" in html

    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    assert scripts, "Expected inline <script> block in rendered workbench HTML"
    script_body = max(scripts, key=len)

    native_modals = re.findall(r"\b(?:window\.)?(?:confirm|alert)\s*\(", script_body)
    assert native_modals == [], f"Native modal calls break in sandboxed iframe: {native_modals}"

    # Verify JS syntax parses cleanly for both the inlined bundle and each module
    js_file = tmp_path / "workbench_inline.js"
    js_file.write_text(script_body, encoding="utf-8")
    check_proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
    assert check_proc.returncode == 0, check_proc.stderr
    for rel in JS_FILES:
        mod_proc = subprocess.run(["node", "--check", str(STATIC_DIR / rel)], capture_output=True, text=True)
        assert mod_proc.returncode == 0, f"{rel}: {mod_proc.stderr}"

    # Verify backend template node deletion & empty-stages validation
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
        "/api/workflow-templates",
        json={
            "name": "可删除节点测试模板",
            "description": "测试节点删除",
            "stages": [
                {"key": "step_1", "label": "步骤一", "instruction": "first"},
                {"key": "step_2", "label": "步骤二", "instruction": "second"},
                {"key": "step_3", "label": "步骤三", "instruction": "third"},
            ],
        },
    )
    assert create_resp.status_code == 200
    tpl = create_resp.json()["template"]
    tpl_id = tpl["id"]
    assert [s["key"] for s in tpl["stages"]] == ["step_1", "step_2", "step_3"]

    # Delete middle node via PUT /api/workflow-templates/{template_id}
    remaining = [s for s in tpl["stages"] if s["key"] != "step_2"]
    put_resp = client.put(
        f"/api/workflow-templates/{tpl_id}",
        json={"name": tpl["name"], "description": tpl["description"], "stages": remaining},
    )
    assert put_resp.status_code == 200
    updated_tpl = put_resp.json()["template"]
    assert [s["key"] for s in updated_tpl["stages"]] == ["step_1", "step_3"]

    # Confirm persisted in GET /api/workflow-templates
    list_resp = client.get("/api/workflow-templates")
    assert list_resp.status_code == 200
    persisted = next(t for t in list_resp.json()["templates"] if t["id"] == tpl_id)
    assert [s["key"] for s in persisted["stages"]] == ["step_1", "step_3"]

    # Empty stages list must be rejected
    empty_resp = client.put(
        f"/api/workflow-templates/{tpl_id}",
        json={"name": tpl["name"], "description": tpl["description"], "stages": []},
    )
    assert empty_resp.status_code == 400


def test_manual_trigger_mode_crud_template_and_prompt_gate(tmp_path: Path) -> None:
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

    run_id = client.post(
        "/api/runs/manual",
        data={"title": "手动触发门禁测试", "description": "desc", "execution_mode": "client"},
    ).json()["run_id"]

    add_resp = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "提交推送git",
            "action_type": "git_push",
            "trigger_mode": "manual",
            "instruction": "复核确认后手动推送当前任务分支",
            "params": {"branch": "", "auto_commit": False, "create_mr": False},
        },
    )
    assert add_resp.status_code == 200
    add_data = add_resp.json()
    push_key = add_data["created_key"]
    run_data = add_data["run"]
    push_stage = next(s for s in run_data["stages"] if s["key"] == push_key)
    assert push_stage["trigger_mode"] == "manual"
    assert push_stage["description"] == "推送当前任务分支到 origin"

    prompt = run_data["antigravity_prompt"]
    assert "手动触发" in prompt
    assert "严禁在自动流程中代为执行" in prompt
    assert f"[手动触发节点（严禁自动执行）] {push_key} / 提交推送git (git_push)" in prompt
    assert f"- [{push_key} / 提交推送git (git_push)]" not in prompt

    # Save to template and verify a new run created from it preserves trigger_mode="manual"
    tpl_resp = client.post(
        "/api/workflow-templates",
        json={"name": "含手动推送门禁模板", "run_id": run_id},
    )
    assert tpl_resp.status_code == 200
    tpl_id = tpl_resp.json()["template"]["id"]
    tpl_push = next(s for s in tpl_resp.json()["template"]["stages"] if s["key"] == push_key)
    assert tpl_push["trigger_mode"] == "manual"

    run2 = client.post(
        "/api/runs/manual",
        data={
            "title": "复用手动门禁模板",
            "description": "d2",
            "execution_mode": "client",
            "template_id": tpl_id,
        },
    ).json()
    run2_push = next(s for s in run2["stages"] if s["key"] == push_key)
    assert run2_push["trigger_mode"] == "manual"

    # Toggle trigger_mode via PATCH
    patch_auto = client.patch(
        f"/api/runs/{run_id}/nodes/{push_key}",
        json={"trigger_mode": "auto"},
    )
    assert patch_auto.status_code == 200
    assert next(s for s in patch_auto.json()["stages"] if s["key"] == push_key)["trigger_mode"] == "auto"

    patch_manual = client.patch(
        f"/api/runs/{run_id}/nodes/{push_key}",
        json={"trigger_mode": "manual"},
    )
    assert patch_manual.status_code == 200
    assert next(s for s in patch_manual.json()["stages"] if s["key"] == push_key)["trigger_mode"] == "manual"


def test_manual_trigger_stage_waiting_and_chain_stop(tmp_path: Path) -> None:
    repo, bare = _init_git_fixture(tmp_path)
    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(repo),
            "TARGET_COMMIT_BRANCH": "zlq-dev-bug",
        },
    )
    cfg = get_settings(env_file=env_file)
    app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    # Case A: manual node directly after deliver becomes waiting when deliver finishes
    run_a_id = client.post(
        "/api/runs/manual",
        data={"title": "交付后自动进入待手动执行", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]
    push_a_key = client.post(
        f"/api/runs/{run_a_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "提交推送git",
            "action_type": "git_push",
            "trigger_mode": "manual",
            "params": {"branch": ""},
        },
    ).json()["created_key"]

    prog_a = client.post(
        f"/api/runs/{run_a_id}/progress",
        json={
            "stage_key": "deliver",
            "stage_status": "done",
            "run_status": "completed",
            "message": "已完成本地提交",
            "deliver_result": {
                "committed": True,
                "pushed": False,
                "dry_run": True,
                "branch_name": "zlq-dev-bug",
                "commit_sha": "abc1234",
                "commit_message": "fix: test",
            },
        },
    )
    assert prog_a.status_code == 200
    stage_a = next(s for s in prog_a.json()["stages"] if s["key"] == push_a_key)
    assert stage_a["status"] == "waiting"

    # Case B: auto shell_cmd followed by manual git_push; continue_after stops before manual node
    run_b_id = client.post(
        "/api/runs/manual",
        data={"title": "链式执行遇手动节点暂停", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]

    shell_key = client.post(
        f"/api/runs/{run_b_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "检查工作区状态",
            "action_type": "shell_cmd",
            "trigger_mode": "auto",
            "params": {"command": "git status --short"},
        },
    ).json()["created_key"]

    push_b_key = client.post(
        f"/api/runs/{run_b_id}/nodes",
        json={
            "after_key": shell_key,
            "label": "提交推送git",
            "action_type": "git_push",
            "trigger_mode": "manual",
            "params": {"branch": "", "auto_commit": False, "create_mr": False},
        },
    ).json()["created_key"]

    # Create a local commit on zlq-dev-bug without pushing to origin yet
    (repo / "manual_gate_fix.txt").write_text("fixed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "manual_gate_fix.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "fix: local commit before manual push"], check=True, capture_output=True)
    local_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "zlq-dev-bug"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    client.post(
        f"/api/runs/{run_b_id}/progress",
        json={
            "stage_key": "deliver",
            "stage_status": "done",
            "deliver_result": {
                "committed": True,
                "pushed": False,
                "dry_run": True,
                "branch_name": "zlq-dev-bug",
                "commit_sha": local_sha[:7],
                "commit_message": "fix: local commit before manual push",
            },
        },
    )

    # Execute shell_key with continue_after=True; must stop before push_b_key
    exec_chain = client.post(
        f"/api/runs/{run_b_id}/nodes/{shell_key}/execute",
        json={"continue_after": True},
    )
    assert exec_chain.status_code == 200
    after_chain = _wait_stage_terminal(client, run_b_id, shell_key)
    assert next(s for s in after_chain["stages"] if s["key"] == shell_key)["status"] == "done"
    push_stage_after_chain = next(s for s in after_chain["stages"] if s["key"] == push_b_key)
    assert push_stage_after_chain["status"] == "waiting"

    remote_before = subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "zlq-dev-bug"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_before != local_sha

    # Explicitly execute the manual git_push node (with branch="" falling back to deliver_result.branch_name)
    exec_push = client.post(
        f"/api/runs/{run_b_id}/nodes/{push_b_key}/execute",
        json={"continue_after": False},
    )
    assert exec_push.status_code == 200
    after_push = _wait_stage_terminal(client, run_b_id, push_b_key)
    push_stage_done = next(s for s in after_push["stages"] if s["key"] == push_b_key)
    assert push_stage_done["status"] == "done"
    assert after_push["deliver_result"]["pushed"] is True
    assert after_push["deliver_result"]["dry_run"] is False
    assert after_push["deliver_result"]["branch_name"] == "zlq-dev-bug"

    remote_after = subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "zlq-dev-bug"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert remote_after == local_sha


def test_single_node_done_without_run_status_auto_completes_run(tmp_path: Path) -> None:
    from bugfix_workflow.node_executor import build_node_ai_prompt
    from bugfix_workflow.runner import WorkflowRunner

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

    # 1. Single AI node finishing without explicit run_status auto-completes run
    run_id = client.post(
        "/api/runs/manual",
        data={"title": "单节点无 run_status 自动完成", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]
    custom_key = client.post(
        f"/api/runs/{run_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "提交推送git",
            "action_type": "ai_task",
            "trigger_mode": "manual",
            "instruction": "提交并推送git",
        },
    ).json()["created_key"]

    # Mark built-in stages up to deliver done
    client.post(
        f"/api/runs/{run_id}/progress",
        json={"stage_key": "deliver", "stage_status": "done", "message": "本地提交完成"},
    )
    # Mark custom node running
    running_rec = client.post(
        f"/api/runs/{run_id}/progress",
        json={"stage_key": custom_key, "stage_status": "running", "run_status": "running", "message": "执行中"},
    ).json()
    assert running_rec["status"] == "running"

    runner_rec = WorkflowRunner(cfg).get_run(run_id)
    assert runner_rec is not None
    custom_stage = next(s for s in runner_rec.stages if s.key == custom_key)
    prompt = build_node_ai_prompt(cfg, runner_rec, custom_stage)
    assert "--run-status completed" in prompt

    # Report done WITHOUT run_status
    done_rec = client.post(
        f"/api/runs/{run_id}/progress",
        json={"stage_key": custom_key, "stage_status": "done", "message": "提交推送git 已完成"},
    ).json()
    assert done_rec["status"] == "completed"

    # 2. Persisted stuck state.json on disk self-heals on read
    state_path = Path(cfg.runs_dir) / run_id / "state.json"
    raw_state = json.loads(state_path.read_text(encoding="utf-8"))
    raw_state["status"] = "running"
    state_path.write_text(json.dumps(raw_state, ensure_ascii=False, indent=2), encoding="utf-8")
    healed = client.get(f"/api/runs/{run_id}")
    assert healed.status_code == 200
    assert healed.json()["status"] == "completed"

    # 3. Stage right before a manual gate finishing without run_status marks manual stage waiting & run completed
    run2_id = client.post(
        "/api/runs/manual",
        data={"title": "前置节点无 run_status 停在手动门禁", "description": "d", "execution_mode": "client"},
    ).json()["run_id"]
    gate_key = client.post(
        f"/api/runs/{run2_id}/nodes",
        json={
            "after_key": "deliver",
            "label": "提交推送git",
            "action_type": "git_push",
            "trigger_mode": "manual",
            "params": {"branch": ""},
        },
    ).json()["created_key"]

    client.post(
        f"/api/runs/{run2_id}/progress",
        json={"stage_key": "deliver", "stage_status": "running", "run_status": "running", "message": "交付中"},
    )
    gate_rec = client.post(
        f"/api/runs/{run2_id}/progress",
        json={"stage_key": "deliver", "stage_status": "done", "message": "已完成本地提交"},
    ).json()
    assert gate_rec["status"] == "completed"
    assert next(s for s in gate_rec["stages"] if s["key"] == gate_key)["status"] == "waiting"



