"""End-to-end tests for LangGraph workflow states, retry loop, handoff, and FastAPI Web UI."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from bugfix_workflow.config import Settings
from bugfix_workflow.graph import (
    WorkflowDependencies,
    create_workflow_checkpointer,
    resume_workflow,
    run_workflow,
)
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.models import (
    BugInput,
    CommandCheckResult,
    FixPlan,
    ImageInput,
    PlanOption,
    ReviewResult,
    RunOptions,
    TriageResult,
    VerifyResult,
)
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.app import create_app


class _FakeStructured:
    def __init__(self, schema: type, llm: "_FakeLLM") -> None:
        self.schema = schema
        self.llm = llm

    def invoke(self, messages: Any) -> Any:
        if self.schema is TriageResult:
            return TriageResult(
                bug_summary="按钮点击未处理",
                suspected_areas=["Demo.vue"],
                matched_rules=["10-vue-component-style.mdc"],
            )
        if self.schema is FixPlan:
            return FixPlan(
                root_cause="Demo.vue 中文案错误",
                target_files=["src/Demo.vue"],
                steps=["修改 src/Demo.vue 中的文案"],
                commit_scope="演示模块",
                commit_subject="修复按钮展示文案",
            )
        if self.schema is ReviewResult:
            return ReviewResult(
                approved=True,
                issues=[],
                mr_title="fix(演示模块): 修复按钮展示文案",
                mr_description="已修复 Demo.vue 文案问题并通过校验。",
            )
        raise AssertionError(f"Unexpected schema {self.schema}")


class _FakeBound:
    def __init__(self, llm: "_FakeLLM") -> None:
        self.llm = llm

    def invoke(self, messages: Any) -> AIMessage:
        # Locate phase uses read_file once, then finishes.
        # Patch phase uses edit_file once, then finishes.
        if self.llm.mode == "locate":
            if self.llm.locate_step == 0:
                self.llm.locate_step += 1
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "read_file", "args": {"path": "src/Demo.vue", "start_line": 1, "end_line": 20}}
                    ],
                )
            return AIMessage(content="已定位 src/Demo.vue 第 2 行。")

        if self.llm.patch_step == 0:
            self.llm.patch_step += 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c2",
                        "name": "edit_file",
                        "args": {
                            "path": "src/Demo.vue",
                            "target_text": "<div>broken</div>",
                            "replacement_text": "<div>fixed</div>",
                        },
                    }
                ],
            )
        return AIMessage(content="已完成补丁修改。")


class _FakeLLM:
    def __init__(self) -> None:
        self.mode = "locate"
        self.locate_step = 0
        self.patch_step = 0

    def with_structured_output(self, schema: type) -> _FakeStructured:
        if schema is FixPlan:
            # Next tool loop will be patch
            self.mode = "patch"
        return _FakeStructured(schema, self)

    def bind_tools(self, tools: list[Any]) -> _FakeBound:
        tool_names = {t.name for t in tools}
        self.mode = "patch" if "edit_file" in tool_names else "locate"
        return _FakeBound(self)


def _create_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "dev", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "GEMINI.md").write_text("# 规则\n禁止无故改动", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "Demo.vue").write_text("<template>\n<div>broken</div>\n</template>\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "chore: init"], check=True, capture_output=True)
    return repo


def test_graph_retry_then_complete(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
        max_fix_retries=3,
    )
    fake_llm = _FakeLLM()
    verify_calls = {"count": 0}

    def verifier(wt: Path, changed: list[str], run_tc: bool, run_ut: bool) -> VerifyResult:
        verify_calls["count"] += 1
        if verify_calls["count"] == 1:
            return VerifyResult(
                passed=False,
                checks=[CommandCheckResult(name="eslint", command="eslint", passed=False, return_code=1, output_tail="err")],
                summary="Verification failed at: eslint",
            )
        return VerifyResult(
            passed=True,
            checks=[CommandCheckResult(name="eslint", command="eslint", passed=True, return_code=0, output_tail="ok")],
            summary="All verification checks passed.",
        )

    bug = BugInput(
        source="manual",
        title="Demo 页面显示 broken",
        description="需要修复为 fixed",
        images=[ImageInput(filename="s.png", mime_type="image/png", data_base64="AAAA")],
    )
    record = run_workflow(
        settings,
        bug,
        options=RunOptions(submit_mr=False, run_typecheck=False),
        deps=WorkflowDependencies(llm_factory=lambda _fast: fake_llm, verifier_fn=verifier),
    )

    assert record.status == "completed"
    assert record.retry_count == 1
    assert verify_calls["count"] == 2
    assert record.changed_files == ["src/Demo.vue"]
    assert "<div>fixed</div>" in record.diff_text
    assert record.deliver_result is not None
    assert record.deliver_result.committed is True
    assert record.deliver_result.dry_run is True


def test_graph_max_retries_handoff(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
        max_fix_retries=2,
    )
    fake_llm = _FakeLLM()

    def always_fail(wt: Path, changed: list[str], run_tc: bool, run_ut: bool) -> VerifyResult:
        return VerifyResult(
            passed=False,
            checks=[CommandCheckResult(name="typecheck", command="vue-tsc", passed=False, return_code=2, output_tail="TS2322")],
            summary="Verification failed at: typecheck",
        )

    bug = BugInput(source="manual", title="Demo 类型报错")
    record = run_workflow(
        settings,
        bug,
        options=RunOptions(submit_mr=False),
        deps=WorkflowDependencies(llm_factory=lambda _fast: fake_llm, verifier_fn=always_fail),
    )

    assert record.status == "handoff"
    assert record.retry_count == 2
    assert "需要人工接管" in record.report_markdown
    assert "TS2322" in record.report_markdown


def test_fastapi_web_manual_upload_and_endpoints(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    fake_llm = _FakeLLM()

    def pass_verifier(wt: Path, changed: list[str], run_tc: bool, run_ut: bool) -> VerifyResult:
        return VerifyResult(passed=True, checks=[], summary="All verification checks passed.")

    runner = WorkflowRunner(
        settings,
        deps_factory=lambda: WorkflowDependencies(llm_factory=lambda _f: fake_llm, verifier_fn=pass_verifier),
    )
    app = create_app(
        settings=settings,
        runner=runner,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    home = client.get("/")
    assert home.status_code == 200
    assert "AutoFlow" in home.text

    cfg = client.get("/api/config")
    assert cfg.status_code == 200
    assert cfg.json()["target_base_branch"] == "dev"

    resp = client.post(
        "/api/runs/manual",
        data={"title": "手动截图测试", "description": "点击无反应", "submit_mr": "false", "run_typecheck": "false"},
        files={"images": ("shot.png", b"png-binary", "image/png")},
    )
    assert resp.status_code == 200
    run_id = resp.json()["run_id"]
    assert resp.json()["bug"]["images"][0]["filename"] == "shot.png"

    runs_resp = client.get("/api/runs")
    assert runs_resp.status_code == 200
    assert any(r["run_id"] == run_id for r in runs_resp.json()["runs"])


class _MultiChoiceFakeLLM(_FakeLLM):
    def __init__(self, *, needs_choice: bool = True) -> None:
        super().__init__()
        self.needs_choice = needs_choice
        self.patch_prompts: list[str] = []

    def with_structured_output(self, schema: type) -> Any:
        parent = self

        class _ChoiceStructured(_FakeStructured):
            def invoke(self, messages: Any) -> Any:
                if self.schema is FixPlan:
                    if parent.needs_choice:
                        return FixPlan(
                            root_cause="Demo.vue 文案错误，存在两种修改方向",
                            target_files=["src/Demo.vue"],
                            steps=["修改 src/Demo.vue"],
                            needs_user_choice=True,
                            choice_question="请选择你偏好的修复方向",
                            candidate_options=[
                                PlanOption(
                                    id="opt_1",
                                    title="方案一：仅替换展示文案",
                                    summary="直接把 broken 改为 fixed",
                                    target_files=["src/Demo.vue"],
                                    steps=["将 <div>broken</div> 改为 <div>fixed</div>"],
                                    risk_level="low",
                                    recommended=True,
                                    commit_scope="演示模块",
                                    commit_subject="调整展示文案",
                                ),
                                PlanOption(
                                    id="opt_2",
                                    title="方案二：增加状态提示",
                                    summary="替换为带状态的 fixed 文案",
                                    target_files=["src/Demo.vue"],
                                    steps=["在 Demo.vue 更新状态文本为 fixed"],
                                    pros_cons="改动面略大但更清晰",
                                    risk_level="medium",
                                    recommended=False,
                                    commit_scope="演示模块",
                                    commit_subject="优化状态提示文案",
                                ),
                            ],
                        )
                    return FixPlan(
                        root_cause="Demo.vue 中文案错误",
                        target_files=["src/Demo.vue"],
                        steps=["修改 src/Demo.vue 中的文案"],
                        needs_user_choice=False,
                    )
                return super().invoke(messages)

        if schema is FixPlan:
            self.mode = "patch"
        return _ChoiceStructured(schema, self)

    def bind_tools(self, tools: list[Any]) -> Any:
        bound = super().bind_tools(tools)
        parent = self
        if self.mode == "patch":
            orig_invoke = bound.invoke

            def _capture_invoke(messages: Any) -> AIMessage:
                for m in messages:
                    c = getattr(m, "content", None)
                    if isinstance(c, str):
                        parent.patch_prompts.append(c)
                    elif isinstance(c, list):
                        for part in c:
                            if isinstance(part, dict) and part.get("type") == "text":
                                parent.patch_prompts.append(part["text"])
                return orig_invoke(messages)

            bound.invoke = _capture_invoke  # type: ignore[method-assign]
        return bound


def test_graph_smart_pause_and_resume_with_choice(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    fake_llm = _MultiChoiceFakeLLM(needs_choice=True)
    cp = create_workflow_checkpointer()
    deps = WorkflowDependencies(
        llm_factory=lambda _fast: fake_llm,
        verifier_fn=lambda wt, changed, tc, ut: VerifyResult(passed=True, checks=[], summary="ok"),
        checkpointer=cp,
    )
    bug = BugInput(source="manual", title="Demo 页面文案异常")
    paused = run_workflow(settings, bug, options=RunOptions(submit_mr=False), deps=deps, run_id="run_choice_1")

    assert paused.status == "waiting_input"
    assert paused.current_node == "locate"
    assert paused.pending_decision is not None
    assert paused.pending_decision.status == "pending"
    assert len(paused.pending_decision.options) == 2
    assert paused.worktree_path and Path(paused.worktree_path).exists()

    resumed = resume_workflow(
        settings,
        paused,
        option_id="opt_2",
        user_note="不要改动公共组件",
        deps=deps,
    )
    assert resumed.status == "completed"
    assert resumed.pending_decision is not None
    assert resumed.pending_decision.status == "resolved"
    assert resumed.pending_decision.selected_option_id == "opt_2"
    assert resumed.pending_decision.user_note == "不要改动公共组件"
    assert "<div>fixed</div>" in resumed.diff_text
    assert any("不要改动公共组件" in p for p in fake_llm.patch_prompts)
    assert not Path(paused.worktree_path).exists()


def test_graph_resume_fallback_after_restart(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    fake_llm = _MultiChoiceFakeLLM(needs_choice=True)

    paused = run_workflow(
        settings,
        BugInput(source="manual", title="重启兜底测试"),
        options=RunOptions(submit_mr=False),
        deps=WorkflowDependencies(
            llm_factory=lambda _fast: fake_llm,
            verifier_fn=lambda wt, changed, tc, ut: VerifyResult(passed=True, checks=[], summary="ok"),
            checkpointer=create_workflow_checkpointer(),
        ),
        run_id="run_restart_1",
    )
    assert paused.status == "waiting_input"

    # Simulate process restart with a brand-new empty InMemorySaver
    resumed = resume_workflow(
        settings,
        paused,
        option_id="opt_1",
        user_note="保持最小改动",
        deps=WorkflowDependencies(
            llm_factory=lambda _fast: fake_llm,
            verifier_fn=lambda wt, changed, tc, ut: VerifyResult(passed=True, checks=[], summary="ok"),
            checkpointer=create_workflow_checkpointer(),
        ),
    )
    assert resumed.status == "completed"
    assert resumed.pending_decision is not None
    assert resumed.pending_decision.selected_option_id == "opt_1"
    assert "<div>fixed</div>" in resumed.diff_text


def test_web_decision_endpoint_end_to_end(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    settings = Settings(
        gemini_api_key="test-key",
        target_repo_path=repo,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    fake_llm = _MultiChoiceFakeLLM(needs_choice=False)

    runner = WorkflowRunner(
        settings,
        deps_factory=lambda: WorkflowDependencies(
            llm_factory=lambda _f: fake_llm,
            verifier_fn=lambda wt, changed, tc, ut: VerifyResult(passed=True, checks=[], summary="ok"),
        ),
    )
    app = create_app(
        settings=settings,
        runner=runner,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    # Confirm forced pause via confirm_plan=true even when needs_user_choice is False
    resp = client.post(
        "/api/runs/manual",
        data={
            "title": "强制确认方向测试",
            "description": "修改 Demo 文案",
            "submit_mr": "false",
            "confirm_plan": "true",
        },
    )
    assert resp.status_code == 200
    run_id = resp.json()["run_id"]

    # Wait for background graph to pause at waiting_input
    paused_data: dict[str, Any] = {}
    for _ in range(50):
        r = client.get(f"/api/runs/{run_id}")
        assert r.status_code == 200
        paused_data = r.json()
        if paused_data["status"] == "waiting_input":
            break
        time.sleep(0.05)

    assert paused_data["status"] == "waiting_input"
    assert paused_data["pending_decision"]["status"] == "pending"
    assert len(paused_data["pending_decision"]["options"]) >= 1

    summary_resp = client.get("/api/runs?summary=1")
    assert summary_resp.status_code == 200
    item = next(x for x in summary_resp.json()["runs"] if x["run_id"] == run_id)
    assert item["has_pending_decision"] is True

    # Invalid option_id should return 400
    bad_resp = client.post(f"/api/runs/{run_id}/decision", json={"option_id": "non_existent", "user_note": ""})
    assert bad_resp.status_code == 400

    # Submit valid decision
    dec_resp = client.post(
        f"/api/runs/{run_id}/decision",
        json={"option_id": paused_data["pending_decision"]["options"][0]["id"], "user_note": "请保持文案简洁"},
    )
    assert dec_resp.status_code == 200

    # Wait for completion
    final_data: dict[str, Any] = {}
    for _ in range(50):
        r = client.get(f"/api/runs/{run_id}")
        assert r.status_code == 200
        final_data = r.json()
        if final_data["status"] in ("completed", "handoff", "failed"):
            break
        time.sleep(0.05)

    assert final_data["status"] == "completed"
    assert final_data["pending_decision"]["status"] == "resolved"
    assert final_data["pending_decision"]["user_note"] == "请保持文案简洁"
    assert "<div>fixed</div>" in final_data["diff_text"]

    # Submitting decision again when completed should fail with 409
    again_resp = client.post(f"/api/runs/{run_id}/decision", json={"option_id": "opt_1", "user_note": ""})
    assert again_resp.status_code == 409
