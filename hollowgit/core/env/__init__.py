"""Pre-flight environment checks and isolated per-repo environment manager.

Public facade over the modular per-language environment providers in ``hollowgit.core.env``.
"""

from __future__ import annotations

import os

from .common import (
    VENV_REL_DIR,
    _probe_cmd,
    _read_repo_file_text,
    _sanitized_installer_env,
    detect_environment,
    ensure_workspace_vscode_settings,
    parse_version_tuple,
    venv_bin_dir,
    venv_dir,
    venv_python,
)
from .js_ts_jsx_tsx import install_js_deps
from .python import (
    _needs_python_venv,
    detect_python_requirement,
    ensure_python_venv,
    install_python_deps,
    probe_python_version,
    sanitize_python_spec,
    version_satisfies_spec,
)


def detect_dependency_files(workspace_dir: str, manifest: dict | None = None) -> list[str]:
    candidates = ("requirements.txt", "pyproject.toml", "package.json")
    found: list[str] = []
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    for rel in candidates:
        if rel in manifest_paths or os.path.isfile(os.path.join(workspace_dir, rel)):
            found.append(rel)
    return found


def ensure_repo_venv(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    force_python: bool = False,
    required_python: str | None = None,
    required_source: str | None = None,
    recreate: bool = False,
) -> dict:
    """Create an isolated virtualenv at ``<workspace>/.hollowgit/venv`` if needed."""
    ws = os.path.abspath(workspace_dir)
    dep_files = detect_dependency_files(ws, manifest)
    clean_req = sanitize_python_spec(required_python)
    if not force_python and not _needs_python_venv(manifest, ws):
        return {
            "kind": "none",
            "ready": True,
            "path": None,
            "python_bin": None,
            "python_version": None,
            "required_python": clean_req,
            "required_source": required_source if clean_req else None,
            "version_match": True,
            "creator": None,
            "dep_files": dep_files,
            "deps_installed": False,
        }
    return ensure_python_venv(
        ws,
        dep_files=dep_files,
        required_python=required_python,
        required_source=required_source,
        recreate=recreate,
    )


def install_repo_deps(
    workspace_dir: str,
    *,
    consent: bool = False,
    workspace_trust: bool = False,
    timeout_s: float = 300.0,
) -> dict:
    """Install repo dependencies strictly inside the learner workspace (consent-gated)."""
    if not consent:
        return {"ok": False, "code": "consent_required", "error": "Explicit user consent is required to install repository dependencies."}
    if not workspace_trust:
        return {"ok": False, "code": "workspace_trust_required", "error": "Workspace Trust is required to install repository dependencies."}

    ws = os.path.abspath(workspace_dir)
    req_txt = os.path.join(ws, "requirements.txt")
    pyproject = os.path.join(ws, "pyproject.toml")
    pkg_json = os.path.join(ws, "package.json")

    if os.path.isfile(req_txt) or os.path.isfile(pyproject):
        return install_python_deps(ws, dep_files=detect_dependency_files(ws), timeout_s=timeout_s)
    if os.path.isfile(pkg_json):
        return install_js_deps(ws, timeout_s=timeout_s)
    return {"ok": True, "code": "no_deps", "message": "No requirements.txt, pyproject.toml, or package.json present in learner workspace yet."}


__all__ = [
    "VENV_REL_DIR",
    "_needs_python_venv",
    "_probe_cmd",
    "_read_repo_file_text",
    "_sanitized_installer_env",
    "detect_dependency_files",
    "detect_environment",
    "detect_python_requirement",
    "ensure_python_venv",
    "ensure_repo_venv",
    "ensure_workspace_vscode_settings",
    "install_js_deps",
    "install_python_deps",
    "install_repo_deps",
    "parse_version_tuple",
    "probe_python_version",
    "sanitize_python_spec",
    "venv_bin_dir",
    "venv_dir",
    "venv_python",
    "version_satisfies_spec",
]
