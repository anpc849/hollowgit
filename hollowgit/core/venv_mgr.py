"""Pre-flight environment checks and isolated per-repo virtual environment manager.

Each learner workspace gets its own virtual environment at ``<workspace>/.hollowgit/venv``,
isolated from the user's host/global Python and from HollowGit's own runtime environment.
Dependency installation from untrusted repositories always requires explicit consent
and Workspace Trust.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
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
    *,
    graduated: bool = False,
) -> str | None:
    """Write workspace-local .vscode/settings.json for isolated Python & Copilot isolation.

    Only touches ``<workspace>/.vscode/settings.json`` (never global user settings) and
    preserves any existing workspace settings. When ``graduated`` is True (repo 100%
    completed), Copilot isolation keys are removed so the user can freely customize code.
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

    if graduated:
        updated.pop("github.copilot.enable", None)
        updated.pop("github.copilot.editor.enableAutoCompletions", None)
        updated.pop("github.copilot.nextEditSuggestions.enabled", None)
    else:
        # Disable Copilot inline autocompletions & Next Edit Suggestions strictly inside this
        # HollowGit practice workspace so Copilot never conflicts with HollowGit's repo target suggestions.
        updated["github.copilot.enable"] = {"*": False}
        updated["github.copilot.editor.enableAutoCompletions"] = False
        updated["github.copilot.nextEditSuggestions.enabled"] = False

    if updated == existing and os.path.isfile(settings_path):
        return settings_path

    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    with open(settings_path, "w", encoding="utf-8", newline="\n") as handle:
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


_SAFE_SPEC_RE = re.compile(r"^[0-9a-zA-Z.,<>=!~*\s]+$")
_CLAUSE_RE = re.compile(r"^(==|!=|<=|>=|~=|<|>)?\s*([0-9]+(?:\.[0-9]+){0,2})(?:\.\*)?$")


def sanitize_python_spec(raw: str | None) -> str | None:
    """Normalise and strictly validate a Python version pin or PEP 440 specifier."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("\"'`").strip()
    if not text or len(text) > 48:
        return None
    low = text.lower()
    if low in {"none", "null", "any", "*"}:
        return None
    # Handle runtime.txt ("python-3.10.14") or prose prefix ("Python 3.10")
    text = re.sub(r"(?i)^python[-\s]+", "", text).strip()
    # Handle Poetry caret syntax ("^3.10" -> ">=3.10,<4.0")
    caret = re.match(r"^\^\s*([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$", text)
    if caret:
        maj, minor = int(caret.group(1)), int(caret.group(2))
        patch = caret.group(3)
        lo = f"{maj}.{minor}.{patch}" if patch is not None else f"{maj}.{minor}"
        text = f">={lo},<{maj + 1}.0"
    # Handle trailing "+" shorthand ("3.10+" -> ">=3.10")
    plus = re.match(r"^([0-9]+\.[0-9]+(?:\.[0-9]+)?)\+$", text)
    if plus:
        text = f">={plus.group(1)}"
    if not text or len(text) > 48 or not any(ch.isdigit() for ch in text):
        return None
    if not _SAFE_SPEC_RE.match(text):
        return None
    # Verify every comma-separated clause parses cleanly
    clauses = [c.strip() for c in text.split(",") if c.strip()]
    if not clauses:
        return None
    for clause in clauses:
        if not _CLAUSE_RE.match(clause):
            return None
    return ",".join(clauses)


def parse_version_tuple(version_str: str | None) -> tuple[int, int, int] | None:
    if not isinstance(version_str, str):
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version_str)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def version_satisfies_spec(version_str: str | None, spec: str | None) -> bool:
    """Evaluate whether a concrete Python version satisfies a pin or PEP 440 specifier."""
    clean_spec = sanitize_python_spec(spec)
    if not clean_spec:
        return True
    actual = parse_version_tuple(version_str)
    if actual is None:
        return False
    for clause in clean_spec.split(","):
        m = _CLAUSE_RE.match(clause.strip())
        if not m:
            return False
        op = m.group(1) or "=="
        ver_str = m.group(2)
        parts = [int(p) for p in ver_str.split(".")]
        is_wildcard = clause.strip().endswith(".*") or (m.group(1) is None and len(parts) < 3)
        target = (parts[0], parts[1] if len(parts) > 1 else 0, parts[2] if len(parts) > 2 else 0)

        if op == "==" and is_wildcard:
            if actual[: len(parts)] != tuple(parts):
                return False
        elif op == "!=" and is_wildcard:
            if actual[: len(parts)] == tuple(parts):
                return False
        elif op == "==":
            if actual != target:
                return False
        elif op == "!=":
            if actual == target:
                return False
        elif op == ">=":
            if actual < target:
                return False
        elif op == "<=":
            if actual > target:
                return False
        elif op == ">":
            if actual <= target:
                return False
        elif op == "<":
            if actual >= target:
                return False
        elif op == "~=":
            # Compatible release: >=target and prefix match on all but last segment
            if actual < target:
                return False
            prefix_len = max(1, len(parts) - 1)
            if actual[:prefix_len] != tuple(parts[:prefix_len]):
                return False
    return True


def probe_python_version(python_bin: str | None) -> str | None:
    if not python_bin:
        return None
    ok, out = _probe_cmd([
        python_bin, "-c",
        "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
    ])
    return out.strip() if ok and out else None


def _read_repo_file_text(workspace_dir: str, rel_path: str, clone_blobs: dict[str, bytes] | None) -> str | None:
    if clone_blobs and rel_path in clone_blobs:
        return clone_blobs[rel_path].decode("utf-8", "replace")
    disk_path = os.path.join(workspace_dir, *rel_path.split("/"))
    if os.path.isfile(disk_path):
        try:
            with open(disk_path, "rb") as handle:
                return handle.read().decode("utf-8", "replace")
        except OSError:
            return None
    return None


def detect_python_requirement(
    workspace_dir: str,
    *,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
) -> dict | None:
    """Detect required Python version from repo config files, falling back to README context."""
    # 1. .python-version
    pv = _read_repo_file_text(workspace_dir, ".python-version", clone_blobs)
    if pv:
        for line in pv.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            spec = sanitize_python_spec(line)
            if spec:
                return {"spec": spec, "source": ".python-version", "raw": line}
            break

    # 2. pyproject.toml
    pyproj = _read_repo_file_text(workspace_dir, "pyproject.toml", clone_blobs)
    if pyproj:
        try:
            data = tomllib.loads(pyproj)
            raw_req = (data.get("project") or {}).get("requires-python")
            if not raw_req:
                poetry_deps = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
                raw_req = poetry_deps.get("python")
            spec = sanitize_python_spec(raw_req)
            if spec:
                return {"spec": spec, "source": "pyproject.toml", "raw": str(raw_req)}
        except (ValueError, KeyError, TypeError):
            pass

    # 3. setup.cfg
    setup_cfg = _read_repo_file_text(workspace_dir, "setup.cfg", clone_blobs)
    if setup_cfg:
        cp = configparser.ConfigParser()
        try:
            cp.read_string(setup_cfg)
            raw_req = cp.get("options", "python_requires", fallback="").strip()
            spec = sanitize_python_spec(raw_req)
            if spec:
                return {"spec": spec, "source": "setup.cfg", "raw": raw_req}
        except (configparser.Error, ValueError):
            pass

    # 4. runtime.txt (e.g. python-3.10.14)
    runtime = _read_repo_file_text(workspace_dir, "runtime.txt", clone_blobs)
    if runtime:
        for line in runtime.splitlines():
            line = line.strip()
            if line.lower().startswith("python"):
                spec = sanitize_python_spec(line)
                if spec:
                    return {"spec": spec, "source": "runtime.txt", "raw": line}

    # 5. .tool-versions (asdf / mise)
    tool_ver = _read_repo_file_text(workspace_dir, ".tool-versions", clone_blobs)
    if tool_ver:
        for line in tool_ver.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0].lower() == "python":
                spec = sanitize_python_spec(parts[1])
                if spec:
                    return {"spec": spec, "source": ".tool-versions", "raw": line.strip()}

    # 6. Fallback: README structured context (LLM or deterministic extractor)
    if isinstance(readme_context, dict):
        pv_ctx = readme_context.get("python_version")
        if isinstance(pv_ctx, dict):
            spec = sanitize_python_spec(pv_ctx.get("spec"))
            if spec:
                src_path = readme_context.get("source_path") or "README.md"
                tag = f"{src_path} (LLM)" if readme_context.get("extracted_by") == "llm" else src_path
                return {"spec": spec, "source": tag, "raw": pv_ctx.get("raw_mention") or spec}

    return None


def _find_matching_system_python(required_python: str | None) -> str:
    if not required_python:
        return sys.executable
    sys_ver = probe_python_version(sys.executable)
    if sys_ver and version_satisfies_spec(sys_ver, required_python):
        return sys.executable
    for candidate_name in ("python3.13", "python3.12", "python3.11", "python3.10", "python3.9", "python3.8", "python3", "python"):
        found = shutil.which(candidate_name)
        if not found:
            continue
        ver = probe_python_version(found)
        if ver and version_satisfies_spec(ver, required_python):
            return found
    return sys.executable


def ensure_repo_venv(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    force_python: bool = False,
    required_python: str | None = None,
    required_source: str | None = None,
    recreate: bool = False,
) -> dict:
    """Create an isolated virtualenv at ``<workspace>/.hollowgit/venv`` if needed.

    Prefers ``uv venv`` when installed (supporting automatic Python version provisioning
    via ``--python <spec>``), falling back to ``python -m venv``.
    Never touches any global or host Python environment.
    """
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

    target = venv_dir(ws)
    if recreate and os.path.exists(target):
        from .gitio import rmtree_force
        try:
            rmtree_force(target)
        except OSError:
            shutil.rmtree(target, ignore_errors=True)

    existing_py = venv_python(ws)
    if existing_py:
        actual_ver = probe_python_version(existing_py)
        return {
            "kind": "python",
            "ready": True,
            "path": target,
            "python_bin": existing_py,
            "python_version": actual_ver,
            "required_python": clean_req,
            "required_source": required_source if clean_req else None,
            "version_match": version_satisfies_spec(actual_ver, clean_req),
            "creator": "existing",
            "dep_files": dep_files,
            "deps_installed": False,
        }

    Path(target).parent.mkdir(parents=True, exist_ok=True)
    uv_path = shutil.which("uv")
    creator = "venv"
    warning_msg: str | None = None
    if uv_path:
        local_match = _find_matching_system_python(clean_req) if clean_req else None
        local_ver = probe_python_version(local_match) if local_match else None
        if clean_req and local_match and version_satisfies_spec(local_ver, clean_req):
            uv_attempts = [[uv_path, "venv", "--python", local_match, "--seed", target]]
        elif clean_req:
            uv_attempts = [
                [uv_path, "venv", "--python", clean_req, "--seed", target],
                [uv_path, "venv", "--seed", target],
            ]
        else:
            uv_attempts = [[uv_path, "venv", "--seed", target]]

        uv_ok = False
        for idx, argv in enumerate(uv_attempts):
            try:
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=180 if (len(uv_attempts) > 1 and idx == 0) else 60,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                proc = None
                warning_msg = f"uv venv attempt failed: {exc}"
            if proc and proc.returncode == 0 and venv_python(ws):
                creator = "uv"
                uv_ok = True
                break
            if len(uv_attempts) > 1 and idx == 0 and proc is not None:
                err_line = (proc.stderr or proc.stdout or "").strip().splitlines()
                warning_msg = f"uv could not provision Python {clean_req}: {err_line[-1] if err_line else 'failed'}"
            if os.path.exists(target):
                shutil.rmtree(target, ignore_errors=True)
        if not uv_ok:
            uv_path = None

    if not uv_path:
        chosen_py = _find_matching_system_python(clean_req)
        proc = subprocess.run(
            [chosen_py, "-m", "venv", target],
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
                "python_version": None,
                "required_python": clean_req,
                "required_source": required_source if clean_req else None,
                "version_match": False,
                "creator": "venv",
                "dep_files": dep_files,
                "deps_installed": False,
                "error": (proc.stderr or proc.stdout or "venv creation failed").strip()[:400],
            }

    py_bin = venv_python(ws)
    actual_ver = probe_python_version(py_bin)
    ver_match = version_satisfies_spec(actual_ver, clean_req)
    out = {
        "kind": "python",
        "ready": True,
        "path": target,
        "python_bin": py_bin,
        "python_version": actual_ver,
        "required_python": clean_req,
        "required_source": required_source if clean_req else None,
        "version_match": ver_match,
        "creator": creator,
        "dep_files": dep_files,
        "deps_installed": False,
    }
    if warning_msg and not ver_match:
        out["warning"] = warning_msg
    return out


_SECRET_ENV_SUBSTRINGS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "AUTH",
)
_SECRET_ENV_PREFIXES = (
    "HOLLOWGIT_LLM_",
    "OPENROUTER_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "AWS_",
    "GITHUB_",
    "GH_",
    "AZURE_",
    "GCP_",
    "GOOGLE_APPLICATION_",
)


def _sanitized_installer_env(venv_path: str | None = None) -> dict[str, str]:
    """Return an environment for pip/uv/npm stripped of host API keys, tokens, and cloud secrets."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(ku.startswith(p) for p in _SECRET_ENV_PREFIXES):
            continue
        if any(sub in ku for sub in _SECRET_ENV_SUBSTRINGS):
            continue
        env[k] = v
    env["PYTHONUTF8"] = "1"
    if venv_path:
        env["VIRTUAL_ENV"] = venv_path
        env["PATH"] = os.pathsep.join([venv_bin_dir(venv_path), env.get("PATH", "")])
    return env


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

        env = _sanitized_installer_env(env_info["path"])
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

    return {"ok": True, "code": "no_deps", "message": "No requirements.txt, pyproject.toml, or package.json present in learner workspace yet."}
