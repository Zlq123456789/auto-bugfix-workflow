"""Per-project context resolution, registry persistence, and run matching."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from pydantic import BaseModel, Field

from bugfix_workflow.config import Settings
from bugfix_workflow.integrations.antigravity_client import AntigravityClient, AntigravityClientError
from bugfix_workflow.models import RunRecord
from bugfix_workflow.workspace.git_sandbox import list_repo_branches


class ProjectContext(BaseModel):
    """Active Antigravity / workspace project context sent by the UI or CLI."""

    project_id: str = ""
    project_name: str = ""
    repo_path: str = ""
    cascade_id: str = ""
    view_mode: str = ""
    projects: list[dict[str, str]] = Field(default_factory=list)


class ProjectProfile(BaseModel):
    """Persisted per-project settings & identity stored in runs_dir/projects.json."""

    key: str
    project_id: str = ""
    project_name: str = ""
    repo_path: str = ""
    antigravity_model: str = ""
    target_commit_branch: str = ""
    target_base_branch: str = ""
    jira_project_key: str = ""
    jira_board_id: int | None = None
    jira_quick_filter_id: int | None = None
    gitlab_project_path: str = ""


def normalize_repo_path(raw: str | Path | None) -> str:
    """Normalize a repository path for reliable comparison."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text.rstrip("/")


def is_default_project_context(
    base_cfg: Settings,
    *,
    project_id: str = "",
    repo_path: str | Path | None = None,
) -> bool:
    """Return True when the given project identity matches the .env default project (or is empty)."""
    clean_id = (project_id or "").strip()
    norm_repo = normalize_repo_path(repo_path)
    if not clean_id and not norm_repo:
        return True
    base_id = (base_cfg.antigravity_target_project_id or "").strip()
    base_repo = normalize_repo_path(base_cfg.target_repo_path)
    if clean_id and base_id and clean_id == base_id:
        return True
    if norm_repo and base_repo and norm_repo == base_repo:
        return True
    return False


def ids_match_project(
    rec_project_id: str,
    rec_repo_path: str,
    *,
    project_id: str = "",
    repo_path: str | Path | None = None,
    default_project_id: str = "",
    default_repo_path: str | Path | None = None,
) -> bool:
    """Check whether raw project_id/repo_path metadata belongs to the requested project."""
    req_id = (project_id or "").strip()
    req_repo = normalize_repo_path(repo_path)
    if not req_id and not req_repo:
        return True

    rec_id = (rec_project_id or "").strip()
    rec_repo = normalize_repo_path(rec_repo_path)
    if rec_id or rec_repo:
        if req_id and rec_id and req_id == rec_id:
            return True
        if req_repo and rec_repo and req_repo == rec_repo:
            return True
        return False

    # Legacy runs without project metadata belong exclusively to the default .env project.
    def_id = (default_project_id or "").strip()
    def_repo = normalize_repo_path(default_repo_path)
    if req_id and def_id and req_id == def_id:
        return True
    if req_repo and def_repo and req_repo == def_repo:
        return True
    return False


def record_matches_project(
    rec: RunRecord,
    *,
    project_id: str = "",
    repo_path: str | Path | None = None,
    default_project_id: str = "",
    default_repo_path: str | Path | None = None,
) -> bool:
    """Check whether a RunRecord belongs to the requested project (isolating legacy runs to default project)."""
    return ids_match_project(
        rec.project_id,
        rec.repo_path,
        project_id=project_id,
        repo_path=repo_path,
        default_project_id=default_project_id,
        default_repo_path=default_repo_path,
    )


def _profiles_file(runs_dir: Path) -> Path:
    return runs_dir.resolve() / "projects.json"


def load_project_profiles(runs_dir: Path) -> dict[str, ProjectProfile]:
    """Load all persisted per-project profiles from runs_dir/projects.json."""
    path = _profiles_file(runs_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict):
        return {}
    profiles: dict[str, ProjectProfile] = {}
    for key, val in raw.items():
        if not isinstance(val, dict):
            continue
        try:
            prof = ProjectProfile.model_validate({"key": key, **val})
            profiles[key] = prof
        except Exception:  # noqa: BLE001
            continue
    return profiles


def save_project_profiles(runs_dir: Path, profiles: dict[str, ProjectProfile]) -> None:
    """Persist per-project profiles atomically."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = _profiles_file(runs_dir)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    serializable = {k: v.model_dump() for k, v in profiles.items()}
    tmp.write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def find_matching_profile(
    profiles: dict[str, ProjectProfile],
    *,
    project_id: str = "",
    repo_path: str | Path | None = None,
) -> ProjectProfile | None:
    """Find a saved ProjectProfile matching either project_id or normalized repo_path."""
    clean_id = (project_id or "").strip()
    norm_repo = normalize_repo_path(repo_path)
    if clean_id and clean_id in profiles:
        return profiles[clean_id]
    for prof in profiles.values():
        if clean_id and prof.project_id and prof.project_id == clean_id:
            return prof
    if norm_repo:
        for prof in profiles.values():
            if prof.repo_path and normalize_repo_path(prof.repo_path) == norm_repo:
                return prof
    return None


def make_profile_key(project_id: str = "", repo_path: str | Path | None = None) -> str:
    clean_id = (project_id or "").strip()
    if clean_id:
        return clean_id
    norm_repo = normalize_repo_path(repo_path)
    if norm_repo:
        return f"path:{norm_repo}"
    return "default"


def register_known_projects(
    runs_dir: Path,
    entries: list[dict[str, str]],
) -> None:
    """Upsert identity metadata (id/name/repo_path) for discovered Antigravity projects."""
    if not entries:
        return
    profiles = load_project_profiles(runs_dir)
    changed = False
    for item in entries:
        pid = str(item.get("projectId") or item.get("project_id") or "").strip()
        pname = str(item.get("projectName") or item.get("project_name") or "").strip()
        rpath = normalize_repo_path(item.get("repoPath") or item.get("repo_path") or "")
        if not pid and not rpath:
            continue
        existing = find_matching_profile(profiles, project_id=pid, repo_path=rpath)
        if existing is None:
            key = make_profile_key(pid, rpath)
            profiles[key] = ProjectProfile(
                key=key,
                project_id=pid,
                project_name=pname or (Path(rpath).name if rpath else ""),
                repo_path=rpath,
            )
            changed = True
        else:
            if pid and not existing.project_id:
                existing.project_id = pid
                changed = True
            if pname and existing.project_name != pname:
                existing.project_name = pname
                changed = True
            if rpath and existing.repo_path != rpath:
                existing.repo_path = rpath
                changed = True
    if changed:
        save_project_profiles(runs_dir, profiles)


_GIT_PROBE_TTL_SECONDS = 10.0
_GIT_PROBE_LOCK = threading.Lock()
_GITLAB_PATH_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_DEFAULT_BRANCH_CACHE: dict[str, tuple[float, tuple[str, str]]] = {}


def _infer_gitlab_project_path(repo_path: Path, gitlab_base_url: str) -> str:
    """Infer GitLab owner/repo path from git origin remote if it matches gitlab_base_url."""
    if not (repo_path / ".git").exists():
        return ""
    cache_key = (normalize_repo_path(repo_path), gitlab_base_url.strip())
    now = time.monotonic()
    with _GIT_PROBE_LOCK:
        cached = _GITLAB_PATH_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _GIT_PROBE_TTL_SECONDS:
            return cached[1]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return ""
    result = ""
    if proc.returncode == 0:
        remote_url = proc.stdout.strip()
        if remote_url:
            base_host = re.sub(r"^https?://", "", gitlab_base_url.strip()).split("/")[0].split(":")[0].lower()
            if not base_host or base_host in remote_url.lower():
                m = re.match(r"^(?:https?://[^/]+/|ssh://[^/]+/|[^@]+@[^:]+:)(.+?)(?:\.git)?/?$", remote_url)
                result = m.group(1).strip("/") if m else ""
    with _GIT_PROBE_LOCK:
        if len(_GITLAB_PATH_CACHE) >= 64:
            _GITLAB_PATH_CACHE.clear()
        _GITLAB_PATH_CACHE[cache_key] = (now, result)
    return result


def _infer_default_branches(repo_path: Path) -> tuple[str, str]:
    """Infer sensible (commit_branch, base_branch) from a repository's actual git branches."""
    cache_key = normalize_repo_path(repo_path)
    now = time.monotonic()
    with _GIT_PROBE_LOCK:
        cached = _DEFAULT_BRANCH_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _GIT_PROBE_TTL_SECONDS:
            return cached[1]
    branches, current_branch = list_repo_branches(repo_path)
    if not branches and not current_branch:
        result = ("", "")
    else:
        base_branch = ""
        for cand in ("dev", "main", "master", current_branch):
            if cand and cand in branches:
                base_branch = cand
                break
        if not base_branch and branches:
            base_branch = branches[0]
        commit_branch = current_branch or base_branch
        result = (commit_branch, base_branch)
    with _GIT_PROBE_LOCK:
        if len(_DEFAULT_BRANCH_CACHE) >= 64:
            _DEFAULT_BRANCH_CACHE.clear()
        _DEFAULT_BRANCH_CACHE[cache_key] = (now, result)
    return result


def parse_project_context_header(raw_header: str | None) -> ProjectContext:
    """Decode the ASCII-safe X-Bugfix-Context header sent by the UI bridge."""
    if not raw_header:
        return ProjectContext()
    try:
        decoded = unquote(raw_header.strip())
        data = json.loads(decoded)
    except Exception:  # noqa: BLE001
        return ProjectContext()
    if not isinstance(data, dict):
        return ProjectContext()
    projects_raw = data.get("projects")
    projects: list[dict[str, str]] = []
    if isinstance(projects_raw, list):
        for item in projects_raw:
            if isinstance(item, dict):
                projects.append({str(k): str(v or "") for k, v in item.items()})
    return ProjectContext(
        project_id=str(data.get("projectId") or data.get("project_id") or "").strip(),
        project_name=str(data.get("projectName") or data.get("project_name") or "").strip(),
        repo_path=normalize_repo_path(data.get("repoPath") or data.get("repo_path") or ""),
        cascade_id=str(data.get("cascadeId") or data.get("cascade_id") or "").strip(),
        view_mode=str(data.get("viewMode") or data.get("view_mode") or "").strip(),
        projects=projects,
    )


def enrich_project_context(
    ctx: ProjectContext,
    *,
    runs_dir: Path,
    make_ag_client: Callable[[], AntigravityClient] | None = None,
) -> ProjectContext:
    """Resolve missing project_id/repo_path from known profiles or ConversationService."""
    if ctx.projects:
        register_known_projects(runs_dir, ctx.projects)

    profiles = load_project_profiles(runs_dir)

    if not ctx.project_id and ctx.cascade_id and make_ag_client is not None:
        try:
            ag_client = make_ag_client()
            if ag_client.is_available:
                data = ag_client._post("GetConversation", {"conversationId": ctx.cascade_id})
                conv = data.get("conversation") if isinstance(data, dict) else None
                meta = conv.get("metadata") if isinstance(conv, dict) else None
                if isinstance(meta, dict):
                    pid = str(meta.get("projectId") or "").strip()
                    if pid and pid != "outside-of-project":
                        ctx.project_id = pid
        except AntigravityClientError:
            pass

    if (ctx.project_id or ctx.repo_path) and (not ctx.repo_path or not ctx.project_name or not ctx.project_id):
        prof = find_matching_profile(profiles, project_id=ctx.project_id, repo_path=ctx.repo_path)
        if prof:
            if not ctx.project_id and prof.project_id:
                ctx.project_id = prof.project_id
            if not ctx.repo_path and prof.repo_path:
                ctx.repo_path = prof.repo_path
            if not ctx.project_name and prof.project_name:
                ctx.project_name = prof.project_name

    if ctx.project_id or ctx.repo_path:
        register_known_projects(
            runs_dir,
            [{"project_id": ctx.project_id, "project_name": ctx.project_name, "repo_path": ctx.repo_path}],
        )
    return ctx


def resolve_effective_settings(
    base_cfg: Settings,
    ctx: ProjectContext | None,
    runs_dir: Path | None = None,
) -> tuple[Settings, ProjectContext, bool]:
    """Build project-scoped Settings without leaking .env HA defaults into other projects."""
    active = ctx.model_copy(deep=True) if ctx else ProjectContext()
    is_default = is_default_project_context(
        base_cfg,
        project_id=active.project_id,
        repo_path=active.repo_path,
    )

    eff = base_cfg.model_copy(deep=True)
    rdir = runs_dir or base_cfg.runs_dir
    profiles = load_project_profiles(rdir)
    profile = find_matching_profile(
        profiles,
        project_id=active.project_id or (base_cfg.antigravity_target_project_id if is_default else ""),
        repo_path=active.repo_path or (base_cfg.target_repo_path if is_default else ""),
    )

    if is_default:
        if active.project_id:
            eff.antigravity_target_project_id = active.project_id
        elif profile and profile.project_id and not eff.antigravity_target_project_id:
            eff.antigravity_target_project_id = profile.project_id
        if active.repo_path:
            eff.target_repo_path = Path(active.repo_path)
        if not active.project_id:
            active.project_id = eff.antigravity_target_project_id
        if not active.repo_path:
            active.repo_path = normalize_repo_path(eff.target_repo_path)
        if not active.project_name:
            active.project_name = (profile.project_name if profile and profile.project_name else "") or eff.target_repo_path.name
    else:
        eff.antigravity_target_project_id = active.project_id or (profile.project_id if profile else "")
        if active.repo_path:
            eff.target_repo_path = Path(active.repo_path)
        elif profile and profile.repo_path:
            eff.target_repo_path = Path(profile.repo_path)
            active.repo_path = profile.repo_path
        if not active.project_name:
            active.project_name = (profile.project_name if profile and profile.project_name else "") or eff.target_repo_path.name

        # Clear HA-specific defaults so non-HA projects never impersonate ha-car-factory-web / HAFACTORY.
        inferred_commit, inferred_base = _infer_default_branches(eff.target_repo_path)
        eff.target_commit_branch = inferred_commit
        eff.target_base_branch = inferred_base
        eff.jira_project_key = ""
        eff.jira_quick_filter_id = 0
        eff.gitlab_project_path = _infer_gitlab_project_path(eff.target_repo_path, base_cfg.gitlab_base_url)

    if profile:
        if profile.antigravity_model:
            eff.antigravity_model = profile.antigravity_model
        if profile.target_commit_branch:
            eff.target_commit_branch = profile.target_commit_branch
        if profile.target_base_branch:
            eff.target_base_branch = profile.target_base_branch
        if profile.jira_project_key:
            eff.jira_project_key = profile.jira_project_key
        if profile.jira_board_id is not None:
            eff.jira_board_id = profile.jira_board_id
        if profile.jira_quick_filter_id is not None:
            eff.jira_quick_filter_id = profile.jira_quick_filter_id
        if profile.gitlab_project_path:
            eff.gitlab_project_path = profile.gitlab_project_path

    return eff, active, is_default


def save_project_profile_settings(
    base_cfg: Settings,
    ctx: ProjectContext,
    runs_dir: Path,
    updates: dict[str, Any],
) -> ProjectProfile:
    """Save per-project overrides into runs_dir/projects.json."""
    profiles = load_project_profiles(runs_dir)
    pid = ctx.project_id or ""
    rpath = normalize_repo_path(ctx.repo_path)
    existing = find_matching_profile(profiles, project_id=pid, repo_path=rpath)
    key = existing.key if existing else make_profile_key(pid, rpath)
    prof = existing or ProjectProfile(
        key=key,
        project_id=pid,
        project_name=ctx.project_name or (Path(rpath).name if rpath else base_cfg.target_repo_path.name),
        repo_path=rpath or normalize_repo_path(base_cfg.target_repo_path),
    )
    if pid:
        prof.project_id = pid
    if ctx.project_name:
        prof.project_name = ctx.project_name
    if rpath:
        prof.repo_path = rpath

    for field in (
        "antigravity_model",
        "target_commit_branch",
        "target_base_branch",
        "jira_project_key",
        "jira_board_id",
        "jira_quick_filter_id",
        "gitlab_project_path",
    ):
        if field in updates and updates[field] is not None:
            setattr(prof, field, updates[field])

    profiles[key] = prof
    save_project_profiles(runs_dir, profiles)
    return prof


def list_known_projects(base_cfg: Settings, runs_dir: Path) -> list[dict[str, str]]:
    """Return deduplicated list of known projects (default project + discovered/registered projects)."""
    profiles = load_project_profiles(runs_dir)
    items: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    def _add(pid: str, pname: str, rpath: str, is_def: bool = False) -> None:
        norm = normalize_repo_path(rpath)
        dedup = pid or norm
        if not dedup or dedup in seen_keys:
            return
        if norm and any(normalize_repo_path(x["repo_path"]) == norm for x in items if x["repo_path"]):
            return
        seen_keys.add(dedup)
        items.append(
            {
                "project_id": pid,
                "project_name": pname or (Path(norm).name if norm else "default"),
                "repo_path": norm,
                "is_default": "1" if is_def else "",
            }
        )

    def_pid = (base_cfg.antigravity_target_project_id or "").strip()
    def_rpath = normalize_repo_path(base_cfg.target_repo_path)
    def_prof = find_matching_profile(profiles, project_id=def_pid, repo_path=def_rpath)
    _add(
        def_pid or (def_prof.project_id if def_prof else ""),
        (def_prof.project_name if def_prof and def_prof.project_name else "") or base_cfg.target_repo_path.name,
        def_rpath,
        is_def=True,
    )
    for prof in profiles.values():
        _add(prof.project_id, prof.project_name, prof.repo_path, is_def=False)
    return items
