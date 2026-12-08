"""Tests for Antigravity ConversationService client, model source tracking, and Web dispatch."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.web.app import create_app


def test_antigravity_client_create_and_get_state() -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Connect-Protocol-Version") == "1"
        assert request.headers.get("x-antigravity-csrf-token") == "csrf-secret"
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "body": body})
        if request.url.path.endswith("/CreateConversation"):
            return httpx.Response(200, json={"conversation": {"id": "conv-abc-123"}})
        if request.url.path.endswith("/GetConversation"):
            return httpx.Response(200, json={"conversation": {"id": "conv-abc-123", "state": {"runState": "RUN_STATE_RUNNING"}}})
        return httpx.Response(404)

    client = AntigravityClient(
        ls_address="127.0.0.1:50000",
        csrf_token="csrf-secret",
        project_id="outside-of-project",
        transport=httpx.MockTransport(handler),
    )
    assert client.is_available is True

    conv_id = client.create_conversation("修复 HAFACTORY-219", "请执行修复", model="gemini-4-neon-high")
    assert conv_id == "conv-abc-123"
    assert "projectId" not in captured[0]["body"]
    assert captured[0]["body"]["model"] == "gemini-4-neon-high"
    assert captured[0]["body"]["prompt"] == [{"text": "请执行修复"}]

    conv_id_proj = client.create_conversation(
        "修复 HAFACTORY-220",
        "在目标项目执行",
        model="gemini-4-neon-high",
        project_id="2f230ca0-aede-4742-a3ce-f0ab4d806128",
    )
    assert conv_id_proj == "conv-abc-123"
    assert captured[1]["body"]["projectId"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"

    run_state = client.get_conversation_run_state(conv_id)
    assert run_state == "RUN_STATE_RUNNING"

    # Passing model=None or model="client_default" omits "model" from CreateConversation payload
    client.create_conversation("默认模型测试1", "请执行", model=None)
    assert "model" not in captured[2]["body"]

    client.create_conversation("默认模型测试2", "请执行", model="client_default")
    assert "model" not in captured[3]["body"]


def test_web_auto_dispatch_client_mode_and_model_source(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "zlq-dev-bug"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "ha-test"], check=True, capture_output=True)

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(repo),
            "ANTIGRAVITY_TARGET_PROJECT_ID": "2f230ca0-aede-4742-a3ce-f0ab4d806128",
        },
    )
    cfg = get_settings(env_file=env_file)

    created_calls: list[dict[str, object]] = []

    def ag_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/CreateConversation"):
            created_calls.append(body)
            return httpx.Response(200, json={"conversation": {"id": f"conv-{len(created_calls)}"}})
        if request.url.path.endswith("/GetConversation"):
            return httpx.Response(200, json={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}})
        return httpx.Response(404)

    def make_ag() -> AntigravityClient:
        return AntigravityClient(
            ls_address="127.0.0.1:50000",
            csrf_token="super-secret-csrf",
            transport=httpx.MockTransport(ag_handler),
        )

    app = create_app(settings=cfg, env_path=env_file, ag_client_factory=make_ag)
    client = TestClient(app)

    home_resp = client.get("/")
    assert home_resp.status_code == 200
    html = home_resp.text
    assert 'id="webModelPickerWrap" style="margin-bottom:4px; display:none;"' in html
    assert 'id="setTargetProjectId"' in html
    assert 'id="manualSubmitBar"' in html
    assert "/static/js/state.js" in html
    state_js_resp = client.get("/static/js/state.js")
    assert state_js_resp.status_code == 200
    assert "let executionMode = 'web';" in state_js_resp.text
    assert "网页模型" not in html
    assert "网页指定模型" not in html

    settings_resp = client.get("/api/settings")
    assert settings_resp.status_code == 200
    sdata = settings_resp.json()
    assert sdata["antigravity_connected"] is True
    assert sdata["antigravity_model"] == "gemini-4-neon-high"
    assert sdata["antigravity_target_project_id"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"
    assert sdata["target_commit_branch"] == "zlq-dev-bug"
    assert "super-secret-csrf" not in settings_resp.text

    # Updating target project id via /api/settings persists and takes effect
    save_proj = client.post(
        "/api/settings",
        json={"antigravity_target_project_id": "2f230ca0-aede-4742-a3ce-f0ab4d806128"},
    )
    assert save_proj.status_code == 200
    assert save_proj.json()["settings"]["antigravity_target_project_id"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"

    branches_resp = client.get("/api/branches")
    assert branches_resp.status_code == 200
    bdata = branches_resp.json()
    assert bdata["default_commit_branch"] == "zlq-dev-bug"
    assert "zlq-dev-bug" in bdata["branches"]
    assert "ha-test" in bdata["branches"]
    assert "dev" in bdata["branches"]

    # 0. Omitting execution_mode defaults to target-project web dispatch with configured projectId
    default_dispatch_resp = client.post(
        "/api/runs/manual",
        data={"title": "默认目标项目新建对话测试", "description": "desc"},
    )
    assert default_dispatch_resp.status_code == 200
    default_dispatch_rec = default_dispatch_resp.json()
    assert default_dispatch_rec["status"] == "running"
    assert default_dispatch_rec["options"]["model_source"] == "web"
    assert default_dispatch_rec["options"]["model"] == "gemini-4-neon-high"
    assert len(created_calls) == 1
    assert created_calls[0]["projectId"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"
    assert created_calls[0]["model"] == "gemini-4-neon-high"

    # 1. execution_mode="client" stays ready without calling CreateConversation and defaults branch to zlq-dev-bug
    client_resp = client.post(
        "/api/runs/manual",
        data={"title": "客户端执行测试", "description": "desc", "execution_mode": "client", "commit_branch": "zlq-dev-bug"},
    )
    assert client_resp.status_code == 200
    client_rec = client_resp.json()
    assert client_rec["status"] == "ready"
    assert client_rec["options"]["commit_branch"] == "zlq-dev-bug"
    assert "--branch zlq-dev-bug" in client_rec["antigravity_prompt"]
    assert client_rec["options"]["model_source"] == "client"
    assert client_rec["options"]["model_label"] == "跟随客户端当前模型"
    assert len(created_calls) == 1

    # CLI step-update updates model_source & model_label
    monkeypatch.setattr(cli_mod, "get_settings", lambda: get_settings(env_file=env_file))
    cli_runner = CliRunner()
    upd = cli_runner.invoke(
        cli_mod.app,
        [
            "ops",
            "step-update",
            "--run-id",
            client_rec["run_id"],
            "--stage",
            "rules",
            "--stage-status",
            "running",
            "--model-source",
            "client",
            "--model-label",
            "Orchestrator Gemini 4 Neon High",
            "--message",
            "客户端开始执行",
        ],
    )
    assert upd.exit_code == 0, upd.output
    refreshed = client.get(f"/api/runs/{client_rec['run_id']}").json()
    assert refreshed["options"]["model_source"] == "client"
    assert refreshed["options"]["model_label"] == "Orchestrator Gemini 4 Neon High"

    # 2. execution_mode="web" uses default gemini-4-neon-high and records web source + target projectId
    web_default = client.post(
        "/api/runs/manual",
        data={"title": "网页模型测试", "description": "desc", "execution_mode": "web"},
    )
    assert web_default.status_code == 200
    wrec = web_default.json()
    assert wrec["status"] == "running"
    assert wrec["options"]["model_source"] == "web"
    assert wrec["options"]["model_label"] == "Gemini 4 Neon High"
    assert created_calls[1]["model"] == "gemini-4-neon-high"
    assert created_calls[1]["projectId"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"

    # 3. Dispatching an existing ready task sets model_source="web" and selected model label + target projectId
    client.post(
        f"/api/runs/{wrec['run_id']}/progress",
        json={"run_status": "ready", "stage_key": "rules", "stage_status": "waiting", "message": "重置"},
    )
    disp_resp = client.post(
        f"/api/runs/{wrec['run_id']}/dispatch",
        json={"model": "gemini-4-carbon-high", "commit_branch": "ha-test"},
    )
    assert disp_resp.status_code == 200
    disp_rec = disp_resp.json()
    assert disp_rec["options"]["model_source"] == "web"
    assert disp_rec["options"]["model_label"] == "Gemini 4 Carbon High"
    assert disp_rec["options"]["commit_branch"] == "ha-test"
    assert "--branch ha-test" in disp_rec["antigravity_prompt"]
    assert created_calls[2]["model"] == "gemini-4-carbon-high"
    assert created_calls[2]["projectId"] == "2f230ca0-aede-4742-a3ce-f0ab4d806128"

    # 4. Dispatching with model="client_default" omits "model" and labels as 跟随客户端默认
    client.post(
        f"/api/runs/{wrec['run_id']}/progress",
        json={"run_status": "ready", "stage_key": "rules", "stage_status": "waiting", "message": "重置"},
    )
    disp_default = client.post(
        f"/api/runs/{wrec['run_id']}/dispatch",
        json={"model": "client_default", "commit_branch": "ha-test"},
    )
    assert disp_default.status_code == 200
    disp_def_rec = disp_default.json()
    assert disp_def_rec["options"]["model"] == ""
    assert disp_def_rec["options"]["model_label"] == "跟随客户端默认"
    assert "model" not in created_calls[3]


def test_reconcile_deleted_antigravity_conversation(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(tmp_path),
            "ANTIGRAVITY_TARGET_PROJECT_ID": "2f230ca0-aede-4742-a3ce-f0ab4d806128",
        },
    )
    cfg = get_settings(env_file=env_file)
    deleted_ids: set[str] = set()

    def ag_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/CreateConversation"):
            return httpx.Response(200, json={"conversation": {"id": "conv-del-1"}})
        if request.url.path.endswith("/GetConversation"):
            cid = body.get("conversationId", "")
            if cid in deleted_ids:
                return httpx.Response(
                    404,
                    json={"code": "not_found", "message": f"not_found: conversation {cid} not found"},
                )
            return httpx.Response(200, json={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}})
        return httpx.Response(404)

    app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(
            ls_address="127.0.0.1:50000",
            csrf_token="secret",
            transport=httpx.MockTransport(ag_handler),
        ),
    )
    client = TestClient(app)

    rec = client.post("/api/runs/manual", data={"title": "对话删除自愈测试", "description": "desc"}).json()
    assert rec["status"] == "running"
    run_id = rec["run_id"]

    # Simulate the Antigravity conversation getting deleted outside the web process
    deleted_ids.add("conv-del-1")
    reconciled = client.get(f"/api/runs/{run_id}").json()
    assert reconciled["status"] == "handoff"
    assert "对话已不存在" in reconciled["error"]
    rules_stage = next(s for s in reconciled["stages"] if s["key"] == "rules")
    assert rules_stage["status"] == "failed"


async def test_mcp_bugfix_api_handles_json_string_body(tmp_path: Path, monkeypatch) -> None:
    import bugfix_workflow.mcp_server as mcp_mod

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(tmp_path),
        },
    )
    cfg = get_settings(env_file=env_file)
    test_app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    monkeypatch.setattr(mcp_mod, "_get_asgi_app", lambda: test_app)

    # mcp 2.x pre_parse_json converts JSON-looking body_text into a dict before Pydantic validation
    res = await mcp_mod.mcp.call_tool(
        "bugfix_api",
        {
            "method": "POST",
            "path": "/api/runs/jira",
            "headers": {"content-type": "application/json"},
            "body_text": json.dumps({"issue_key": "HAFACTORY-219", "execution_mode": "client"}),
        },
    )
    sc = getattr(res, "structured_content", None) or {}
    assert getattr(res, "is_error", False) is False
    assert sc["status"] == 400
    assert "Jira 凭据未配置" in sc["body_text"]


async def test_mcp_bugfix_api_handles_manual_form_data_and_files(tmp_path: Path, monkeypatch) -> None:
    import bugfix_workflow.mcp_server as mcp_mod

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(tmp_path),
        },
    )
    cfg = get_settings(env_file=env_file)
    test_app = create_app(
        settings=cfg,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    monkeypatch.setattr(mcp_mod, "_get_asgi_app", lambda: test_app)

    png_bytes = b"\x89PNG\r\n\x1a\nfake-image"
    res = await mcp_mod.mcp.call_tool(
        "bugfix_api",
        {
            "method": "POST",
            "path": "/api/runs/manual",
            "form_fields": [
                ["title", "上传截图手动创建任务"],
                ["description", "验证 FormData 与截图上传"],
                ["submit_mr", "false"],
                ["run_typecheck", "false"],
                ["auto_claim", "false"],
                ["commit_branch", "zlq-dev-bug"],
                ["model", ""],
                ["execution_mode", "client"],
                ["template_id", "builtin_minimal"],
            ],
            "form_files": [
                {
                    "field": "images",
                    "filename": "bug.png",
                    "content_type": "image/png",
                    "data_base64": base64.b64encode(png_bytes).decode("ascii"),
                }
            ],
        },
    )
    sc = getattr(res, "structured_content", None) or {}
    assert getattr(res, "is_error", False) is False
    assert sc["status"] == 200
    body = json.loads(sc["body_text"])
    assert body["bug"]["title"] == "上传截图手动创建任务"
    assert body["template_id"] == "builtin_minimal"
    assert len(body["attachments"]) == 1

    res_no_file = await mcp_mod.mcp.call_tool(
        "bugfix_api",
        {
            "method": "POST",
            "path": "/api/runs/manual",
            "form_fields": [
                ["title", "纯文本手动任务"],
                ["description", "无截图"],
                ["execution_mode", "client"],
            ],
        },
    )
    sc_no_file = getattr(res_no_file, "structured_content", None) or {}
    assert getattr(res_no_file, "is_error", False) is False
    assert sc_no_file["status"] == 200
    assert json.loads(sc_no_file["body_text"])["bug"]["title"] == "纯文本手动任务"


async def test_mcp_open_bugfix_panel_omits_global_sidebar_entrypoint() -> None:
    import bugfix_workflow.mcp_server as mcp_mod

    tools = await mcp_mod.mcp.list_tools()
    panel_tool = next(t for t in tools if t.name == "open_bugfix_panel")
    ui_meta = (panel_tool.meta or {}).get("com.google.antigravity/ui") or {}
    entrypoints = ui_meta.get("entrypoints") or []
    assert entrypoints == [{"type": "aux_pane", "title": "AutoFlow"}]


async def test_mcp_create_auto_run_and_dynamic_stage_tools(tmp_path: Path, monkeypatch) -> None:
    import httpx
    import bugfix_workflow.mcp_server as mcp_mod

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(tmp_path),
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

    create_res = await mcp_mod.mcp.call_tool(
        "create_auto_run",
        {
            "title": "对话直接发起动态任务",
            "description": "不选模板自动生成流程",
            "stages": [
                {"key": "research", "label": "调研分析"},
                {"key": "implement", "label": "编写实现"},
            ],
        },
    )
    assert getattr(create_res, "is_error", False) is False
    sc = getattr(create_res, "structured_content", None) or {}
    run_id = sc["run_id"]
    assert [s["key"] for s in sc["stages"]] == ["research", "implement"]

    set_res = await mcp_mod.mcp.call_tool(
        "set_run_stages",
        {
            "run_id": run_id,
            "stages": [
                {"key": "research", "label": "调研分析"},
                {"key": "implement", "label": "编写实现"},
                {"key": "verify", "label": "验证输出"},
            ],
            "message": "补充验证阶段",
        },
    )
    assert getattr(set_res, "is_error", False) is False
    assert [s["key"] for s in (getattr(set_res, "structured_content", None) or {})["stages"]] == [
        "research",
        "implement",
        "verify",
    ]

    upd_res = await mcp_mod.mcp.call_tool(
        "update_run_stage",
        {
            "run_id": run_id,
            "stage_key": "verify",
            "stage_status": "done",
            "message": "验证完成",
            "run_status": "completed",
        },
    )
    assert getattr(upd_res, "is_error", False) is False
    upd_sc = getattr(upd_res, "structured_content", None) or {}
    assert upd_sc["stages"][2]["status"] == "done"


