"""Tests for modular frontend components, static asset serving, and MCP App self-contained rendering."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from bugfix_workflow.config import Settings
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.web.app import create_app
from bugfix_workflow.web.frontend import CSS_FILES, JS_FILES, STATIC_DIR, STATIC_INDEX, render_workbench_html


def test_index_html_is_lightweight_component_shell() -> None:
    lines = STATIC_INDEX.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 80, f"Expected lightweight shell index.html, got {len(lines)} lines"
    shell_text = "\n".join(lines)
    assert "<!-- @styles -->" in shell_text
    assert "<!-- @scripts -->" in shell_text
    assert "<!-- @include components/" in shell_text


def test_standalone_web_serves_componentized_static_assets(tmp_path: Path) -> None:
    cfg = Settings(
        gemini_api_key="",
        target_repo_path=tmp_path,
        worktree_root=tmp_path / "wt",
        runs_dir=tmp_path / "runs",
    )
    app = create_app(
        settings=cfg,
        env_path=tmp_path / ".env",
        ag_client_factory=lambda: AntigravityClient(ls_address="", csrf_token=""),
    )
    client = TestClient(app)

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "<!-- @" not in html

    for css_rel in CSS_FILES:
        assert f"/static/{css_rel}" in html
        asset = client.get(f"/static/{css_rel}")
        assert asset.status_code == 200, css_rel
        assert asset.text.strip()

    for js_rel in JS_FILES:
        assert f"/static/{js_rel}" in html
        asset = client.get(f"/static/{js_rel}")
        assert asset.status_code == 200, js_rel
        assert asset.text.strip()


def test_mcp_app_inline_html_is_self_contained_and_valid_js(tmp_path: Path) -> None:
    from bugfix_workflow.mcp_server import bugfix_app_html

    rendered = render_workbench_html(inline=True)
    mcp_html = bugfix_app_html()

    for doc in (rendered, mcp_html):
        assert "<!-- @" not in doc
        assert "/static/js/" not in doc
        assert "/static/styles/" not in doc
        assert 'id="appBootSplash"' in doc
        assert 'id="templateWorkbench"' in doc
        assert 'id="activeWorkbench"' in doc

    scripts = re.findall(r"<script>([\s\S]*?)</script>", rendered)
    assert len(scripts) == 1
    script_body = scripts[0]
    assert re.findall(r"\b(?:window\.)?(?:confirm|alert)\s*\(", script_body) == []

    bundle_js = tmp_path / "bundle.js"
    bundle_js.write_text(script_body, encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(bundle_js)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    for js_rel in JS_FILES:
        mod_proc = subprocess.run(["node", "--check", str(STATIC_DIR / js_rel)], capture_output=True, text=True)
        assert mod_proc.returncode == 0, f"{js_rel}: {mod_proc.stderr}"


def test_pipeline_flow_hides_native_scrollbars() -> None:
    css_text = (STATIC_DIR / "styles/pipeline.css").read_text(encoding="utf-8")
    rendered = render_workbench_html(inline=True)

    for content in (css_text, rendered):
        assert "scrollbar-width: none;" in content
        assert "-ms-overflow-style: none;" in content
        assert ".pipeline-flow::-webkit-scrollbar" in content
        assert "display: none;" in content


def test_pipeline_flow_has_fixed_height_and_fit_both_axes() -> None:
    css_text = (STATIC_DIR / "styles/pipeline.css").read_text(encoding="utf-8")
    js_text = (STATIC_DIR / "js/pipeline-svg.js").read_text(encoding="utf-8")
    rendered = render_workbench_html(inline=True)

    for content in (css_text, rendered):
        assert "height: clamp(360px, 56vh, 560px);" in content
        assert "max-height: 700px;" not in content
        assert "flex: 0 0 auto;" in content
        assert "margin: auto;" in content

    assert "function computePipelineFitScale(flowEl, baseW, baseH = 0)" in js_text
    assert "computePipelineFitScale(flowEl, baseW, baseH)" in js_text


def test_attachment_cards_and_lightbox_support_mcp_image_preview() -> None:
    modals_html = (STATIC_DIR / "components/modals.html").read_text(encoding="utf-8")
    feedback_js = (STATIC_DIR / "js/ui-feedback.js").read_text(encoding="utf-8")
    drawer_js = (STATIC_DIR / "js/node-drawer.js").read_text(encoding="utf-8")
    workbench_js = (STATIC_DIR / "js/workbench.js").read_text(encoding="utf-8")

    assert 'id="lightboxImg"' in modals_html
    assert 'id="lightboxImg" src=""' not in modals_html

    assert "function openImageLightboxFromCard(cardEl)" in feedback_js
    assert "window.__HA_BUGFIX_MCP_BRIDGE__" in feedback_js
    assert "resolveImageUrl" in feedback_js
    assert "img.removeAttribute('src')" in feedback_js

    assert 'data-lightbox-url="${escapeHtml(url)}"' in drawer_js
    assert 'onclick="openImageLightboxFromCard(this)"' in drawer_js
    assert "openImageLightbox('${url}')" not in drawer_js

    issue_tab_body = workbench_js.split("function renderIssueTab", 1)[1]
    assert 'data-lightbox-url="${escapeHtml(url)}"' in issue_tab_body
    assert 'onclick="openImageLightboxFromCard(this)"' in issue_tab_body
    assert '<a class="att-card"' not in issue_tab_body
    assert 'attachments/${encodeURIComponent(name)}" target="_blank"' not in issue_tab_body
