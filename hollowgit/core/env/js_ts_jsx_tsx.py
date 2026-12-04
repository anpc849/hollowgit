"""JavaScript / TypeScript / JSX / TSX Node version detection, package manager probing, and install."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

from .common import (
    _CLAUSE_RE,
    _probe_cmd,
    _read_repo_file_text,
    _sanitized_installer_env,
    evaluate_version_spec,
    parse_version_tuple,
)


ALLOWED_NODE_PACKAGE_MANAGERS = ("bun", "pnpm", "yarn", "npm")
_SAFE_NODE_SPEC_RE = re.compile(r"^[0-9a-zA-Z.,<>=!~*\s^v-]+$")
_README_NODE_RE = re.compile(
    r"\bnode(?:\.js|js)?\s*(?:version\s+)?(>=|<=|>|<|==|\^)?\s*(v)?([0-9]+(?:\.[0-9]+){0,2})(\+|\.x)?(?:\s+or\s+(?:higher|later|newer|above))?",
    re.I,
)


def _extract_node_version_token(spec: str | None) -> str | None:
    if not spec:
        return None
    m = re.search(r"(\d+(?:\.\d+){0,2})", spec)
    return m.group(1) if m else None


def build_js_install_hint(
    *,
    node_ver: str | None,
    req_spec: str | None,
    ver_match: bool,
    pm: str,
    pm_ver: str | None,
    platform_name: str | None = None,
) -> str | None:
    """Return a safe, OS-appropriate suggestion when Node.js or the package manager is missing/mismatched."""
    plat = (platform_name or sys.platform).lower()
    ver_tok = _extract_node_version_token(req_spec)
    if not node_ver:
        if plat == "darwin":
            return f"brew install node@{ver_tok.split('.')[0]}" if ver_tok else "brew install node"
        if plat.startswith("win"):
            return "winget install -e --id OpenJS.NodeJS.LTS"
        return f"nvm install {ver_tok}" if ver_tok else "nvm install --lts"
    if not ver_match and req_spec:
        target = ver_tok or "--lts"
        return f"nvm install {target} && nvm use {target}"
    if not pm_ver:
        if pm == "bun":
            if plat.startswith("win"):
                return 'powershell -c "irm bun.sh/install.ps1 | iex"'
            return "curl -fsSL https://bun.sh/install | bash"
        if pm in {"pnpm", "yarn"}:
            return f"corepack enable && corepack prepare {pm}@latest --activate"
        return "npm install -g npm@latest"
    return None


def sanitize_node_spec(raw: str | None) -> str | None:
    """Normalise a Node.js version pin or range (e.g. ``v20.11.0``, ``>=18``, ``^20.0.0``, ``22``)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("\"'`").strip()
    if not text or len(text) > 48:
        return None
    low = text.lower()
    if low in {"none", "null", "any", "*", "lts", "lts/*", "node"}:
        return None
    text = re.sub(r"(?i)^node(?:js)?[-\s]+", "", text).strip()
    if not _SAFE_NODE_SPEC_RE.match(text):
        return None
    # Strip leading 'v' on tokens like v20.11.0 or >=v18
    text = re.sub(r"(^|[\s,<>=!~^])v(?=\d)", r"\1", text)
    # Handle caret syntax ^20.10.0 -> >=20.10.0,<21.0
    caret = re.match(r"^\^\s*([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?$", text)
    if caret:
        maj = int(caret.group(1))
        minor = caret.group(2)
        patch = caret.group(3)
        lo = f"{maj}.{minor or 0}" + (f".{patch}" if patch is not None else "")
        text = f">={lo},<{maj + 1}.0"
    # Handle .x wildcard like 20.x -> 20.*
    text = re.sub(r"\.x\b", ".*", text, flags=re.I)
    # Handle space-separated comparators like ">=18.0.0 <22.0.0"
    if "," not in text and re.search(r"\d\s+(?:<=|>=|<|>|==|!=)", text):
        text = re.sub(r"\s+(?=(?:<=|>=|<|>|==|!=))", ",", text)
    clauses = [c.strip() for c in text.split(",") if c.strip()]
    if not clauses:
        return None
    for clause in clauses:
        if not _CLAUSE_RE.match(clause):
            return None
    return ",".join(clauses)


def detect_node_requirement(
    workspace_dir: str,
    *,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
) -> dict | None:
    """Detect required Node.js version from .nvmrc, .node-version, package.json, .tool-versions, or README."""
    for fname in (".nvmrc", ".node-version"):
        raw = _read_repo_file_text(workspace_dir, fname, clone_blobs)
        if raw:
            for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                spec = sanitize_node_spec(line)
                if spec:
                    return {"spec": spec, "source": fname, "raw": line}
                break

    pkg_raw = _read_repo_file_text(workspace_dir, "package.json", clone_blobs)
    if pkg_raw:
        try:
            data = json.loads(pkg_raw)
        except ValueError:
            data = {}
        engines = data.get("engines") if isinstance(data, dict) else None
        if isinstance(engines, dict) and isinstance(engines.get("node"), str):
            raw_node = engines["node"].strip()
            spec = sanitize_node_spec(raw_node)
            if spec:
                return {"spec": spec, "source": "package.json", "raw": raw_node}

    tool_ver = _read_repo_file_text(workspace_dir, ".tool-versions", clone_blobs)
    if tool_ver:
        for line in tool_ver.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0].lower() in {"nodejs", "node"}:
                spec = sanitize_node_spec(parts[1])
                if spec:
                    return {"spec": spec, "source": ".tool-versions", "raw": line.strip()}

    if isinstance(readme_context, dict):
        corpus_parts = [str(readme_context.get("summary") or "")]
        for key in ("prerequisites", "architecture_notes", "setup_commands"):
            vals = readme_context.get(key)
            if isinstance(vals, list):
                corpus_parts.extend(str(v) for v in vals)
        corpus = "\n".join(corpus_parts)
        src_path = readme_context.get("source_path") or "README.md"
        for m in _README_NODE_RE.finditer(corpus):
            op = m.group(1) or ""
            v_prefix = m.group(2) or ""
            ver_num = m.group(3)
            suffix = m.group(4) or ""
            matched_text = m.group(0)
            # Avoid false positives on prose like "node 1" or "node 2" (cluster/graph nodes).
            major = int(ver_num.split(".")[0])
            explicit_node_js = "node.js" in matched_text.lower() or "nodejs" in matched_text.lower()
            has_ver_marker = bool(op or v_prefix or suffix or "." in ver_num or "higher" in matched_text.lower() or "later" in matched_text.lower())
            if major < 10 and not explicit_node_js:
                continue
            if not explicit_node_js and not has_ver_marker:
                continue
            if suffix == "+" or re.search(r"\bor\s+(?:higher|later|newer|above)\b", matched_text, re.I):
                candidate = f">={ver_num}"
            elif op:
                candidate = f"{op}{ver_num}{suffix}"
            else:
                candidate = f"{ver_num}{suffix}"
            spec = sanitize_node_spec(candidate)
            if spec:
                return {"spec": spec, "source": src_path, "raw": matched_text.strip()}
    return None


def detect_js_package_manager(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
) -> str:
    pkg_raw = _read_repo_file_text(workspace_dir, "package.json", clone_blobs)
    if pkg_raw:
        try:
            data = json.loads(pkg_raw)
        except ValueError:
            data = {}
        pm_field = data.get("packageManager") if isinstance(data, dict) else None
        if isinstance(pm_field, str) and pm_field.strip():
            cand = pm_field.split("@", 1)[0].strip().lower()
            if cand in ALLOWED_NODE_PACKAGE_MANAGERS:
                return cand

    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    for lockfile, pm in (
        ("bun.lock", "bun"),
        ("bun.lockb", "bun"),
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("package-lock.json", "npm"),
    ):
        if lockfile in manifest_paths or os.path.isfile(os.path.join(workspace_dir, lockfile)):
            return pm
    return "npm"


def ensure_js_env(
    workspace_dir: str,
    *,
    manifest: dict | None = None,
    clone_blobs: dict[str, bytes] | None = None,
    readme_context: dict | None = None,
) -> dict:
    """Probe Node.js and the repository's package manager (npm/pnpm/yarn/bun)."""
    ws = os.path.abspath(workspace_dir)
    manifest_paths = {f["path"] for f in (manifest or {}).get("files", [])}
    dep_files = [
        p for p in ("package.json",)
        if p in manifest_paths or os.path.isfile(os.path.join(ws, p))
    ]
    req = detect_node_requirement(ws, clone_blobs=clone_blobs, readme_context=readme_context)
    req_spec = req["spec"] if req else None
    req_source = req["source"] if req else None
    pm = detect_js_package_manager(ws, manifest=manifest, clone_blobs=clone_blobs)

    node_bin = shutil.which("node")
    node_ver = None
    if node_bin:
        ok, out = _probe_cmd([node_bin, "--version"])
        if ok and out:
            tup = parse_version_tuple(out)
            node_ver = f"{tup[0]}.{tup[1]}.{tup[2]}" if tup else out.lstrip("v")

    pm_bin = shutil.which(pm)
    pm_ver = None
    if pm_bin:
        ok, out = _probe_cmd([pm_bin, "--version"])
        if ok and out:
            tup = parse_version_tuple(out)
            pm_ver = f"{tup[0]}.{tup[1]}.{tup[2]}" if tup else out.strip()

    ver_match = evaluate_version_spec(node_ver, req_spec) if node_ver else (req_spec is None)
    checks = [
        {
            "id": "node",
            "label": "Node.js",
            "required": True,
            "ok": node_ver is not None and ver_match,
            "version": node_ver,
            "detail": (
                f"node v{node_ver}" + (f" (requires {req_spec})" if req_spec and not ver_match else "")
                if node_ver
                else "node not found on PATH"
            ),
        },
        {
            "id": pm,
            "label": pm,
            "required": True,
            "ok": pm_ver is not None,
            "version": pm_ver,
            "detail": f"{pm} {pm_ver}" if pm_ver else f"{pm} not found on PATH",
        },
    ]
    missing_tools = [c["label"] for c in checks if c["required"] and not c["ok"]]
    ready = all(c["ok"] for c in checks if c["required"])
    summary = (
        f"Node v{node_ver} · {pm} {pm_ver or ''}".strip()
        if node_ver
        else "Node.js not found"
    )
    warning = None
    if not node_ver:
        warning = "Node.js is not installed or not on PATH."
    elif not ver_match and req_spec:
        warning = f"Node v{node_ver} does not match required {req_spec} ({req_source or 'repo'})."
    elif not pm_ver:
        warning = f"Package manager '{pm}' not found on PATH."

    install_hint = build_js_install_hint(
        node_ver=node_ver,
        req_spec=req_spec,
        ver_match=ver_match,
        pm=pm,
        pm_ver=pm_ver,
    )

    return {
        "kind": "js_ts_jsx_tsx",
        "label": "Node.js / JS Toolchain",
        "ready": ready,
        "node_version": node_ver,
        "required_node": req_spec,
        "required_source": req_source,
        "version_match": ver_match,
        "package_manager": pm,
        "package_manager_version": pm_ver,
        "dep_files": dep_files,
        "summary": summary,
        "checks": checks,
        "missing_tools": missing_tools,
        "warning": warning,
        "install_hint": install_hint,
        "can_install_deps": bool(dep_files),
        "deps_installed": os.path.isdir(os.path.join(ws, "node_modules")),
    }


def install_js_deps(
    workspace_dir: str,
    *,
    package_manager: str | None = None,
    timeout_s: float = 300.0,
) -> dict:
    ws = os.path.abspath(workspace_dir)
    pm = package_manager or detect_js_package_manager(ws)
    pm_bin = shutil.which(pm) or shutil.which("npm")
    if not pm_bin:
        return {"ok": False, "code": "npm_missing", "error": f"{pm} not found on PATH"}
    argv = [pm_bin, "install", "--ignore-scripts"]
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
