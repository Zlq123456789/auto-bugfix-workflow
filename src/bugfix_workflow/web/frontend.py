"""Frontend template assembly for both standalone web serving and self-contained MCP App HTML."""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"
STATIC_INDEX = STATIC_DIR / "index.html"

CSS_FILES: tuple[str, ...] = (
    "styles/tokens.css",
    "styles/layout.css",
    "styles/sidebar.css",
    "styles/pipeline.css",
    "styles/workbench.css",
    "styles/template-studio.css",
    "styles/overlays.css",
    "styles/responsive.css",
)

JS_FILES: tuple[str, ...] = (
    "js/state.js",
    "js/ui-feedback.js",
    "js/markdown.js",
    "js/settings.js",
    "js/tasks.js",
    "js/pipeline-svg.js",
    "js/node-drawer.js",
    "js/template-studio.js",
    "js/impact-check.js",
    "js/workbench.js",
    "js/app.js",
)

_INCLUDE_RE = re.compile(r"<!--\s*@include\s+([^\s>]+)\s*-->")


def _safe_static_path(rel_path: str, base_dir: Path) -> Path:
    resolved_base = base_dir.resolve()
    target = (resolved_base / rel_path).resolve()
    try:
        target.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(f"Unsafe frontend include path: {rel_path}") from exc
    return target


def _expand_includes(html: str, base_dir: Path) -> str:
    def _replace(match: re.Match[str]) -> str:
        rel_path = match.group(1)
        part_path = _safe_static_path(rel_path, base_dir)
        return part_path.read_text(encoding="utf-8")

    expanded = html
    for _ in range(5):
        next_html = _INCLUDE_RE.sub(_replace, expanded)
        if next_html == expanded:
            break
        expanded = next_html
    return expanded


def _collect_component_files(base_dir: Path) -> list[Path]:
    comp_dir = base_dir / "components"
    if not comp_dir.is_dir():
        return []
    return sorted(p for p in comp_dir.rglob("*.html") if p.is_file())


def frontend_fingerprint(static_dir: Path | None = None) -> tuple[tuple[str, int], ...]:
    """Return sorted (relative_path, mtime_ns) tuples for all frontend assets."""
    base = (static_dir or STATIC_DIR).resolve()
    tracked: list[Path] = [base / "index.html", *_collect_component_files(base)]
    for rel in (*CSS_FILES, *JS_FILES):
        tracked.append(base / rel)

    entries: list[tuple[str, int]] = []
    for path in tracked:
        if path.is_file():
            rel = path.relative_to(base).as_posix()
            entries.append((rel, path.stat().st_mtime_ns))
    entries.sort(key=lambda item: item[0])
    return tuple(entries)


def render_workbench_html(
    *,
    inline: bool = False,
    extra_head: str = "",
    before_scripts: str = "",
    static_dir: Path | None = None,
) -> str:
    """Render the workbench HTML with either external static assets or inline assets."""
    base = (static_dir or STATIC_DIR).resolve()
    shell_path = base / "index.html"
    html = _expand_includes(shell_path.read_text(encoding="utf-8"), base)

    if inline:
        css_chunks: list[str] = []
        for rel in CSS_FILES:
            css_path = _safe_static_path(rel, base)
            css_chunks.append(f"/* === {rel} === */\n{css_path.read_text(encoding='utf-8')}")
        style_block = "<style>\n" + "\n\n".join(css_chunks) + "\n</style>"

        js_chunks: list[str] = []
        for rel in JS_FILES:
            js_path = _safe_static_path(rel, base)
            js_chunks.append(f"// === {rel} ===\n{js_path.read_text(encoding='utf-8')}")
        script_block = f"{before_scripts}<script>\n" + "\n\n".join(js_chunks) + "\n</script>"
    else:
        style_tags: list[str] = []
        for rel in CSS_FILES:
            css_path = _safe_static_path(rel, base)
            version = css_path.stat().st_mtime_ns
            style_tags.append(f'  <link rel="stylesheet" href="/static/{rel}?v={version}" />')
        style_block = "\n".join(style_tags)

        script_tags: list[str] = []
        for rel in JS_FILES:
            js_path = _safe_static_path(rel, base)
            version = js_path.stat().st_mtime_ns
            script_tags.append(f'  <script src="/static/{rel}?v={version}"></script>')
        script_block = f"{before_scripts}" + "\n".join(script_tags)

    html = html.replace("<!-- @styles -->", style_block, 1)
    html = html.replace("<!-- @scripts -->", script_block, 1)

    if extra_head:
        head_end = html.find("</head>")
        if head_end != -1:
            html = html[:head_end] + extra_head + "\n" + html[head_end:]
        else:
            html = f"{extra_head}\n{html}"
    return html
