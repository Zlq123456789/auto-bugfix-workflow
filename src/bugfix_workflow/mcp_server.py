"""MCP App stdio server exposing the AutoFlow workbench to Antigravity sidebar and side pane."""

from __future__ import annotations

import base64
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from bugfix_workflow.config import get_settings
from bugfix_workflow.web.app import create_app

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
    settings = get_settings(env_file=REPO_ROOT / ".env")
    return create_app(settings=settings, env_path=REPO_ROOT / ".env")


@lru_cache(maxsize=1)
def _get_asgi_client() -> httpx.AsyncClient:
    app = _get_asgi_app()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bugfix.local",
    )


_HTML_CACHE: dict[tuple[str, int, int], str] = {}


@mcp.resource(
    APP_URI,
    name="AutoFlow Workbench",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def bugfix_app_html() -> str:
    """Return the self-contained HTML workbench bundled with the MCP App bridge."""
    override_path = os.environ.get("BUGFIX_MCP_APP_HTML", "").strip()
    html_path = (
        Path(override_path)
        if override_path
        else REPO_ROOT / "src/bugfix_workflow/web/static/index.html"
    )
    bridge_path = PLUGIN_ROOT / "mcp-bridge/dist/bridge.iife.js"
    bridge_mtime = bridge_path.stat().st_mtime_ns if bridge_path.is_file() else 0
    cache_key = (
        str(html_path),
        html_path.stat().st_mtime_ns,
        bridge_mtime,
    )
    cached = _HTML_CACHE.get(cache_key)
    if cached is not None:
        return cached

    html = html_path.read_text(encoding="utf-8")
    bridge_js = bridge_path.read_text(encoding="utf-8") if bridge_path.is_file() else ""
    bridge_script = f"<script>\n{bridge_js}\n</script>\n" if bridge_js else ""

    head_end = html.find("</head>")
    if head_end != -1:
        html = html[:head_end] + DARK_THEME_OVERRIDES + "\n" + html[head_end:]
    else:
        bridge_script = f"{DARK_THEME_OVERRIDES}\n{bridge_script}"

    marker = "<script>"
    idx = html.find(marker)
    result = html[:idx] + bridge_script + html[idx:] if idx != -1 else bridge_script + html
    if len(_HTML_CACHE) >= 4:
        _HTML_CACHE.clear()
    _HTML_CACHE[cache_key] = result
    return result


@mcp.tool(
    name="open_bugfix_panel",
    title="AutoFlow",
    description="Open the AutoFlow interactive workflow workbench in the sidebar or side pane.",
    meta={
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "AutoFlow"},
                {"type": "global", "title": "AutoFlow"},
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
