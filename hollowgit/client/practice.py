"""Persist a generated practice file without changing the learner's project or progress."""

from __future__ import annotations

import os
import posixpath
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from hollowgit.core.practice import practice_path

from .session import (
    ClientError,
    _load_target_blobs,
    _open_local_aicore_service,
    _post_gzip_json,
    _safe_join,
    is_local_server_url,
)
from .storage import load_session_bundle


def _artifact_file(workspace: str, relative: str) -> Path:
    expected = Path(workspace).resolve().joinpath(*relative.split("/"))
    target = Path(_safe_join(workspace, relative))
    if target != expected or target.is_symlink():
        raise ClientError("E_PATH", "The practice destination must be inside the workspace without symlinks.")
    return target


def existing_practice(workspace: str, path: str, language: str) -> str | None:
    relative = practice_path(path, language)
    if relative:
        try:
            if _artifact_file(workspace, relative).is_file():
                return relative
        except ClientError:
            pass
    return None


@contextmanager
def _practice_lock(workspace: str, relative: str):
    # Keep the lock inode so concurrent Windows and POSIX processes agree on ownership.
    lock = _artifact_file(workspace, relative + ".lock")
    with lock.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _write_practice(target: Path, content: str) -> None:
    # Publish a complete file atomically and preserve anything already at that path.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=target.parent, delete=False,
    ) as temp:
        staged = Path(temp.name)
        try:
            temp.write(content)
            temp.close()
            try:
                if os.name == "nt":
                    os.rename(staged, target)  # Windows rename fails if the destination exists.
                else:
                    os.link(staged, target)
            except FileExistsError:
                if not target.is_file():
                    raise
        finally:
            temp.close()
            staged.unlink(missing_ok=True)


def create_session_practice(
    workspace: str,
    source: str,
    *,
    server_url: str | None = None,
    include_excerpts: bool = True,
    storage_dir: str | None = None,
) -> dict:
    session, plan, manifest = load_session_bundle(workspace)
    workspace = session["workspace_dir"]
    learner_file = _safe_join(workspace, source)
    entry = next((entry for entry in manifest["files"] if entry["path"] == source), {})
    language = entry.get("language", "")
    relative = practice_path(source, language)
    if not relative or entry.get("class") != "source":
        return {"ok": True, "skipped": True}
    target = _artifact_file(workspace, relative)
    if target.is_file():
        return {"ok": True, "path": relative, "created": False}
    ids = {task["id"] for task in plan["tasks"] if task["target"]["files"][0]["path"] == source}
    if not include_excerpts or not ids or not ids.issubset(session.get("completed_task_ids", [])):
        return {"ok": True, "skipped": True}

    target.parent.mkdir(parents=True, exist_ok=True)
    with _practice_lock(workspace, relative) as locked:
        if target.is_file():
            return {"ok": True, "path": relative, "created": False}
        if not locked or not Path(learner_file).is_file():
            return {"ok": True, "skipped": True}

        raw = _load_target_blobs(plan, session["clone_dir"], {source})[source]
        if not raw.strip():
            return {"ok": True, "skipped": True}
        source_import = posixpath.relpath(source, posixpath.dirname(relative))
        if target.suffix == ".html":
            source_import = quote(source_import, safe="/")
        payload = {
            "path": source,
            "language": language,
            "language_llm": session.get("language_llm") or "en",
            "source": raw.decode("utf-8", "replace"),
            "artifact_suffix": target.suffix,
            "source_import": source_import,
        }
        url = server_url if server_url is not None else session.get("server_url", "local")
        if is_local_server_url(url):
            service = _open_local_aicore_service(storage_dir=storage_dir or session.get("storage_dir"))
            try:
                status, result = service.create_practice(payload)
            finally:
                service.close()
            if status != 200:
                raise ClientError(result["error"], result["message"])
        else:
            result = _post_gzip_json(url.rstrip("/") + "/v1/practice", payload)
        content = result.get("content")
        if not isinstance(content, str) or not content.strip() or "\x00" in content:
            raise ClientError("E_PRACTICE", "Mentor Guide did not return a usable playground.")
        _write_practice(_artifact_file(workspace, relative), content)
        return {"ok": True, "path": relative, "created": True}
