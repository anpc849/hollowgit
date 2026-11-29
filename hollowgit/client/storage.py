"""Local client storage for no-checkout clones, plans, manifests, and learner progress."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

SESSION_DIR_NAME = ".hollowgit"


def default_storage_dir() -> str:
    env = os.environ.get("HOLLOWGIT_STORAGE_DIR")
    if env:
        return os.path.abspath(env)
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".hollowgit"))


def session_dir(workspace_dir: str) -> Path:
    return Path(os.path.abspath(workspace_dir)) / SESSION_DIR_NAME


def save_json(path: Path, data: dict) -> None:
    """Atomically write JSON using a unique temp file in the same directory (safe under concurrent writers)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_json_if_changed(path: Path, data: dict) -> bool:
    """Write JSON atomically ONLY if content differs from the existing file on disk (avoids redundant SSD writes)."""
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == rendered:
                return False
        except OSError:
            pass
    save_json(path, data)
    return True


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save_session_bundle(workspace_dir: str, session: dict, plan: dict, manifest: dict) -> None:
    sdir = session_dir(workspace_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    save_json_if_changed(sdir / "session.json", session)
    save_json_if_changed(sdir / "plan.json", plan)
    save_json_if_changed(sdir / "manifest.json", manifest)


def load_session_bundle(workspace_dir: str) -> tuple[dict, dict, dict]:
    sdir = session_dir(workspace_dir)
    if not (sdir / "session.json").exists():
        raise FileNotFoundError(f"No HollowGit session found in {workspace_dir}")
    return (
        load_json(sdir / "session.json"),
        load_json(sdir / "plan.json"),
        load_json(sdir / "manifest.json"),
    )


def save_session_state(workspace_dir: str, session: dict) -> bool:
    return save_json_if_changed(session_dir(workspace_dir) / "session.json", session)


def _safe_dir_segment(raw: str, fallback: str = "repo") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(raw or "")).strip(".")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def clone_target_dir(storage_dir: str, owner: str, name: str, suffix: str = "head") -> str:
    safe_owner = _safe_dir_segment(owner, "owner")
    safe_name = _safe_dir_segment(name, "repo")
    safe_suffix = _safe_dir_segment(suffix, "head")
    return os.path.join(os.path.abspath(storage_dir), "repos", safe_owner, safe_name, safe_suffix)
