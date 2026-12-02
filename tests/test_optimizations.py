"""Regression tests for reliability, security, concurrency, and performance optimizations."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import Settings
from bugfix_workflow.graph import WorkflowDependencies, run_workflow
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.integrations.jira_client import JiraClient, JiraClientError
from bugfix_workflow.models import (
    BugInput,
    CommandCheckResult,
    FixPlan,
    ReviewResult,
    RunOptions,
    TriageResult,
    VerifyResult,
)
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.app import create_app
from bugfix_workflow.workspace.git_sandbox import GitSandbox
from bugfix_workflow.workspace.rules_loader import discover_available_rules, load_project_rules


def test_save_settings_preserves_runner_subscribers_and_checkpointer(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    settings = Settings(
        target_repo_path=tmp_path,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    runner = WorkflowRunner(settings)
    app = create_app(
        settings=settings,
        runner=runner,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    # Register a fake SSE subscriber on the original runner
    loop = asyncio.new_event_loop()
    try:
        q: asyncio.Queue[Any] = asyncio.Queue()
        runner._subscribers["run-sse-1"] = [(loop, q)]
        orig_checkpointer = runner._checkpointer

        resp = client.post(
            "/api/settings",
            json={"jira_username": "tester", "jira_auth_type": "basic"},
        )
        assert resp.status_code == 200
        assert "run-sse-1" in runner._subscribers
        assert runner._checkpointer is orig_checkpointer
        assert runner.settings.jira_username == "tester"
    finally:
        loop.close()


def test_csrf_origin_guard_blocks_untrusted_origin_on_mutations(tmp_path: Path) -> None:
    settings = Settings(
        target_repo_path=tmp_path,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    app = create_app(
        settings=settings,
        env_path=tmp_path / ".env",
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    blocked = client.post(
        "/api/runs/manual",
        headers={"Origin": "https://evil.example"},
        data={"title": "csrf test"},
    )
    assert blocked.status_code == 403

    allowed_local = client.post(
        "/api/runs/manual",
        headers={"Origin": "http://127.0.0.1:8765"},
        data={"title": "local test"},
    )
    assert allowed_local.status_code == 200

    allowed_sandbox = client.post(
        "/api/runs/manual",
        headers={"Origin": "null"},
        data={"title": "sandbox iframe test"},
    )
    assert allowed_sandbox.status_code == 200


def test_graph_preserves_on_step_events(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "src").mkdir()
    (repo / "src" / "Demo.vue").write_text("<template><div>broken</div></template>\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)

    class _StepStructured:
        def __init__(self, schema: type) -> None:
            self.schema = schema

        def invoke(self, _messages: Any) -> Any:
            if self.schema is TriageResult:
                return TriageResult(bug_summary="summary", suspected_areas=["Demo.vue"])
            if self.schema is FixPlan:
                return FixPlan(
                    root_cause="broken text",
                    target_files=["src/Demo.vue"],
                    steps=["replace broken with fixed"],
                )
            return ReviewResult(approved=True, mr_title="fix(demo): fix", mr_description="ok")

    class _StepBound:
        def __init__(self, llm: "_StepLLM") -> None:
            self.llm = llm

        def invoke(self, _messages: Any) -> AIMessage:
            if self.llm.mode == "locate":
                if self.llm.locate_calls == 0:
                    self.llm.locate_calls += 1
                    return AIMessage(
                        content="",
                        tool_calls=[{"id": "t1", "name": "read_file", "args": {"path": "src/Demo.vue"}}],
                    )
                return AIMessage(content="located")
            if self.llm.patch_calls == 0:
                self.llm.patch_calls += 1
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "t2",
                            "name": "edit_file",
                            "args": {
                                "path": "src/Demo.vue",
                                "target_text": "<div>broken</div>",
                                "replacement_text": "<div>fixed</div>",
                            },
                        }
                    ],
                )
            return AIMessage(content="patched")

    class _StepLLM:
        def __init__(self) -> None:
            self.mode = "locate"
            self.locate_calls = 0
            self.patch_calls = 0

        def with_structured_output(self, schema: type) -> _StepStructured:
            return _StepStructured(schema)

        def bind_tools(self, tools: list[Any]) -> _StepBound:
            self.mode = "patch" if any(t.name == "edit_file" for t in tools) else "locate"
            return _StepBound(self)

    settings = Settings(target_repo_path=repo, worktree_root=tmp_path / "wt", runs_dir=tmp_path / "runs")
    llm = _StepLLM()
    rec = run_workflow(
        settings,
        BugInput(source="manual", title="step events test"),
        options=RunOptions(submit_mr=False),
        deps=WorkflowDependencies(
            llm_factory=lambda _fast: llm,
            verifier_fn=lambda _wt, _ch, _tc, _ut: VerifyResult(
                passed=True,
                checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0)],
                summary="ok",
            ),
        ),
    )
    messages = [ev.message for ev in rec.events]
    assert any("read_file" in m for m in messages)
    assert any("edit_file" in m for m in messages)


def test_jira_client_skips_zero_quickfilter_and_empty_project() -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/rest/api/2/search":
            return httpx.Response(200, json={"issues": []})
        return httpx.Response(404)

    cfg = Settings(
        jira_auth_type="pat",
        jira_token="secret",
        jira_project_key="PROJ",
        jira_board_id=10,
        jira_quick_filter_id=0,
    )
    with JiraClient(cfg, transport=httpx.MockTransport(handler)) as client:
        assert client.list_my_issues() == []
    assert requested_paths == ["/rest/api/2/search"]

    empty_proj_cfg = Settings(jira_auth_type="pat", jira_token="secret", jira_project_key="  ")
    with JiraClient(empty_proj_cfg, transport=httpx.MockTransport(handler)) as client:
        try:
            client.list_my_issues()
            raise AssertionError("Expected JiraClientError")
        except JiraClientError as exc:
            assert "JIRA_PROJECT_KEY" in str(exc)


def test_rules_loader_discovers_custom_project_rules(tmp_path: Path) -> None:
    repo = tmp_path / "custom-repo"
    rules_dir = repo / ".cursor" / "rules"
    rules_dir.mkdir(parents=True)
    (repo / "GEMINI.md").write_text("# Custom Repo", encoding="utf-8")
    (rules_dir / "01-python-style.mdc").write_text("Use ruff and type hints.", encoding="utf-8")
    (rules_dir / "02-api.mdc").write_text("Validate inputs.", encoding="utf-8")

    discovered = discover_available_rules(repo)
    assert discovered == ["01-python-style.mdc", "02-api.mdc"]

    ctx, loaded = load_project_rules(repo, matched_rules=["02-api.mdc", "../escape.mdc"])
    assert loaded == ["GEMINI.md", "02-api.mdc", "01-python-style.mdc"]
    assert "Validate inputs." in ctx
    assert "Use ruff and type hints." in ctx


def test_git_sandbox_skips_binary_and_caps_large_untracked(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    sandbox = GitSandbox(repo, tmp_path / "wt", base_branch="dev")
    wt = sandbox.create_worktree("r1", "fix/test-r1")
    (wt / "shot.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR")
    (wt / "huge.txt").write_text("x" * 70000, encoding="utf-8")

    diff = sandbox.get_diff()
    assert "[binary file omitted" in diff
    assert "truncated" in diff
    sandbox.cleanup()


def test_cli_uses_configured_web_url(tmp_path: Path, monkeypatch) -> None:
    called_urls: list[str] = []

    def fake_post(url: str, json: Any = None, timeout: float = 1.0) -> httpx.Response:
        called_urls.append(url)
        return httpx.Response(200, json={"claimed": False})

    monkeypatch.setattr(cli_mod.httpx, "post", fake_post)
    settings = Settings(
        target_repo_path=tmp_path,
        runs_dir=tmp_path / "runs",
        web_url="http://127.0.0.1:9123",
    )
    cli_mod._report_progress(settings, "run1", stage_key="rules", stage_status="running", message="hi")
    assert called_urls == ["http://127.0.0.1:9123/api/runs/run1/progress"]
