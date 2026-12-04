"""Python version detection, isolated per-repo virtualenv creation, and pip/uv dependency install."""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from .common import (
    _CLAUSE_RE,
    _probe_cmd,
    _read_repo_file_text,
    _sanitized_installer_env,
    evaluate_version_spec,
    venv_dir,
    venv_python,
)


_SAFE_SPEC_RE = re.compile(r"^[0-9a-zA-Z.,<>=!~*\s]+$")


def _needs_python_venv(manifest: dict | None, workspace_dir: str) -> bool:
    if manifest:
        for entry in manifest.get("files", []):
            if entry.get("excluded_reason") is not None or entry.get("is_binary"):
                continue
            if entry.get("role") in {"fixture", "example", "agent-instruction"}:
                continue
            if entry.get("language") == "python" or entry.get("path") in {"pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"}:
                return True
    return any(
        os.path.isfile(os.path.join(workspace_dir, p))
        for p in ("pyproject.toml", "requirements.txt")
    )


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


def version_satisfies_spec(version_str: str | None, spec: str | None) -> bool:
    """Evaluate whether a concrete Python version satisfies a pin or PEP 440 specifier."""
    clean_spec = sanitize_python_spec(spec)
    return evaluate_version_spec(version_str, clean_spec)


def probe_python_version(python_bin: str | None) -> str | None:
    if not python_bin:
        return None
    ok, out = _probe_cmd([
        python_bin, "-c",
        "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
    ])
    return out.strip() if ok and out else None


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


def build_python_install_hint(
    *,
    missing_venv: bool = False,
    required_python: str | None = None,
    has_uv: bool = False,
    platform_name: str | None = None,
) -> str | None:
    """Return a safe, OS-appropriate suggestion when Python venv or version setup needs help."""
    plat = (platform_name or sys.platform).lower()
    if missing_venv:
        if plat.startswith("linux"):
            return "sudo apt update && sudo apt install -y python3-venv"
        if plat == "darwin":
            return "brew install uv"
        if plat.startswith("win"):
            return "winget install -e --id astral-sh.uv"
        return "python3 -m pip install --user uv"
    if required_python:
        if has_uv:
            return f"uv python install {required_python}"
        if plat.startswith("win"):
            return "winget install -e --id astral-sh.uv"
        if plat == "darwin":
            return "brew install uv"
        return "curl -LsSf https://astral.sh/uv/install.sh | sh"
    return None


def _build_python_checks(
    *,
    py_bin: str | None,
    actual_ver: str | None,
    required_python: str | None,
    version_match: bool,
    uv_path: str | None,
) -> list[dict]:
    uv_ver = None
    if uv_path:
        ok, out = _probe_cmd([uv_path, "--version"])
        if ok and out:
            uv_ver = out.strip()
    if py_bin:
        ver_label = f"Python {actual_ver}" if actual_ver else "Python"
        venv_detail = (
            f"{ver_label} (requires {required_python})"
            if required_python and not version_match
            else f"{ver_label} (.hollowgit/venv)"
        )
    else:
        venv_detail = "Failed to create .hollowgit/venv"
    return [
        {
            "id": "python_venv",
            "label": "Isolated venv",
            "required": True,
            "ok": bool(py_bin) and version_match,
            "version": actual_ver,
            "detail": venv_detail,
        },
        {
            "id": "uv",
            "label": "uv (fast Python/venv)",
            "required": False,
            "ok": bool(uv_path),
            "version": uv_ver,
            "detail": uv_ver if uv_ver else "optional (install uv to auto-provision pinned Python versions)",
        },
    ]


def ensure_python_venv(
    workspace_dir: str,
    *,
    dep_files: list[str],
    required_python: str | None = None,
    required_source: str | None = None,
    recreate: bool = False,
) -> dict:
    """Create or verify an isolated Python virtualenv at ``<workspace>/.hollowgit/venv``."""
    ws = os.path.abspath(workspace_dir)
    clean_req = sanitize_python_spec(required_python)
    target = venv_dir(ws)
    if recreate and os.path.exists(target):
        from ..gitio import rmtree_force
        try:
            rmtree_force(target)
        except OSError:
            shutil.rmtree(target, ignore_errors=True)

    existing_py = venv_python(ws)
    can_install = any(f in dep_files for f in ("requirements.txt", "pyproject.toml"))
    detected_uv = shutil.which("uv")
    if existing_py:
        actual_ver = probe_python_version(existing_py)
        ver_match = version_satisfies_spec(actual_ver, clean_req)
        install_hint = (
            build_python_install_hint(required_python=clean_req, has_uv=bool(detected_uv))
            if clean_req and not ver_match
            else None
        )
        return {
            "kind": "python",
            "label": "Isolated Repo Env",
            "ready": True,
            "path": target,
            "python_bin": existing_py,
            "python_version": actual_ver,
            "required_python": clean_req,
            "required_source": required_source if clean_req else None,
            "version_match": ver_match,
            "creator": "existing",
            "dep_files": dep_files,
            "checks": _build_python_checks(
                py_bin=existing_py,
                actual_ver=actual_ver,
                required_python=clean_req,
                version_match=ver_match,
                uv_path=detected_uv,
            ),
            "install_hint": install_hint,
            "can_install_deps": can_install,
            "deps_installed": False,
        }

    Path(target).parent.mkdir(parents=True, exist_ok=True)
    uv_path = detected_uv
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
                "label": "Isolated Repo Env",
                "ready": False,
                "path": target,
                "python_bin": None,
                "python_version": None,
                "required_python": clean_req,
                "required_source": required_source if clean_req else None,
                "version_match": False,
                "creator": "venv",
                "dep_files": dep_files,
                "checks": _build_python_checks(
                    py_bin=None,
                    actual_ver=None,
                    required_python=clean_req,
                    version_match=False,
                    uv_path=detected_uv,
                ),
                "install_hint": build_python_install_hint(missing_venv=True, has_uv=bool(detected_uv)),
                "can_install_deps": can_install,
                "deps_installed": False,
                "error": (proc.stderr or proc.stdout or "venv creation failed").strip()[:400],
            }

    py_bin = venv_python(ws)
    actual_ver = probe_python_version(py_bin)
    ver_match = version_satisfies_spec(actual_ver, clean_req)
    install_hint = (
        build_python_install_hint(required_python=clean_req, has_uv=bool(detected_uv))
        if clean_req and not ver_match
        else None
    )
    out = {
        "kind": "python",
        "label": "Isolated Repo Env",
        "ready": True,
        "path": target,
        "python_bin": py_bin,
        "python_version": actual_ver,
        "required_python": clean_req,
        "required_source": required_source if clean_req else None,
        "version_match": ver_match,
        "creator": creator,
        "dep_files": dep_files,
        "checks": _build_python_checks(
            py_bin=py_bin,
            actual_ver=actual_ver,
            required_python=clean_req,
            version_match=ver_match,
            uv_path=detected_uv,
        ),
        "install_hint": install_hint,
        "can_install_deps": can_install,
        "deps_installed": False,
    }
    if warning_msg and not ver_match:
        out["warning"] = warning_msg
    return out


def install_python_deps(workspace_dir: str, *, dep_files: list[str], timeout_s: float = 300.0) -> dict:
    ws = os.path.abspath(workspace_dir)
    req_txt = os.path.join(ws, "requirements.txt")
    env_info = ensure_python_venv(ws, dep_files=dep_files)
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
