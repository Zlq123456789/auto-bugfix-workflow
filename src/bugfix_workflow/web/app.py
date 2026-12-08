"""FastAPI application factory assembling middleware, static assets, and API routers."""

from __future__ import annotations

from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from bugfix_workflow.config import Settings, get_settings
from bugfix_workflow.integrations.antigravity_client import AntigravityClient
from bugfix_workflow.runner import WorkflowRunner
from bugfix_workflow.web.context import WebAppContext
from bugfix_workflow.web.frontend import STATIC_DIR, STATIC_INDEX, render_workbench_html
from bugfix_workflow.web.prompt_builder import _build_antigravity_prompt
from bugfix_workflow.web.routes.nodes import build_nodes_router
from bugfix_workflow.web.routes.runs import build_runs_router
from bugfix_workflow.web.routes.settings import build_settings_router
from bugfix_workflow.web.routes.templates import build_templates_router

__all__ = ["STATIC_INDEX", "_build_antigravity_prompt", "create_app"]


def create_app(
    settings: Settings | None = None,
    runner: WorkflowRunner | None = None,
    env_path: Path | None = None,
    ag_client_factory: Callable[[], AntigravityClient] | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    wf_runner = runner or WorkflowRunner(cfg)
    active_env_path = (env_path or (Path.cwd() / ".env")).resolve()
    ctx = WebAppContext(cfg, wf_runner, active_env_path, ag_client_factory=ag_client_factory)

    app = FastAPI(title="AutoFlow", version="0.1.0")

    _trusted_hosts = {"127.0.0.1", "localhost", "::1", "testserver", "bugfix.local"}

    @app.middleware("http")
    async def _local_origin_guard(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = (request.headers.get("origin") or "").strip()
            if origin and origin != "null":
                parsed = urlparse(origin)
                host = (parsed.hostname or "").lower()
                if host not in _trusted_hosts and parsed.netloc != request.url.netloc:
                    return JSONResponse({"detail": f"Untrusted Origin: {origin}"}, status_code=403)
        return await call_next(request)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return render_workbench_html(inline=False)

    app.include_router(build_settings_router(ctx))
    app.include_router(build_runs_router(ctx))
    app.include_router(build_nodes_router(ctx))
    app.include_router(build_templates_router(ctx))

    return app
