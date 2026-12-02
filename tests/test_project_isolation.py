"""Tests for per-project context detection, settings isolation, and run filtering."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.models import BugInput, RunRecord
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.app import create_app

INJECT_JS = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/native/composer-entry/inject.js"
BRIDGE_DIST = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/mcp-bridge/dist/bridge.iife.js"


def _init_git_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Dev"], check=True)
    (path / "README.md").write_text(f"# {path.name}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "chore: init"], check=True, capture_output=True)


def _ctx_header(project_id: str, project_name: str, repo_path: str | Path, view_mode: str = "draft") -> dict[str, str]:
    payload = {
        "projectId": project_id,
        "projectName": project_name,
        "repoPath": str(repo_path),
        "viewMode": view_mode,
    }
    return {"x-bugfix-context": quote(json.dumps(payload, ensure_ascii=False))}


def test_runs_and_settings_are_isolated_per_project(tmp_path: Path) -> None:
    ha_repo = tmp_path / "ha-car-factory-web"
    _init_git_repo(ha_repo, branch="dev")
    subprocess.run(["git", "-C", str(ha_repo), "checkout", "-b", "zlq-dev-bug"], check=True, capture_output=True)

    other_repo = tmp_path / "auto-bugfix-workflow"
    _init_git_repo(other_repo, branch="main")

    nongit_repo = tmp_path / "plain-folder"
    nongit_repo.mkdir()

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(ha_repo),
            "TARGET_COMMIT_BRANCH": "zlq-dev-bug",
            "TARGET_BASE_BRANCH": "dev",
            "ANTIGRAVITY_TARGET_PROJECT_ID": "proj-ha-111",
            "JIRA_PROJECT_KEY": "HAFACTORY",
            "JIRA_QUICK_FILTER_ID": "235",
            "GITLAB_PROJECT_PATH": "mes-car/ha-car-factory/ha-car-factory-web",
        },
    )
    cfg = get_settings(env_file=env_file)
    runner = WorkflowRunner(cfg)

    # Seed a legacy run (empty project_id and repo_path) -> belongs only to default HA project
    legacy = RunRecord(
        run_id="legacy001",
        status="completed",
        current_node="deliver",
        bug=BugInput(source="jira", issue_key="HAFACTORY-219", title="Legacy HA bug"),
    )
    runner.save_record(legacy)

    created_calls: list[dict[str, object]] = []

    def ag_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path.endswith("/CreateConversation"):
            created_calls.append(body)
            return httpx.Response(200, json={"conversation": {"id": f"conv-{len(created_calls)}"}})
        if request.url.path.endswith("/GetConversation"):
            return httpx.Response(200, json={"conversation": {"state": {"runState": "RUN_STATE_RUNNING"}}})
        return httpx.Response(404)

    app = create_app(
        settings=cfg,
        runner=runner,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(
            ls_address="127.0.0.1:50000",
            csrf_token="secret",
            transport=httpx.MockTransport(ag_handler),
        ),
    )
    client = TestClient(app)

    ha_hdr = _ctx_header("proj-ha-111", "ha-car-factory-web", ha_repo)
    other_hdr = _ctx_header("proj-auto-222", "auto-bugfix-workflow", other_repo)
    nongit_hdr = _ctx_header("proj-plain-333", "plain-folder", nongit_repo)

    # 1. Settings in auto-bugfix-workflow must NOT leak HA project defaults
    s_other = client.get("/api/settings", headers=other_hdr).json()
    assert s_other["active_project_id"] == "proj-auto-222"
    assert s_other["active_project_name"] == "auto-bugfix-workflow"
    assert s_other["active_repo_path"] == str(other_repo.resolve())
    assert s_other["target_repo_name"] == "auto-bugfix-workflow"
    assert s_other["jira_project_key"] == ""
    assert s_other["target_commit_branch"] == "main"
    assert s_other["target_base_branch"] == "main"
    assert s_other["is_default_project"] is False
    assert s_other["is_git_repo"] is True

    # Non-git project reflects is_git_repo=False and empty branches
    s_plain = client.get("/api/settings", headers=nongit_hdr).json()
    assert s_plain["is_git_repo"] is False
    assert s_plain["target_commit_branch"] == ""
    b_plain = client.get("/api/branches", headers=nongit_hdr).json()
    assert b_plain["is_git_repo"] is False
    assert b_plain["branches"] == []

    # Branches in auto-bugfix-workflow only show main, NOT zlq-dev-bug
    b_other = client.get("/api/branches", headers=other_hdr).json()
    assert b_other["branches"] == ["main"]
    assert b_other["default_commit_branch"] == "main"

    # 2. Legacy HA run is visible in HA, but HIDDEN in auto-bugfix-workflow
    ha_runs = client.get("/api/runs?summary=1", headers=ha_hdr).json()["runs"]
    assert [r["run_id"] for r in ha_runs] == ["legacy001"]

    other_runs_before = client.get("/api/runs?summary=1", headers=other_hdr).json()["runs"]
    assert other_runs_before == []

    # 3. Create a task in auto-bugfix-workflow -> dispatches to proj-auto-222 & records repo_path
    created_other = client.post(
        "/api/runs/manual",
        headers=other_hdr,
        data={"title": "修复项目隔离问题", "description": "desc"},
    ).json()
    assert created_other["project_id"] == "proj-auto-222"
    assert created_other["project_name"] == "auto-bugfix-workflow"
    assert created_other["repo_path"] == str(other_repo.resolve())
    assert str(other_repo.resolve()) in created_other["antigravity_prompt"]
    assert created_calls[0]["projectId"] == "proj-auto-222"

    # Create a ready client task in HA
    created_ha_ready = client.post(
        "/api/runs/manual",
        headers=ha_hdr,
        data={"title": "HA 新任务", "description": "d", "execution_mode": "client"},
    ).json()
    assert created_ha_ready["project_id"] == "proj-ha-111"

    # Verify strict bidirectional isolation
    ha_ids = {r["run_id"] for r in client.get("/api/runs?summary=1", headers=ha_hdr).json()["runs"]}
    other_ids = {r["run_id"] for r in client.get("/api/runs?summary=1", headers=other_hdr).json()["runs"]}
    assert ha_ids == {"legacy001", created_ha_ready["run_id"]}
    assert other_ids == {created_other["run_id"]}

    # Auto-claim queue count is also scoped per project
    assert client.get("/api/auto-claim/status", headers=ha_hdr).json()["ready_queue_count"] == 1
    assert client.get("/api/auto-claim/status", headers=other_hdr).json()["ready_queue_count"] == 0

    # 4. Saving per-project settings for auto-bugfix-workflow must NOT clobber HA's .env
    save_other = client.post(
        "/api/settings",
        headers=other_hdr,
        json={"jira_project_key": "AUTOBUG", "jira_quick_filter_id": 99},
    )
    assert save_other.status_code == 200
    assert save_other.json()["settings"]["jira_project_key"] == "AUTOBUG"
    assert get_settings(env_file=env_file).jira_project_key == "HAFACTORY"
    assert client.get("/api/settings", headers=ha_hdr).json()["jira_project_key"] == "HAFACTORY"

    # 5. Executing a shell_cmd node on the auto-bugfix-workflow run runs inside other_repo
    add_node = client.post(
        f"/api/runs/{created_other['run_id']}/nodes",
        json={"after_key": "deliver", "label": "检查当前目录", "action_type": "shell_cmd", "params": {"command": "pwd"}},
    ).json()
    cmd_key = add_node["created_key"]
    exec_resp = client.post(
        f"/api/runs/{created_other['run_id']}/nodes/{cmd_key}/execute",
        json={"execution_mode": "web"},
    )
    assert exec_resp.status_code == 200
    deadline = time.time() + 5.0
    final_stage = None
    while time.time() < deadline:
        run_data = client.get(f"/api/runs/{created_other['run_id']}").json()
        st = next(s for s in run_data["stages"] if s["key"] == cmd_key)
        if st["status"] in ("done", "failed"):
            final_stage = st
            break
        time.sleep(0.05)
    assert final_stage is not None
    assert final_stage["status"] == "done"
    assert str(other_repo.resolve()) in final_stage["output_log"]


def test_ops_cli_resolves_repo_from_run_id(tmp_path: Path, monkeypatch) -> None:
    ha_repo = tmp_path / "ha-car-factory-web"
    _init_git_repo(ha_repo, branch="dev")
    other_repo = tmp_path / "auto-bugfix-workflow"
    _init_git_repo(other_repo, branch="main")
    (other_repo / "marker.txt").write_text("from auto-bugfix-workflow\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(other_repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(other_repo), "commit", "-m", "feat: marker"], check=True, capture_output=True)

    env_file = tmp_path / ".env"
    update_env_file(
        env_file,
        {
            "RUNS_DIR": str(tmp_path / "runs"),
            "WORKTREE_ROOT": str(tmp_path / "wt"),
            "TARGET_REPO_PATH": str(ha_repo),
            "TARGET_BASE_BRANCH": "dev",
        },
    )
    cfg = get_settings(env_file=env_file)
    runner = WorkflowRunner(cfg)
    rec = RunRecord(
        run_id="runother1",
        project_id="proj-auto-222",
        project_name="auto-bugfix-workflow",
        repo_path=str(other_repo.resolve()),
        status="ready",
        current_node="intake",
        bug=BugInput(source="manual", title="CLI repo check"),
    )
    runner.save_record(rec)

    monkeypatch.setattr(cli_mod, "get_settings", lambda: get_settings(env_file=env_file))
    cli_runner = CliRunner()
    res = cli_runner.invoke(
        cli_mod.app,
        ["ops", "worktree-create", "--run-id", "runother1", "--branch", "main"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    wt = Path(data["worktree_path"])
    assert (wt / "marker.txt").is_file()
    assert data["branch_name"] == "main"


def test_inject_and_bridge_exchange_active_project_context() -> None:
    node_bin = subprocess.run(["which", "node"], capture_output=True, text=True)
    if node_bin.returncode != 0:
        return

    inject_harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(INJECT_JS))}, 'utf8');

function makeEl(tag) {{
  return {{
    tagName: tag.toUpperCase(),
    id: '',
    attrs: {{}},
    children: [],
    parentNode: null,
    parentElement: null,
    listeners: {{}},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    addEventListener(type, fn) {{ (this.listeners[type] ||= []).push(fn); }},
    getBoundingClientRect() {{ return {{ width: 320, height: 48 }}; }},
    appendChild(child) {{ child.parentNode = this; child.parentElement = this; this.children.push(child); return child; }},
    removeChild(child) {{ this.children = this.children.filter(c => c !== child); }},
    querySelector(sel) {{
      if (sel === ':scope > div') return this.children.find(c => c.tagName === 'DIV') || null;
      return null;
    }},
  }};
}}

const footer = makeEl('div');
const leftGroup = makeEl('div');
footer.appendChild(leftGroup);

const ce = makeEl('div');
const pms = {{
  projectsStateProvider: {{
    getState() {{
      return [
        {{
          project: {{
            id: 'proj-ha-111',
            name: 'ha-car-factory-web',
            projectResources: {{ resources: [{{ type: {{ case: 'folderUri', value: 'file:///Users/zlq/code/wqgk/ha-car-factory-web' }} }}] }},
          }},
        }},
        {{
          project: {{
            id: 'proj-auto-222',
            name: 'auto-bugfix-workflow',
            projectResources: {{ resources: [{{ type: {{ case: 'gitFolder', value: {{ folderUri: 'file:///Users/zlq/code/wqgk/auto-bugfix-workflow' }} }} }}] }},
          }},
        }},
      ];
    }},
  }},
}};
ce.__reactFiber$test = {{
  tag: 10,
  memoizedProps: {{ value: {{ core: {{ projectManagementService: pms }} }} }},
  return: null,
}};

const doc = {{
  body: makeEl('body'),
  createElement: makeEl,
  getElementById(id) {{ return leftGroup.children.find(c => c.id === id) || null; }},
  querySelectorAll(sel) {{
    if (sel === '[data-agent-composer-root]') return [footer];
    if (sel.includes('Message input')) return [ce];
    return [];
  }},
  querySelector() {{ return null; }},
}};
const winListeners = {{}};
const win = {{
  location: {{ pathname: '/', search: '?project=proj-auto-222', origin: 'https://127.0.0.1:62672' }},
  addEventListener(type, fn) {{ (winListeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{ winListeners[type] = (winListeners[type] || []).filter(f => f !== fn); }},
}};

const ctx = vm.createContext({{
  window: win,
  document: doc,
  URL,
  URLSearchParams,
  setTimeout: (fn) => {{ fn(); return 0; }},
}});
vm.runInContext(src, ctx);

const replies = [];
winListeners.message[0]({{
  origin: 'https://abc.scf.usercontent.goog',
  source: {{ postMessage(msg) {{ replies.push(msg); }} }},
  data: {{ type: 'ha-bugfix:context-ping', requestId: 'c1' }},
}});
console.log(JSON.stringify(replies[0]));
"""
    proc = subprocess.run(["node", "-e", inject_harness], capture_output=True, text=True, check=True)
    pong = json.loads(proc.stdout)
    assert pong["type"] == "ha-bugfix:context-pong"
    assert pong["context"]["projectId"] == "proj-auto-222"
    assert pong["context"]["projectName"] == "auto-bugfix-workflow"
    assert pong["context"]["repoPath"] == "/Users/zlq/code/wqgk/auto-bugfix-workflow"
    assert pong["context"]["viewMode"] == "draft"
    assert len(pong["context"]["projects"]) == 2

    # Verify bridge.iife.js probes context-ping and attaches x-bugfix-context header on /api/* fetch
    bridge_harness = f"""
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync({json.dumps(str(BRIDGE_DIST))}, 'utf8');

const capturedTools = [];
const listeners = {{}};
const docEl = {{ dataset: {{}}, style: {{ colorScheme: '', setProperty() {{}} }}, setAttribute() {{}} }};
const doc = {{ documentElement: docEl, body: null, addEventListener() {{}}, querySelectorAll() {{ return []; }}, createElement() {{ return {{ style: {{}} }}; }} }};
const parentWin = {{
  postMessage(msg) {{
    if (msg.method === 'ui/initialize') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{
                protocolVersion: '2026-01-26',
                hostCapabilities: {{ serverTools: {{}}, message: {{ text: {{}} }} }},
                hostContext: {{ theme: 'dark' }},
              }},
            }},
          }});
        }}
      }});
    }} else if (msg.type === 'ha-bugfix:context-ping') {{
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              type: 'ha-bugfix:context-pong',
              requestId: msg.requestId,
              context: {{ projectId: 'proj-auto-222', projectName: 'auto-bugfix-workflow', repoPath: '/Users/zlq/code/wqgk/auto-bugfix-workflow', viewMode: 'draft' }},
            }},
          }});
        }}
      }});
    }} else if (msg.method === 'tools/call') {{
      capturedTools.push(msg.params.arguments);
      queueMicrotask(() => {{
        for (const fn of listeners.message || []) {{
          fn({{
            source: parentWin,
            data: {{
              jsonrpc: '2.0',
              id: msg.id,
              result: {{ structuredContent: {{ status: 200, content_type: 'application/json', body_text: '{{}}' }} }},
            }},
          }});
        }}
      }});
    }}
  }},
}};
const win = {{
  parent: parentWin,
  top: parentWin,
  fetch: () => Promise.reject(new Error('should not call native fetch')),
  addEventListener(type, fn) {{ (listeners[type] ||= []).push(fn); }},
  removeEventListener(type, fn) {{ listeners[type] = (listeners[type] || []).filter(f => f !== fn); }},
  dispatchEvent() {{}},
  alert() {{}},
}};
const ctx = vm.createContext({{
  window: win,
  document: doc,
  Headers,
  Response,
  CustomEvent: function(name, opts) {{ this.type = name; this.detail = opts && opts.detail; }},
  MutationObserver: function() {{ return {{ observe() {{}} }}; }},
  setTimeout,
  clearTimeout,
  queueMicrotask,
}});
vm.runInContext(src, ctx);
(async () => {{
  await win.__AGY_MCP_APP__.ready;
  await win.fetch('/api/runs?summary=1');
  console.log(JSON.stringify({{
    ctx: win.__AGY_MCP_APP__.getProjectContext(),
    headers: capturedTools[0].headers,
  }}));
}})();
"""
    proc2 = subprocess.run(["node", "-e", bridge_harness], capture_output=True, text=True, check=True)
    bdata = json.loads(proc2.stdout)
    assert bdata["ctx"]["projectId"] == "proj-auto-222"
    assert "x-bugfix-context" in bdata["headers"]
    decoded_hdr = json.loads(httpx.URL("http://x?" + "v=" + bdata["headers"]["x-bugfix-context"]).params["v"])
    assert decoded_hdr["projectName"] == "auto-bugfix-workflow"
