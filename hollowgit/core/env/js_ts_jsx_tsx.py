"""JavaScript / TypeScript / JSX / TSX environment helpers."""

from __future__ import annotations

import os
import shutil
import subprocess

from .common import _sanitized_installer_env


def install_js_deps(workspace_dir: str, *, timeout_s: float = 300.0) -> dict:
    ws = os.path.abspath(workspace_dir)
    npm = shutil.which("npm")
    if not npm:
        return {"ok": False, "code": "npm_missing", "error": "npm not found on PATH"}
    argv = [npm, "install", "--ignore-scripts"]
    env = _sanitized_installer_env()
    try:
        proc = subprocess.run(
            argv, cwd=ws, env=env, capture_output=True, text=True, timeout=timeout_s, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "code": "install_failed", "error": str(exc), "command": " ".join(argv)}
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-3000:]
    return {
        "ok": proc.returncode == 0,
        "code": "installed" if proc.returncode == 0 else "install_failed",
        "command": " ".join(argv),
        "exit_code": proc.returncode,
        "output_tail": output,
    }
