"""Tests for sandboxed repo_tools."""

import subprocess
from pathlib import Path

from bugfix_workflow.workspace.repo_tools import build_repo_tools


def _make_git_dir(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / "src" / "views").mkdir(parents=True)
    (tmp_path / "src" / "views" / "Demo.vue").write_text(
        "<template>\n  <div>hello</div>\n</template>\n", encoding="utf-8"
    )
    (tmp_path / ".env.production").write_text("VITE_API=https://prod\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    return tmp_path


def test_read_search_and_guards(tmp_path: Path) -> None:
    repo = _make_git_dir(tmp_path)
    tools = {t.name: t for t in build_repo_tools(repo, allow_write=True, allow_high_risk=False)}

    search_out = tools["search_code"].invoke({"pattern": "hello"})
    assert "src/views/Demo.vue" in search_out

    read_out = tools["read_file"].invoke({"path": "src/views/Demo.vue", "start_line": 1, "end_line": 10})
    assert "2:   <div>hello</div>" in read_out

    # Path traversal blocked
    escape_out = tools["read_file"].invoke({"path": "../../etc/passwd"})
    assert "Access denied" in escape_out

    # High-risk file blocked
    hr_out = tools["edit_file"].invoke(
        {"path": ".env.production", "target_text": "prod", "replacement_text": "dev"}
    )
    assert "Blocked" in hr_out

    # Normal edit succeeds
    ok_out = tools["edit_file"].invoke(
        {"path": "src/views/Demo.vue", "target_text": "<div>hello</div>", "replacement_text": "<div>fixed</div>"}
    )
    assert "Updated" in ok_out
    assert "<div>fixed</div>" in (repo / "src" / "views" / "Demo.vue").read_text(encoding="utf-8")
