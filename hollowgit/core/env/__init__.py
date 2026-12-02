"""Pre-flight core checks and language-scoped per-repo environment manager.

Public facade over the modular per-language environment providers in ``hollowgit.core.env``.
"""

from __future__ import annotations

import os

from .c_cpp import (
    C_CPP_BUILD_FILES,
    build_c_cpp_install_hint,
    check_compiler_standard_compat,
    detect_c_cpp_dep_files,
    detect_c_cpp_requirements,
    ensure_c_cpp_env,
)
from .common import (
    CONTAINER_CONFIG_FILES,
    VENV_REL_DIR,
    _probe_cmd,
    _read_repo_file_text,
    _sanitized_installer_env,
    detect_container_files,
    detect_environment,
    ensure_workspace_vscode_settings,
    evaluate_version_spec,
    parse_version_tuple,
    venv_bin_dir,
    venv_dir,
    venv_python,
)
from .js_ts_jsx_tsx import (
    build_js_install_hint,
    detect_js_package_manager,
    detect_node_requirement,
    ensure_js_env,
    install_js_deps,
    sanitize_node_spec,
)
from .python import (
    _needs_python_venv,
    build_python_install_hint,
    detect_python_requirement,
    ensure_python_venv,
    install_python_deps,
    probe_python_version,
    sanitize_python_spec,
    version_satisfies_spec,
)


_PYTHON_MANIFEST_FILES = {"pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"}
_C_CPP_ONLY_MANIFEST_FILES = {"CMakeLists.txt", "meson.build", "vcpkg.json", "conanfile.txt", "conanfile.py"}
_JS_LANGUAGES = {"javascript", "typescript", "jsx", "tsx"}
_C_CPP_LANGUAGES = {"c", "cpp"}
_STATIC_WEB_LANGUAGES = {"html", "css"}


def _has_static_web_files(manifest: dict | None, workspace_dir: str) -> bool:
    if manifest:
        for entry in manifest.get("files", []):
            if entry.get("excluded_reason") is not None or entry.get("is_binary"):
                continue
            if entry.get("role") in {"fixture", "example", "agent-instruction"}:
                continue
            if entry.get("language") in _STATIC_WEB_LANGUAGES:
                return True
    if workspace_dir and os.path.isdir(workspace_dir):
        for fname in ("index.html", "index.htm", "styles.css", "style.css"):
            if os.path.isfile(os.path.join(workspace_dir, fname)):
                return True
    return False


def ensure_static_web_env(workspace_dir: str, manifest: dict | None = None) -> dict:
    """Return a ready environment descriptor for static HTML/CSS-only repositories."""
    langs: list[str] = []
    if manifest:
        seen = {
            e.get("language")
            for e in manifest.get("files", [])
            if e.get("excluded_reason") is None
            and not e.get("is_binary")
            and e.get("role") not in {"fixture", "example", "agent-instruction"}
            and e.get("language") in _STATIC_WEB_LANGUAGES
        }
        langs = sorted(seen)
    return {
        "kind": "static_web",
        "label": "Static Web (HTML / CSS)",
        "ready": True,
        "languages": langs or ["html", "css"],
        "summary": "No extra runtime required",
        "dep_files": [],
        "checks": [],
        "warning": None,
        "install_hint": None,
        "can_install_deps": False,
        "deps_installed": False,
    }


def detect_repo_languages(manifest: dict | None, workspace_dir: str) -> list[str]:
    """Return ordered environment provider ids needed for this repository.

    Inspects only non-excluded, non-fixture source files and root manifest files so
    vendored third-party scripts (e.g. ``third_party/``) never trigger an unrelated runtime.
    """
    counts: dict[str, int] = {"c_cpp": 0, "python": 0, "js_ts_jsx_tsx": 0}
    has_makefile = False
    if manifest:
        for entry in manifest.get("files", []):
            if entry.get("excluded_reason") is not None or entry.get("is_binary"):
                continue
            if entry.get("role") in {"fixture", "example", "agent-instruction"}:
                continue
            path = entry.get("path") or ""
            lang = entry.get("language") or ""
            if lang in _C_CPP_LANGUAGES:
                counts["c_cpp"] += 1
            elif lang == "python":
                counts["python"] += 1
            elif lang in _JS_LANGUAGES:
                counts["js_ts_jsx_tsx"] += 1

            if path in _C_CPP_ONLY_MANIFEST_FILES:
                counts["c_cpp"] = max(counts["c_cpp"], 1)
            elif path in {"Makefile", "GNUmakefile"}:
                has_makefile = True
            elif path in _PYTHON_MANIFEST_FILES:
                counts["python"] = max(counts["python"], 1)
            elif path == "package.json":
                counts["js_ts_jsx_tsx"] = max(counts["js_ts_jsx_tsx"], 1)

    if workspace_dir and os.path.isdir(workspace_dir):
        if any(os.path.isfile(os.path.join(workspace_dir, p)) for p in _C_CPP_ONLY_MANIFEST_FILES):
            counts["c_cpp"] = max(counts["c_cpp"], 1)
        if any(os.path.isfile(os.path.join(workspace_dir, p)) for p in ("Makefile", "GNUmakefile")):
            has_makefile = True
        if any(os.path.isfile(os.path.join(workspace_dir, p)) for p in ("pyproject.toml", "requirements.txt")):
            counts["python"] = max(counts["python"], 1)
        if os.path.isfile(os.path.join(workspace_dir, "package.json")):
            counts["js_ts_jsx_tsx"] = max(counts["js_ts_jsx_tsx"], 1)

    if has_makefile and counts["c_cpp"] == 0 and counts["python"] == 0 and counts["js_ts_jsx_tsx"] == 0:
        counts["c_cpp"] = 1

    active = [k for k, v in counts.items() if v > 0]
    active.sort(key=lambda k: (-counts[k], k))
    return active


def detect_dependency_files(workspace_dir: str, manifest: dict | None = None) -> list[str]:
    candidates = ("requirements.txt", "pyproject.toml", "package.json", *C_CPP_BUILD_FILES)
    found: list[str] = []
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    for rel in candidates:
        if rel in manifest_paths or os.path.isfile(os.path.join(workspace_dir, rel)):
            found.append(rel)
    return found


def ensure_repo_env(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
    force_python: bool = False,
    required_python: str | None = None,
    required_source: str | None = None,
    recreate: bool = False,
) -> dict:
    """Detect the repository's language(s) and initialize ONLY the matching environment(s)."""
    ws = os.path.abspath(workspace_dir)
    langs = detect_repo_languages(manifest, ws)
    if force_python and "python" not in langs:
        langs.insert(0, "python")

    environments: list[dict] = []
    py_env: dict | None = None
    for lang_id in langs:
        if lang_id == "python":
            py_dep_files = [
                f for f in ("requirements.txt", "pyproject.toml")
                if f in {e["path"] for e in (manifest or {}).get("files", [])}
                or os.path.isfile(os.path.join(ws, f))
            ]
            req_spec = required_python
            req_src = required_source
            if not req_spec:
                py_req = detect_python_requirement(ws, clone_blobs=clone_blobs, readme_context=readme_context)
                if py_req:
                    req_spec = py_req["spec"]
                    req_src = py_req["source"]
            py_env = ensure_python_venv(
                ws,
                dep_files=py_dep_files,
                required_python=req_spec,
                required_source=req_src,
                recreate=recreate,
            )
            environments.append(py_env)
        elif lang_id == "c_cpp":
            environments.append(
                ensure_c_cpp_env(
                    ws,
                    manifest=manifest,
                    clone_blobs=clone_blobs,
                    readme_context=readme_context,
                )
            )
        elif lang_id == "js_ts_jsx_tsx":
            environments.append(
                ensure_js_env(
                    ws,
                    manifest=manifest,
                    clone_blobs=clone_blobs,
                    readme_context=readme_context,
                )
            )

    if not environments and _has_static_web_files(manifest, ws):
        langs = ["static_web"]
        environments.append(ensure_static_web_env(ws, manifest=manifest))

    container_info = detect_container_files(ws, manifest=manifest)

    dep_files: list[str] = []
    for env_item in environments:
        for df in env_item.get("dep_files") or []:
            if df not in dep_files:
                dep_files.append(df)

    if not environments:
        clean_req = sanitize_python_spec(required_python)
        return {
            "kind": "none",
            "languages": [],
            "environments": [],
            "container": container_info,
            "ready": True,
            "path": None,
            "python_bin": None,
            "python_version": None,
            "required_python": clean_req,
            "required_source": required_source if clean_req else None,
            "version_match": True,
            "creator": None,
            "dep_files": detect_dependency_files(ws, manifest),
            "deps_installed": False,
        }

    primary = environments[0]
    out: dict = {
        "kind": primary["kind"],
        "languages": langs,
        "environments": environments,
        "container": container_info,
        "ready": all(e.get("ready", True) for e in environments),
        "path": py_env["path"] if py_env else None,
        "python_bin": py_env["python_bin"] if py_env else None,
        "python_version": py_env["python_version"] if py_env else None,
        "required_python": py_env["required_python"] if py_env else None,
        "required_source": py_env["required_source"] if py_env else None,
        "version_match": py_env["version_match"] if py_env else primary.get("version_match", True),
        "creator": py_env["creator"] if py_env else None,
        "dep_files": dep_files,
        "deps_installed": any(e.get("deps_installed") for e in environments),
    }
    if primary.get("warning"):
        out["warning"] = primary["warning"]
    elif py_env and py_env.get("warning"):
        out["warning"] = py_env["warning"]
    if primary.get("error"):
        out["error"] = primary["error"]
    return out


def ensure_repo_venv(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
    force_python: bool = False,
    required_python: str | None = None,
    required_source: str | None = None,
    recreate: bool = False,
) -> dict:
    """Backward-compatible entry point delegating to ``ensure_repo_env``."""
    return ensure_repo_env(
        workspace_dir,
        manifest=manifest,
        clone_blobs=clone_blobs,
        readme_context=readme_context,
        force_python=force_python,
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
    target: str | None = None,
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

    if target == "python":
        if os.path.isfile(req_txt) or os.path.isfile(pyproject):
            return install_python_deps(ws, dep_files=detect_dependency_files(ws), timeout_s=timeout_s)
        return {"ok": True, "code": "no_deps", "message": "No installable requirements.txt or pyproject.toml present in learner workspace yet."}

    if target == "js_ts_jsx_tsx":
        if os.path.isfile(pkg_json):
            return install_js_deps(ws, timeout_s=timeout_s)
        return {"ok": True, "code": "no_deps", "message": "No installable package.json present in learner workspace yet."}

    if os.path.isfile(req_txt) or os.path.isfile(pyproject):
        return install_python_deps(ws, dep_files=detect_dependency_files(ws), timeout_s=timeout_s)
    if os.path.isfile(pkg_json):
        return install_js_deps(ws, timeout_s=timeout_s)
    return {"ok": True, "code": "no_deps", "message": "No installable requirements.txt, pyproject.toml, or package.json present in learner workspace yet."}


__all__ = [
    "CONTAINER_CONFIG_FILES",
    "C_CPP_BUILD_FILES",
    "VENV_REL_DIR",
    "_needs_python_venv",
    "_probe_cmd",
    "_read_repo_file_text",
    "_sanitized_installer_env",
    "build_c_cpp_install_hint",
    "build_js_install_hint",
    "build_python_install_hint",
    "check_compiler_standard_compat",
    "detect_c_cpp_dep_files",
    "detect_c_cpp_requirements",
    "detect_container_files",
    "detect_dependency_files",
    "detect_environment",
    "detect_js_package_manager",
    "detect_node_requirement",
    "detect_python_requirement",
    "detect_repo_languages",
    "ensure_c_cpp_env",
    "ensure_js_env",
    "ensure_python_venv",
    "ensure_repo_env",
    "ensure_repo_venv",
    "ensure_static_web_env",
    "ensure_workspace_vscode_settings",
    "evaluate_version_spec",
    "install_js_deps",
    "install_python_deps",
    "install_repo_deps",
    "parse_version_tuple",
    "probe_python_version",
    "sanitize_node_spec",
    "sanitize_python_spec",
    "venv_bin_dir",
    "venv_dir",
    "venv_python",
    "version_satisfies_spec",
]
