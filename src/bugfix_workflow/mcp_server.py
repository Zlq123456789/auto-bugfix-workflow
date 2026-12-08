"""MCP App stdio server exposing the AutoFlow workbench to the Antigravity side pane."""

from __future__ import annotations

import base64
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from bugfix_workflow.config import get_settings
from bugfix_workflow.models import normalize_dynamic_stages
from bugfix_workflow.web.frontend import frontend_fingerprint, render_workbench_html

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_ROOT = Path(
    os.environ.get(
        "HA_BUGFIX_PLUGIN_ROOT",
        str(Path.home() / ".gemini/config/plugins/ha-auto-bugfix"),
    )
)
APP_URI = "ui://ha-auto-bugfix/app.html"

DARK_THEME_OVERRIDES = """
<style id="agy-mcp-theme-overrides">
  html[data-agy-theme="dark"] {
    --canvas: var(--color-background-primary, #0d1117);
    --surface: var(--color-background-secondary, #161b22);
    --surface-muted: var(--color-background-tertiary, #21262d);
    --border: var(--color-border-primary, #30363d);
    --border-subtle: var(--color-border-secondary, #21262d);
    --ink: var(--color-text-primary, #e6edf3);
    --ink-muted: var(--color-text-secondary, #8b949e);
    --blue: #58a6ff;
    --blue-bg: rgba(56, 139, 253, 0.16);
    --blue-border: rgba(88, 166, 255, 0.45);
    --green: #3fb950;
    --green-bg: rgba(46, 160, 67, 0.16);
    --green-border: rgba(63, 185, 80, 0.45);
    --amber: #d29922;
    --amber-bg: rgba(210, 153, 34, 0.16);
    --amber-border: rgba(210, 153, 34, 0.45);
    --red: #f85149;
    --red-bg: rgba(248, 81, 73, 0.16);
    --red-border: rgba(248, 81, 73, 0.45);
  }
  html[data-agy-theme="dark"] input,
  html[data-agy-theme="dark"] textarea,
  html[data-agy-theme="dark"] select {
    background: var(--surface-muted);
    color: var(--ink);
    border-color: var(--border);
  }
  html[data-agy-theme="dark"] .btn {
    background: var(--surface-muted);
    color: var(--ink);
    border-color: var(--border);
  }
  html[data-agy-theme="dark"] .btn-primary {
    background: #238636;
    border-color: rgba(240, 246, 252, 0.1);
    color: #fff;
  }
  html[data-agy-theme="dark"] .node-ctrl-box {
    background: var(--surface-muted);
    border-color: var(--border);
  }
  html[data-agy-theme="dark"] .run-item.active {
    background: var(--blue-bg);
  }
  html[data-agy-theme="dark"] .banner-ready {
    background: var(--amber-bg);
    border-color: var(--amber-border);
  }
  html[data-agy-theme="dark"] .btn-danger {
    background: var(--red-bg);
    color: var(--red);
    border-color: var(--red-border);
  }
  html[data-agy-theme="dark"] .preset-chip:hover {
    background: var(--blue-bg);
    border-color: var(--blue);
    color: var(--blue);
  }
  html[data-agy-theme="dark"] .img-lightbox-close {
    background: var(--surface-muted);
    color: var(--ink);
    border-color: var(--border);
  }
  html[data-agy-theme="dark"] #clientModelNote {
    background: var(--surface-muted) !important;
    color: var(--ink) !important;
    border-color: var(--border) !important;
  }
  html[data-agy-theme="dark"] .modal-card {
    background: var(--surface);
    border-color: var(--border);
  }
</style>
"""

mcp = MCPServer("ha-auto-bugfix")


@lru_cache(maxsize=1)
def _get_asgi_app():
    from bugfix_workflow.web.app import create_app

    settings = get_settings(env_file=REPO_ROOT / ".env")
    return create_app(settings=settings, env_path=REPO_ROOT / ".env")


@lru_cache(maxsize=1)
def _get_asgi_client() -> httpx.AsyncClient:
    app = _get_asgi_app()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bugfix.local",
    )


_HTML_CACHE: dict[tuple[Any, ...], str] = {}


@mcp.resource(
    APP_URI,
    name="AutoFlow Workbench",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def bugfix_app_html() -> str:
    """Return the self-contained HTML workbench bundled with the MCP App bridge."""
    override_path = os.environ.get("BUGFIX_MCP_APP_HTML", "").strip()
    bridge_path = PLUGIN_ROOT / "mcp-bridge/dist/bridge.iife.js"
    bridge_mtime = bridge_path.stat().st_mtime_ns if bridge_path.is_file() else 0

    if override_path:
        html_path = Path(override_path)
        cache_key: tuple[Any, ...] = (
            "override",
            str(html_path),
            html_path.stat().st_mtime_ns,
            bridge_mtime,
        )
    else:
        fp = frontend_fingerprint()
        cache_key = ("modular", fp, bridge_mtime)

    cached = _HTML_CACHE.get(cache_key)
    if cached is not None:
        return cached

    bridge_js = bridge_path.read_text(encoding="utf-8") if bridge_path.is_file() else ""
    bridge_script = f"<script>\n{bridge_js}\n</script>\n" if bridge_js else ""

    if override_path:
        html = Path(override_path).read_text(encoding="utf-8")
        head_end = html.find("</head>")
        if head_end != -1:
            html = html[:head_end] + DARK_THEME_OVERRIDES + "\n" + html[head_end:]
        else:
            bridge_script = f"{DARK_THEME_OVERRIDES}\n{bridge_script}"
        marker = "<script>"
        idx = html.find(marker)
        result = html[:idx] + bridge_script + html[idx:] if idx != -1 else bridge_script + html
    else:
        result = render_workbench_html(
            inline=True,
            extra_head=DARK_THEME_OVERRIDES,
            before_scripts=bridge_script,
        )

    if len(_HTML_CACHE) >= 4:
        _HTML_CACHE.clear()
    _HTML_CACHE[cache_key] = result
    return result


@mcp.tool(
    name="open_bugfix_panel",
    title="AutoFlow",
    description="Open the AutoFlow interactive workflow workbench in the side pane.",
    meta={
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "AutoFlow"},
            ]
        },
    },
)
def open_bugfix_panel(run_id: str | None = None) -> CallToolResult:
    """Open the AutoFlow workbench (optionally focused on a specific run_id)."""
    rid = (run_id or "").strip()
    summary = (
        f"Opened AutoFlow workbench for run_id={rid}."
        if rid
        else "Opened AutoFlow workbench."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structured_content={"run_id": rid, "panel": "autoflow"},
    )


def _format_run_tool_result(resp: httpx.Response, summary_prefix: str) -> CallToolResult:
    """Convert a FastAPI run endpoint response into a concise MCP CallToolResult."""
    try:
        data = resp.json()
    except ValueError:
        data = {"detail": resp.text}
    if resp.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else resp.text
        return CallToolResult(
            content=[TextContent(type="text", text=f"{summary_prefix} failed ({resp.status_code}): {detail}")],
            structured_content={"status": resp.status_code, "detail": detail},
            is_error=True,
        )
    run_id = data.get("run_id", "") if isinstance(data, dict) else ""
    stages = data.get("stages", []) if isinstance(data, dict) else []
    compact_stages = [{"key": s.get("key"), "label": s.get("label"), "status": s.get("status")} for s in stages]
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "summary": summary_prefix,
                        "run_id": run_id,
                        "status": data.get("status") if isinstance(data, dict) else "",
                        "stages": compact_stages,
                    },
                    ensure_ascii=False,
                ),
            )
        ],
        structured_content={"run_id": run_id, "stages": compact_stages},
    )


@mcp.tool(
    name="create_auto_run",
    description=(
        "Create a new AutoFlow run directly from a conversation task without selecting a fixed template. "
        "Pass planned stages ([{key, label, description, instruction}]) to generate the flowchart immediately, "
        "then call open_bugfix_panel(run_id=...) to display it."
    ),
)
async def create_auto_run(
    title: str,
    description: str = "",
    stages: list[dict[str, Any]] | None = None,
    repo_path: str = "",
    commit_branch: str = "",
    model_label: str = "",
) -> CallToolResult:
    """Create a dynamic AutoFlow run from a conversation task."""
    params = {"repo_path": repo_path.strip()} if repo_path.strip() else None
    client = _get_asgi_client()
    resp = await client.post(
        "/api/runs/auto",
        params=params,
        json={
            "title": title,
            "description": description,
            "stages": stages,
            "commit_branch": commit_branch,
            "model_label": model_label,
        },
    )
    return _format_run_tool_result(resp, "Created dynamic AutoFlow run")


@mcp.tool(
    name="set_run_stages",
    description=(
        "Set or replace the dynamic workflow stages for an existing AutoFlow run "
        "(used when a task starts with the empty builtin_auto template)."
    ),
)
async def set_run_stages(
    run_id: str,
    stages: list[dict[str, Any]],
    message: str = "",
    run_status: str | None = None,
) -> CallToolResult:
    """Populate or replace dynamic workflow stages on a run."""
    rid = quote(run_id.strip(), safe="")
    if not rid:
        return CallToolResult(content=[TextContent(type="text", text="run_id is required")], is_error=True)
    client = _get_asgi_client()
    resp = await client.put(
        f"/api/runs/{rid}/stages",
        json={"stages": stages, "message": message, "run_status": run_status},
    )
    return _format_run_tool_result(resp, f"Updated stages for run_id={run_id}")


@mcp.tool(
    name="update_run_stage",
    description="Update the execution status (pending|waiting|running|retrying|done|failed|skipped) of a stage in an AutoFlow run.",
)
async def update_run_stage(
    run_id: str,
    stage_key: str,
    stage_status: str = "running",
    message: str = "",
    stage_label: str | None = None,
    run_status: str | None = None,
) -> CallToolResult:
    """Update a single workflow stage status from conversation."""
    rid = quote(run_id.strip(), safe="")
    if not rid:
        return CallToolResult(content=[TextContent(type="text", text="run_id is required")], is_error=True)
    client = _get_asgi_client()
    resp = await client.post(
        f"/api/runs/{rid}/progress",
        json={
            "stage_key": stage_key,
            "stage_status": stage_status,
            "stage_label": stage_label,
            "message": message,
            "run_status": run_status,
            "model_source": "client",
        },
    )
    return _format_run_tool_result(resp, f"Updated stage {stage_key} -> {stage_status}")


@mcp.tool(
    name="update_workflow_template",
    description=(
        "Update the stages (and optionally name/description) of a custom AutoFlow workflow template "
        "(e.g., after optimizing or removing residual references from deleted nodes)."
    ),
)
async def update_workflow_template(
    template_id: str,
    stages: list[dict[str, Any]],
    name: str | None = None,
    description: str | None = None,
    repo_path: str = "",
    project_id: str = "",
) -> CallToolResult:
    """Update a custom workflow template's stage list from conversation."""
    tid = quote(template_id.strip(), safe="")
    if not tid:
        return CallToolResult(content=[TextContent(type="text", text="template_id is required")], is_error=True)
    try:
        normalized = normalize_dynamic_stages(stages)
    except ValueError as exc:
        return CallToolResult(content=[TextContent(type="text", text=f"Invalid stages: {exc}")], is_error=True)

    payload: dict[str, Any] = {"stages": [s.model_dump() for s in normalized]}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description

    params: dict[str, str] = {}
    if repo_path.strip():
        params["repo_path"] = repo_path.strip()
    if project_id.strip():
        params["project_id"] = project_id.strip()

    client = _get_asgi_client()
    resp = await client.put(
        f"/api/workflow-templates/{tid}",
        params=params or None,
        json=payload,
    )
    if resp.status_code == 404 and params:
        resp = await client.put(f"/api/workflow-templates/{tid}", json=payload)

    try:
        data = resp.json()
    except ValueError:
        data = {"detail": resp.text}

    if resp.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else resp.text
        return CallToolResult(
            content=[TextContent(type="text", text=f"Failed to update template {template_id} ({resp.status_code}): {detail}")],
            structured_content={"status": resp.status_code, "detail": detail},
            is_error=True,
        )

    tpl = data.get("template") if isinstance(data, dict) else {}
    tpl_stages = tpl.get("stages", []) if isinstance(tpl, dict) else []
    compact_stages = [
        {"key": s.get("key"), "label": s.get("label"), "enabled": s.get("enabled", True)}
        for s in tpl_stages
    ]
    tpl_id_out = tpl.get("id", template_id) if isinstance(tpl, dict) else template_id
    tpl_name_out = tpl.get("name", "") if isinstance(tpl, dict) else ""
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "summary": f"Updated workflow template {tpl_id_out}",
                        "template_id": tpl_id_out,
                        "name": tpl_name_out,
                        "stages": compact_stages,
                    },
                    ensure_ascii=False,
                ),
            )
        ],
        structured_content={
            "template_id": tpl_id_out,
            "template_updated": True,
            "stages": compact_stages,
        },
    )


@mcp.tool(
    name="bugfix_api",
    description="Internal bridge forwarding MCP App API requests to the FastAPI workbench.",
    meta={"ui": {"visibility": ["app"]}},
)
async def bugfix_api(
    method: str = "GET",
    path: str = "/api/runs",
    headers: dict[str, str] | None = None,
    body_text: str | dict[str, Any] | list[Any] | None = None,
    form_fields: list[list[str]] | None = None,
    form_files: list[dict[str, str]] | None = None,
) -> CallToolResult:
    """Forward an in-app /api/* request to the local FastAPI ASGI application."""
    if not path.startswith("/api/"):
        return CallToolResult(
            content=[TextContent(type="text", text="Only /api/* paths are allowed.")],
            structured_content={"status": 400, "content_type": "application/json", "body_text": '{"detail":"Only /api/* paths are allowed."}'},
            is_error=True,
        )

    req_headers = dict(headers or {})
    req_kwargs: dict[str, Any] = {}

    if form_fields is not None or form_files is not None:
        req_headers.pop("content-type", None)
        req_headers.pop("Content-Type", None)
        form_data: dict[str, str | list[str]] = {}
        for item in form_fields or []:
            if len(item) < 2:
                continue
            key, val = str(item[0]), str(item[1])
            existing = form_data.get(key)
            if existing is None:
                form_data[key] = val
            elif isinstance(existing, list):
                existing.append(val)
            else:
                form_data[key] = [existing, val]
        files_list = []
        for f in form_files or []:
            raw = base64.b64decode(f.get("data_base64", ""))
            files_list.append(
                (
                    f.get("field", "images"),
                    (
                        f.get("filename", "image.png"),
                        raw,
                        f.get("content_type", "application/octet-stream"),
                    ),
                )
            )
        if form_data:
            req_kwargs["data"] = form_data
        if files_list:
            req_kwargs["files"] = files_list
    elif body_text is not None:
        if isinstance(body_text, (dict, list)):
            req_kwargs["content"] = json.dumps(body_text, ensure_ascii=False).encode("utf-8")
        else:
            req_kwargs["content"] = str(body_text).encode("utf-8")

    client = _get_asgi_client()
    resp = await client.request(method.upper(), path, headers=req_headers, **req_kwargs)

    content_type = resp.headers.get("content-type", "application/json")
    is_text = (
        content_type.startswith("text/")
        or "json" in content_type
        or "javascript" in content_type
        or "xml" in content_type
    )
    if is_text:
        payload = {
            "status": resp.status_code,
            "content_type": content_type,
            "body_text": resp.text,
        }
    else:
        payload = {
            "status": resp.status_code,
            "content_type": content_type,
            "body_base64": base64.b64encode(resp.content).decode("ascii"),
        }

    return CallToolResult(
        content=[TextContent(type="text", text=f"{method.upper()} {path} -> {resp.status_code}")],
        structured_content=payload,
    )


def main() -> None:
    os.chdir(REPO_ROOT)
    # Pin the plugin entry to the Antigravity composer footer (best effort, never raises).
    try:
        from .ui_injector import start_injector

        start_injector()
    except Exception:  # pragma: no cover - UI sugar must never block the MCP server
        pass
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
