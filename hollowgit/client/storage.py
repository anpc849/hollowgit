"""Local client storage for no-checkout clones, plans, manifests, and learner progress."""

from __future__ import annotations

import json
import os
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
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save_session_bundle(workspace_dir: str, session: dict, plan: dict, manifest: dict) -> None:
    sdir = session_dir(workspace_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    save_json(sdir / "session.json", session)
    save_json(sdir / "plan.json", plan)
    save_json(sdir / "manifest.json", manifest)


def load_session_bundle(workspace_dir: str) -> tuple[dict, dict, dict]:
    sdir = session_dir(workspace_dir)
    if not (sdir / "session.json").exists():
        raise FileNotFoundError(f"No HollowGit session found in {workspace_dir}")
    return (
        load_json(sdir / "session.json"),
        load_json(sdir / "plan.json"),
        load_json(sdir / "manifest.json"),
    )


def save_session_state(workspace_dir: str, session: dict) -> None:
    save_json(session_dir(workspace_dir) / "session.json", session)


def clone_target_dir(storage_dir: str, owner: str, name: str, suffix: str = "head") -> str:
    safe_owner = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in owner)
    safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
    return os.path.join(os.path.abspath(storage_dir), "repos", safe_owner, safe_name, suffix)
