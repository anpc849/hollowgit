"""Shared environment probing, version matching, installer env sanitization, and VS Code settings."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys


VENV_REL_DIR = os.path.join(".hollowgit", "venv")

CONTAINER_CONFIG_FILES = (
    ".devcontainer/devcontainer.json",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
)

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

_CLAUSE_RE = re.compile(r"^(==|!=|<=|>=|~=|<|>)?\s*([0-9]+(?:\.[0-9]+){0,2})(?:\.\*)?$")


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


def parse_version_tuple(version_str: str | None) -> tuple[int, int, int] | None:
    if not isinstance(version_str, str):
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version_str)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def evaluate_version_spec(version_str: str | None, clean_spec: str | None) -> bool:
    """Evaluate whether a concrete version satisfies a comma-separated comparator spec."""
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
            if actual < target:
                return False
            prefix_len = max(1, len(parts) - 1)
            if actual[:prefix_len] != tuple(parts[:prefix_len]):
                return False
    return True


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


def detect_environment(python_bin: str | None = None) -> dict:
    """Check core tools required for ALL HollowGit repositories (language-agnostic)."""
    py = python_bin or sys.executable
    git_ok, git_ver = _probe_cmd(["git", "--version"])
    gh_ok, gh_ver = _probe_cmd(["gh", "--version"])
    docker_ok, docker_ver = _probe_cmd(["docker", "--version"])
    py_ok, py_ver = _probe_cmd([py, "--version"])
    ts_ok, ts_ver = _probe_cmd([
        py, "-c",
        "import tree_sitter, tree_sitter_c, tree_sitter_cpp, hollowgit; print('tree-sitter + hollowgit ok')",
    ])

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
            "detail": ts_ver if ts_ok else "tree-sitter grammars not installed in configured Python",
        },
        {
            "id": "gh",
            "label": "GitHub CLI (gh)",
            "required": False,
            "ok": gh_ok,
            "detail": gh_ver if gh_ok else "optional (public HTTPS git clone works without gh)",
        },
        {
            "id": "docker",
            "label": "Docker",
            "required": False,
            "ok": docker_ok,
            "detail": docker_ver if docker_ok else "optional (for devcontainers and containerized builds)",
        },
    ]
    ready = all(c["ok"] for c in checks if c["required"])
    return {"ready": ready, "checks": checks}


def detect_container_files(workspace_dir: str, manifest: dict | None = None) -> dict | None:
    """Detect devcontainer / Dockerfile / Compose files in the repository and probe Docker."""
    ws = os.path.abspath(workspace_dir) if workspace_dir else ""
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    found: list[str] = []
    for rel in CONTAINER_CONFIG_FILES:
        if rel in manifest_paths or (ws and os.path.isfile(os.path.join(ws, *rel.split("/")))):
            found.append(rel)
    if not found:
        return None
    docker_ok, docker_ver = _probe_cmd(["docker", "--version"])
    return {
        "files": found,
        "has_devcontainer": ".devcontainer/devcontainer.json" in found,
        "has_dockerfile": "Dockerfile" in found,
        "docker_ready": docker_ok,
        "docker_version": docker_ver if docker_ok else None,
    }
