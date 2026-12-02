"""Keep the HA Auto Bugfix entry pinned to the Antigravity conversation composer.

The plugin already renders its panel as an MCP App, reachable from the sidebar
entry Antigravity generates. This module adds a second, more convenient entry at
the end of the composer footer (right after the model / token-speed row) that
opens the very same panel.

Antigravity is an Electron app and exposes no plugin API for composer buttons, so
the entry is mounted by evaluating a small script inside the hub renderer over the
Chrome DevTools Protocol. The renderer side lives next to the plugin manifest:

    ~/.gemini/config/plugins/ha-auto-bugfix/native/composer-entry/

``start_injector()`` is called when the MCP server boots. It is best-effort and
never raises: a missing Node runtime or a disabled debug port must not break the
MCP server itself.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

__all__ = ["start_injector", "injector_dir", "injector_running"]

_ENV_DIR = "HA_BUGFIX_ENTRY_DIR"
_ENV_DISABLE = "HA_BUGFIX_NO_UI_ENTRY"
_DEFAULT_DIR = Path.home() / ".gemini/config/plugins/ha-auto-bugfix/native/composer-entry"
_LOG = Path.home() / "Library/Logs/ha-auto-bugfix-composer-entry.log"


def injector_dir() -> Path:
    return Path(os.environ.get(_ENV_DIR) or _DEFAULT_DIR)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def injector_running() -> bool:
    """True when the node injector is already alive (see the lock in main.mjs)."""
    import tempfile

    lock = Path(tempfile.gettempdir()) / "ha-bugfix-composer-entry.lock"
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return pid > 0 and _pid_alive(pid)


def start_injector() -> str:
    """Spawn the injector if needed. Returns a short status string, never raises."""
    if os.environ.get(_ENV_DISABLE) == "1":
        return "disabled"
    directory = injector_dir()
    runner = directory / "run.sh"
    if not runner.exists():
        return f"skipped: {runner} not found"
    if injector_running():
        return "already running"
    try:
        _LOG.parent.mkdir(parents=True, exist_ok=True)
        with _LOG.open("ab") as log:
            subprocess.Popen(  # noqa: S603 - fixed, plugin-owned script
                ["/bin/sh", str(runner)],
                cwd=str(directory),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                close_fds=True,
            )
        return "started"
    except Exception as exc:  # pragma: no cover - defensive
        return f"failed: {exc}"
