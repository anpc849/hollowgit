"""Pre-flight environment checks and isolated per-repo virtual environment manager.

Each learner workspace gets its own virtual environment at ``<workspace>/.hollowgit/venv``,
isolated from the user's host/global Python and from HollowGit's own runtime environment.
Dependency installation from untrusted repositories always requires explicit consent
and Workspace Trust.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


VENV_REL_DIR = os.path.join(".hollowgit", "venv")


def venv_dir(workspace_dir: str) -> str:
    return os.path.join(os.path.abspath(workspace_dir), VENV_REL_DIR)


def venv_bin_dir(venv_path: str) -> str:
    scripts = os.path.join(venv_path, "Scripts")
    if os.path.isdir(scripts):
        return scripts
    return os.path.join(venv_path, "bin")


def venv_python(workspace_dir: str) -> str | None:
    vdir = venv_dir(workspace_dir)
    for rel in (os.path.join("bin", "python"), os.path.join("Scripts", "python.exe")):
        candidate = os.path.join(vdir, rel)
        if os.path.isfile(candidate):
            return candidate
    return None


def ensure_workspace_vscode_settings(
    workspace_dir: str,
    repo_env: dict | None = None,
) -> str | None:
    """Write workspace-local .vscode/settings.json for isolated Python & Copilot isolation.

    Only touches ``<workspace>/.vscode/settings.json`` (never global user settings) and
    preserves any existing workspace settings.
    """
    ws = os.path.abspath(workspace_dir)
    settings_path = os.path.join(ws, ".vscode", "settings.json")
    existing: dict = {}
    if os.path.isfile(settings_path):
        try:
            with open(settings_path, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
            if isinstance(parsed, dict):
                existing = parsed
            else:
                return None
        except (OSError, ValueError):
            return None

    updated = dict(existing)
    py_bin = (repo_env or {}).get("python_bin") or venv_python(ws)
    if py_bin:
        is_win_layout = py_bin.replace("\\", "/").endswith("/Scripts/python.exe")
        rel_py = ".hollowgit/venv/Scripts/python.exe" if is_win_layout else ".hollowgit/venv/bin/python"
        updated["python.defaultInterpreterPath"] = f"${{workspaceFolder}}/{rel_py}"
        updated["python.terminal.activateEnvironment"] = True
        search_paths = list(updated.get("python-envs.workspaceSearchPaths") or [".venv", "*/.venv"])
        if ".hollowgit/venv" not in search_paths:
            search_paths.insert(0, ".hollowgit/venv")
        updated["python-envs.workspaceSearchPaths"] = search_paths

    # Disable Copilot inline autocompletions strictly inside this HollowGit practice workspace
    # so Copilot never conflicts with HollowGit's exact repo target suggestions.
    updated["github.copilot.enable"] = {"*": False}
    updated["github.copilot.editor.enableAutoCompletions"] = False

    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    with open(settings_path, "w", encoding="utf-8") as handle:
        json.dump(updated, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    return settings_path


def _probe_cmd(argv: list[str], timeout_s: float = 5.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        first = out[0] if out else ""
        return proc.returncode == 0, first
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def detect_environment(python_bin: str | None = None) -> dict:
    """Check installed tools required/recommended for HollowGit."""
    py = python_bin or sys.executable
    git_ok, git_ver = _probe_cmd(["git", "--version"])
    gh_ok, gh_ver = _probe_cmd(["gh", "--version"])
    py_ok, py_ver = _probe_cmd([py, "--version"])
    venv_ok, _ = _probe_cmd([py, "-m", "venv", "--help"])
    uv_ok, uv_ver = _probe_cmd(["uv", "--version"])
    node_ok, node_ver = _probe_cmd(["node", "--version"])
    npm_ok, npm_ver = _probe_cmd(["npm", "--version"])
    ts_ok, ts_ver = _probe_cmd([py, "-c", "import tree_sitter; print('tree-sitter ok')"])

    checks = [
        {
            "id": "git",
            "label": "Git",
            "required": True,
            "ok": git_ok,
            "detail": git_ver if git_ok else "git not found on PATH",
        },
        {
            "id": "python",
            "label": "Python (HollowGit runtime)",
            "required": True,
            "ok": py_ok,
            "detail": f"{py_ver} ({py})" if py_ok else f"Python not found at {py}",
        },
        {
            "id": "tree_sitter",
            "label": "tree-sitter grammars",
            "required": True,
            "ok": ts_ok,
            "detail": ts_ver if ts_ok else "tree-sitter not installed in configured Python",
        },
        {
            "id": "venv",
            "label": "Python venv / uv (isolated repo envs)",
            "required": True,
            "ok": uv_ok or venv_ok,
            "detail": (f"uv ({uv_ver})" if uv_ok else "python -m venv available") if (uv_ok or venv_ok) else "neither uv nor python -m venv is available",
        },
        {
            "id": "uv",
            "label": "uv (fast Python env manager)",
            "required": False,
            "ok": uv_ok,
            "detail": uv_ver if uv_ok else "optional (falls back to python -m venv)",
        },
        {
            "id": "gh",
            "label": "GitHub CLI (gh)",
            "required": False,
            "ok": gh_ok,
            "detail": gh_ver if gh_ok else "optional (public HTTPS git clone works without gh)",
        },
        {
            "id": "node",
            "label": "Node.js / npm (JS/TS repos)",
            "required": False,
            "ok": node_ok and npm_ok,
            "detail": f"node {node_ver}, npm {npm_ver}" if (node_ok and npm_ok) else "optional (needed for JS/TS tests)",
        },
    ]
    ready = all(c["ok"] for c in checks if c["required"])
    return {"ready": ready, "checks": checks}


def detect_dependency_files(workspace_dir: str, manifest: dict | None = None) -> list[str]:
    candidates = ("requirements.txt", "pyproject.toml", "package.json")
    found: list[str] = []
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    for rel in candidates:
        if rel in manifest_paths or os.path.isfile(os.path.join(workspace_dir, rel)):
            found.append(rel)
    return found


def _needs_python_venv(manifest: dict | None, workspace_dir: str) -> bool:
    if manifest:
        for entry in manifest.get("files", []):
            if entry.get("language") == "python" or entry.get("path") in {"pyproject.toml", "requirements.txt"}:
                return True
    return any(
        os.path.isfile(os.path.join(workspace_dir, p))
        for p in ("pyproject.toml", "requirements.txt")
    )


def ensure_repo_venv(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    force_python: bool = False,
) -> dict:
    """Create an isolated virtualenv at ``<workspace>/.hollowgit/venv`` if needed.

    Prefers ``uv venv`` when installed, falling back to ``sys.executable -m venv``.
    Never touches any global or host Python environment.
    """
    ws = os.path.abspath(workspace_dir)
    dep_files = detect_dependency_files(ws, manifest)
    if not force_python and not _needs_python_venv(manifest, ws):
        return {
            "kind": "none",
            "ready": True,
            "path": None,
            "python_bin": None,
            "creator": None,
            "dep_files": dep_files,
            "deps_installed": False,
        }

    target = venv_dir(ws)
    existing_py = venv_python(ws)
    if existing_py:
        return {
            "kind": "python",
            "ready": True,
            "path": target,
            "python_bin": existing_py,
            "creator": "existing",
            "dep_files": dep_files,
            "deps_installed": False,
        }

    Path(target).parent.mkdir(parents=True, exist_ok=True)
    uv_path = shutil.which("uv")
    creator = "venv"
    if uv_path:
        proc = subprocess.run(
            [uv_path, "venv", "--seed", target],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0 and venv_python(ws):
            creator = "uv"
        else:
            if os.path.exists(target):
                shutil.rmtree(target, ignore_errors=True)
            uv_path = None

    if not uv_path:
        proc = subprocess.run(
            [sys.executable, "-m", "venv", target],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "kind": "python",
                "ready": False,
                "path": target,
                "python_bin": None,
                "creator": "venv",
                "dep_files": dep_files,
                "deps_installed": False,
                "error": (proc.stderr or proc.stdout or "venv creation failed").strip()[:400],
            }

    return {
        "kind": "python",
        "ready": True,
        "path": target,
        "python_bin": venv_python(ws),
        "creator": creator,
        "dep_files": dep_files,
        "deps_installed": False,
    }


def install_repo_deps(
    workspace_dir: str,
    *,
    consent: bool = False,
    workspace_trust: bool = False,
    timeout_s: float = 300.0,
) -> dict:
    """Install repo dependencies strictly inside ``<workspace>/.hollowgit/venv`` (consent-gated)."""
    if not consent:
        return {"ok": False, "code": "consent_required", "error": "Explicit user consent is required to install repository dependencies."}
    if not workspace_trust:
        return {"ok": False, "code": "workspace_trust_required", "error": "Workspace Trust is required to install repository dependencies."}

    ws = os.path.abspath(workspace_dir)
    req_txt = os.path.join(ws, "requirements.txt")
    pyproject = os.path.join(ws, "pyproject.toml")
    pkg_json = os.path.join(ws, "package.json")

    if os.path.isfile(req_txt) or os.path.isfile(pyproject):
        env_info = ensure_repo_venv(ws, force_python=True)
        py_bin = env_info.get("python_bin")
        if not env_info.get("ready") or not py_bin:
            return {"ok": False, "code": "venv_failed", "error": env_info.get("error", "Could not create isolated venv")}

        uv_path = shutil.which("uv")
        if os.path.isfile(req_txt):
            argv = [uv_path, "pip", "install", "--python", py_bin, "-r", req_txt] if uv_path else [py_bin, "-m", "pip", "install", "-r", req_txt]
        else:
            argv = [uv_path, "pip", "install", "--python", py_bin, "-e", ws] if uv_path else [py_bin, "-m", "pip", "install", "--no-build-isolation", "-e", ws]

        env = dict(os.environ)
        env["VIRTUAL_ENV"] = env_info["path"]
        env["PATH"] = os.pathsep.join([venv_bin_dir(env_info["path"]), env.get("PATH", "")])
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
            "venv_path": env_info["path"],
            "exit_code": proc.returncode,
            "output_tail": output,
        }

    if os.path.isfile(pkg_json):
        npm = shutil.which("npm")
        if not npm:
            return {"ok": False, "code": "npm_missing", "error": "npm not found on PATH"}
        argv = [npm, "install", "--ignore-scripts"]
        try:
            proc = subprocess.run(
                argv, cwd=ws, capture_output=True, text=True, timeout=timeout_s, check=False,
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

    return {"ok": True, "code": "no_deps", "message": "No requirements.txt, pyproject.toml, or package.json present in learner workspace yet."}
