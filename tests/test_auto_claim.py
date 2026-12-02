"""Tests for auto-claim ready queue, watcher heartbeat, atomic claiming, and CLI wait-ready."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

import bugfix_workflow.cli as cli_mod
from bugfix_workflow.config import get_settings, update_env_file
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.app import create_app


def _make_client_app(tmp_path: Path) -> tuple[TestClient, WorkflowRunner, Path]:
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
    runner = WorkflowRunner(cfg)
    app = create_app(
        settings=cfg,
        runner=runner,
        env_path=env_file,
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    return TestClient(app), runner, env_file


def test_atomic_fifo_claim_and_queue_claim_api(tmp_path: Path) -> None:
    client, _runner, _env = _make_client_app(tmp_path)

    # 1. Manual ready run (auto_claim=false) is NOT claimed automatically when require_auto_claim=True
    r_manual = client.post(
        "/api/runs/manual",
        data={
            "title": "手动停在 ready",
            "description": "d",
            "execution_mode": "client",
            "auto_claim": "false",
        },
    ).json()
    assert r_manual["status"] == "ready"
    assert r_manual["options"]["auto_claim"] is False

    empty_claim = client.post("/api/runs/claim", json={"model_source": "client", "require_auto_claim": True}).json()
    assert empty_claim["claimed"] is False

    # 2. Two auto_claim=true runs are claimed strictly in FIFO order
    r1 = client.post(
        "/api/runs/manual",
        data={"title": "第一个待认领", "description": "d1", "execution_mode": "client", "auto_claim": "true"},
    ).json()
    time.sleep(0.02)
    r2 = client.post(
        "/api/runs/manual",
        data={"title": "第二个待认领", "description": "d2", "execution_mode": "client", "auto_claim": "true"},
    ).json()

    ready_list = client.get("/api/runs/ready").json()["runs"]
    assert [r["run_id"] for r in ready_list] == [r1["run_id"], r2["run_id"]]

    c1 = client.post(
        "/api/runs/claim",
        json={"model_source": "client", "model_label": "Orchestrator Gemini 4 Neon High"},
    ).json()
    assert c1["claimed"] is True
    assert c1["run"]["run_id"] == r1["run_id"]
    assert c1["run"]["status"] == "running"
    assert c1["run"]["options"]["model_label"] == "Orchestrator Gemini 4 Neon High"
    assert next(s for s in c1["run"]["stages"] if s["key"] == "rules")["status"] == "running"

    c2 = client.post("/api/runs/claim", json={"model_source": "client"}).json()
    assert c2["claimed"] is True
    assert c2["run"]["run_id"] == r2["run_id"]

    # Queue is now empty
    c3 = client.post("/api/runs/claim", json={"model_source": "client"}).json()
    assert c3["claimed"] is False

    # 3. Existing manual ready run can be queued via /queue-claim and then claimed
    q_resp = client.post(f"/api/runs/{r_manual['run_id']}/queue-claim")
    assert q_resp.status_code == 200
    assert q_resp.json()["options"]["auto_claim"] is True

    c4 = client.post("/api/runs/claim", json={"model_source": "client"}).json()
    assert c4["claimed"] is True
    assert c4["run"]["run_id"] == r_manual["run_id"]


def test_watcher_heartbeat_liveness(tmp_path: Path) -> None:
    client, runner, _env = _make_client_app(tmp_path)

    assert runner.get_watcher_status()["active"] is False
    runner.write_watcher_heartbeat(os.getpid(), model_label="Orchestrator Gemini 4 Neon High", mode="client")
    status = client.get("/api/auto-claim/status").json()
    assert status["active"] is True
    assert status["pid"] == os.getpid()
    assert status["model_label"] == "Orchestrator Gemini 4 Neon High"

    # Stale timestamp or non-existent PID reports inactive
    runner.write_watcher_heartbeat(99999999, model_label="Dead")
    assert runner.get_watcher_status()["active"] is False

    runner.write_watcher_heartbeat(os.getpid(), model_label="Alive")
    runner.clear_watcher_heartbeat(os.getpid())
    assert runner.get_watcher_status()["active"] is False


def test_cli_wait_ready_wakes_and_claims_new_run(tmp_path: Path, monkeypatch) -> None:
    client, _runner, env_file = _make_client_app(tmp_path)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: get_settings(env_file=env_file))

    result_holder: dict[str, object] = {}

    def _run_waiter() -> None:
        cli_runner = CliRunner()
        res = cli_runner.invoke(
            cli_mod.app,
            [
                "ops",
                "wait-ready",
                "--poll-interval",
                "0.08",
                "--timeout",
                "5",
                "--claim",
                "--model-label",
                "Orchestrator Test",
            ],
        )
        result_holder["exit_code"] = res.exit_code
        result_holder["stdout"] = res.stdout

    t = threading.Thread(target=_run_waiter, daemon=True)
    t.start()

    # Wait briefly until watcher heartbeat turns active
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if client.get("/api/auto-claim/status").json()["active"]:
            break
        time.sleep(0.05)

    created = client.post(
        "/api/runs/manual",
        data={"title": "异步等待认领测试", "description": "desc", "execution_mode": "client", "auto_claim": "true"},
    ).json()

    t.join(timeout=5.0)
    assert result_holder.get("exit_code") == 0, result_holder
    payload = json.loads(str(result_holder["stdout"]))
    assert payload["claimed"] is True
    assert payload["run_id"] == created["run_id"]

    # After wait-ready exits, heartbeat must be cleaned up and run status is running
    assert client.get("/api/auto-claim/status").json()["active"] is False
    updated = client.get(f"/api/runs/{created['run_id']}").json()
    assert updated["status"] == "running"
    assert updated["options"]["model_label"] == "Orchestrator Test"
