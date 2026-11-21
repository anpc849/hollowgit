"""End-to-end HollowGit client session: clone, plan via HTTP, materialise, check, relock, milestones."""

from __future__ import annotations

import gzip
import json
import os
import posixpath
import urllib.error
import urllib.request
from datetime import datetime, timezone

from hollowgit.core import gitio, venv_mgr
from hollowgit.core.manifest import build_manifest, build_teaching_excerpts, find_readme_path, sha256_hex
from hollowgit.core.milestones import run_milestone
from hollowgit.core.plan import hydrate_plan_from_clone
from hollowgit.core.sample import build_sample_repo
from hollowgit.core.validate import run_checks, validate_plan

from .storage import (
    clone_target_dir,
    default_storage_dir,
    load_session_bundle,
    save_session_bundle,
    save_session_state,
)
from .url_check import resolve_source


class ClientError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _safe_join(workspace: str, rel_path: str) -> str:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path or "\0" in rel_path:
        raise ClientError("E_PATH", f"unsafe relative path {rel_path!r}")
    norm = posixpath.normpath(rel_path)
    if norm in {".", ".."} or norm.startswith("../"):
        raise ClientError("E_PATH", f"path escapes workspace: {rel_path!r}")
    full = os.path.realpath(os.path.join(workspace, *norm.split("/")))
    root = os.path.realpath(workspace)
    if full != root and not full.startswith(root + os.sep):
        raise ClientError("E_PATH", f"path escapes workspace: {rel_path!r}")
    return full


def upload_plan_request(
    server_url: str,
    manifest: dict,
    *,
    excerpts: dict[str, str] | None = None,
    options: dict | None = None,
    timeout_s: float = 130.0,
) -> dict:
    """Send gzipped POST /v1/plans to the aicore server."""
    url = server_url.rstrip("/") + "/v1/plans"
    body_obj: dict = {"manifest": manifest, "options": options or {}}
    if excerpts:
        body_obj["excerpts"] = excerpts
    raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw)
    req = urllib.request.Request(
        url,
        data=compressed,
        headers={
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as err:
        raw_err = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw_err)
        except ValueError:
            parsed = {"error": f"HTTP_{err.code}", "message": raw_err}
        raise ClientError(
            parsed.get("error", f"HTTP_{err.code}"),
            parsed.get("message", f"server returned HTTP {err.code}"),
            parsed,
        ) from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise ClientError("E_SERVER_UNREACHABLE", f"Cannot reach aicore server at {url}: {err}") from err


def materialize_provisioning(workspace_dir: str, plan: dict, clone_dir: str) -> list[dict]:
    """Copy non-authorable files from local clone into learner workspace with hash verification."""
    obj_fmt = gitio.object_format(clone_dir)
    written: list[dict] = []
    for entry in plan.get("provisioning", []):
        path = entry["path"]
        mode = entry.get("mode", "100644")
        if mode in {"120000", "160000"}:
            continue
        blob_oid = entry["blob_oid"]
        expected_sha = entry["sha256"]
        raw = gitio.blob(clone_dir, blob_oid)
        if sha256_hex(raw) != expected_sha:
            raise ClientError("E_HASH", f"provisioning sha256 mismatch for {path}")
        if gitio.git_blob_oid(raw, obj_fmt) != blob_oid:
            raise ClientError("E_HASH", f"provisioning blob_oid mismatch for {path}")
        dest = _safe_join(workspace_dir, path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(raw)
        if mode == "100755":
            try:
                os.chmod(dest, 0o755)
            except OSError:
                pass
        written.append({
            "path": path,
            "reason": entry.get("reason", "unknown"),
            "sha256": expected_sha,
            "not_retyped": True,
        })
    return written


def _load_target_blobs(plan: dict, clone_dir: str, target_paths: set[str] | None = None) -> dict[str, bytes]:
    """Fetch and verify original blobs directly from the local clone (spec 5.4)."""
    obj_fmt = gitio.object_format(clone_dir)
    blobs: dict[str, bytes] = {}
    for task in plan.get("tasks", []):
        for tf in task["target"]["files"]:
            path = tf["path"]
            if target_paths is not None and path not in target_paths:
                continue
            if path in blobs:
                continue
            ref = tf["source_ref"]
            raw = gitio.blob(clone_dir, ref["blob_oid"])
            if sha256_hex(raw) != tf["file_sha256"]:
                raise ClientError("E_HASH", f"original content sha256 mismatch for {path}")
            if gitio.git_blob_oid(raw, obj_fmt) != ref["blob_oid"]:
                raise ClientError("E_HASH", f"original content blob_oid mismatch for {path}")
            blobs[path] = raw
    return blobs


def init_session(
    source: str,
    workspace_dir: str,
    server_url: str,
    *,
    storage_dir: str | None = None,
    allow_local: bool = True,
    include_excerpts: bool = True,
    teaching_mode: str = "auto",
    language_llm: str = "en",
    enable_milestones: bool = True,
    materialize_now: bool = True,
    setup_venv: bool = True,
) -> dict:
    """Clone -> extract manifest -> request plan from server -> verify -> prepare learner workspace."""
    storage = storage_dir or default_storage_dir()
    spec = resolve_source(source, allow_local=allow_local)

    clone_source_url = spec.clone_url
    if spec.kind == "sample":
        sample_root = os.path.join(storage, "samples")
        clone_source_url = build_sample_repo(sample_root, spec.sample_variant or "good")

    staging_clone = clone_target_dir(storage, spec.owner, spec.name, "staging")
    clone_res = gitio.clone_no_checkout(
        clone_source_url, staging_clone, try_partial_filter=(spec.kind == "github"),
    )
    final_clone = clone_target_dir(storage, spec.owner, spec.name, clone_res.head_sha)
    if os.path.abspath(staging_clone) != os.path.abspath(final_clone):
        if os.path.exists(final_clone):
            import shutil
            shutil.rmtree(final_clone)
        os.makedirs(os.path.dirname(final_clone), exist_ok=True)
        os.replace(staging_clone, final_clone)

    extraction = build_manifest(
        final_clone,
        repo_meta=spec.repo_meta(),
        clone_info={"mode": clone_res.mode, "filter_used": clone_res.filter_used},
    )
    excerpts = build_teaching_excerpts(extraction) if include_excerpts else None
    response = upload_plan_request(
        server_url,
        extraction.manifest,
        excerpts=excerpts,
        options={
            "teaching_mode": teaching_mode,
            "language_llm": language_llm,
            "enable_milestones": enable_milestones,
        },
    )
    plan = response["plan"]

    # Defence in depth: hydrate & verify plan against our own local git clone.
    blobs = hydrate_plan_from_clone(plan, final_clone, extraction.manifest)
    issues = validate_plan(plan, extraction.manifest, blobs=blobs)
    if issues:
        raise ClientError(
            issues[0].code,
            f"local plan validation failed: {issues[0].message}",
            {"issues": [i.as_dict() for i in issues]},
        )

    workspace_abs = os.path.abspath(workspace_dir)
    os.makedirs(workspace_abs, exist_ok=True)
    provisioned = materialize_provisioning(workspace_abs, plan, final_clone) if materialize_now else []
    py_req = venv_mgr.detect_python_requirement(
        workspace_abs,
        clone_blobs=extraction.blobs,
        readme_context=plan.get("readme_context"),
    )
    repo_env = (
        venv_mgr.ensure_repo_venv(
            workspace_abs,
            manifest=extraction.manifest,
            required_python=py_req["spec"] if py_req else None,
            required_source=py_req["source"] if py_req else None,
        )
        if setup_venv
        else {
            "kind": "none",
            "ready": False,
            "path": None,
            "python_bin": None,
            "python_version": None,
            "required_python": py_req["spec"] if py_req else None,
            "required_source": py_req["source"] if py_req else None,
            "version_match": True,
            "creator": None,
            "dep_files": venv_mgr.detect_dependency_files(workspace_abs, extraction.manifest),
            "deps_installed": False,
        }
    )
    venv_mgr.ensure_workspace_vscode_settings(workspace_abs, repo_env)

    session = {
        "version": "1",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": spec.raw,
        "source_kind": spec.kind,
        "server_url": server_url,
        "clone_dir": final_clone,
        "workspace_dir": workspace_abs,
        "plan_id": plan["plan_id"],
        "language_llm": plan.get("teaching_language", language_llm),
        "cached_from_server": bool(response.get("cached", False)),
        "verification": response.get("verification", {}),
        "llm_stats": response.get("llm_stats", {}),
        "repo_env": repo_env,
        "completed_task_ids": [],
        "code_passed_task_ids": [],
        "regressed_task_ids": [],
        "milestone_results": {},
        "last_checks": {},
        "provisioned_count": len(provisioned),
    }
    save_session_bundle(workspace_abs, session, plan, extraction.manifest)
    return get_roadmap_state(workspace_abs)


def _compute_task_statuses(session: dict, plan: dict) -> list[dict]:
    completed = set(session.get("completed_task_ids", []))
    code_passed = set(session.get("code_passed_task_ids", []))
    regressed = set(session.get("regressed_task_ids", []))
    out = []
    for task in plan.get("tasks", []):
        tid = task["id"]
        deps = task.get("depends_on", [])
        deps_ok = all(d in completed for d in deps)
        if tid in completed:
            status = "passed"
        elif tid in regressed:
            status = "regressed"
        elif deps_ok and task["pass"]["tier"] == "milestone" and tid in code_passed:
            status = "milestone_pending"
        elif deps_ok:
            status = "unlocked"
        else:
            status = "locked"
        tf = task["target"]["files"][0]
        out.append({
            "id": tid,
            "order": task["order"],
            "title": task["title"],
            "kind": task["kind"],
            "phase": task["phase"],
            "path": tf["path"],
            "mode": tf["mode"],
            "start_line": tf["source_ref"]["start_line"],
            "end_line": tf["source_ref"]["end_line"],
            "tier": task["pass"]["tier"],
            "milestone_id": task["pass"].get("milestone_id"),
            "depends_on": deps,
            "unlocks": task.get("unlocks", []),
            "status": status,
            "has_directives": any(c["type"] == "directive_match" for c in task["pass"]["checks"]),
            "confidence": task.get("confidence", {}),
        })
    return out


def _maybe_graduate_session(ws: str, session: dict, plan: dict) -> bool:
    """Auto-graduate a session into Free-Edit Mode once all tasks are completed.

    Does not re-graduate if the user explicitly switched back to strict mode
    (``graduation_override == "strict"``) until they complete the repo again.
    """
    all_ids = {t["id"] for t in plan.get("tasks", [])}
    completed = set(session.get("completed_task_ids", []))
    if all_ids and all_ids.issubset(completed):
        if not session.get("graduated") and session.get("graduation_override") != "strict":
            session["graduated"] = True
            session["graduated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            session.pop("graduation_override", None)
            save_session_state(ws, session)
            venv_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
            return True
    return bool(session.get("graduated", False))


def get_roadmap_state(workspace_dir: str) -> dict:
    session, plan, _manifest = load_session_bundle(workspace_dir)
    _maybe_graduate_session(session["workspace_dir"], session, plan)
    tasks = _compute_task_statuses(session, plan)
    active = next(
        (t["id"] for t in tasks if t["status"] in {"regressed", "milestone_pending", "unlocked"}),
        tasks[-1]["id"] if tasks else None,
    )
    passed_count = sum(1 for t in tasks if t["status"] == "passed")
    graduated = bool(session.get("graduated", False))
    complete = (passed_count == len(tasks) and len(tasks) > 0) or graduated
    return {
        "session": {
            "workspace_dir": session["workspace_dir"],
            "source": session["source"],
            "server_url": session["server_url"],
            "plan_id": session["plan_id"],
            "language_llm": session.get("language_llm", plan.get("teaching_language", "en")),
            "graduated": graduated,
            "graduated_at": session.get("graduated_at"),
            "cached_from_server": session.get("cached_from_server", False),
            "verification": session.get("verification", {}),
            "llm_stats": session.get("llm_stats", {}),
            "repo_env": session.get("repo_env", {}),
            "provisioned_count": session.get("provisioned_count", 0),
        },
        "repo": plan["repo"],
        "history_trust": plan.get("history_trust", "unverified"),
        "teaching_status": plan.get("teaching_status", "deterministic"),
        "teaching_language": plan.get("teaching_language", session.get("language_llm", "en")),
        "readme_context": plan.get("readme_context"),
        "phases": plan["phases"],
        "tasks": tasks,
        "milestones": plan.get("milestones", []),
        "provisioning": plan.get("provisioning", []),
        "warnings": plan.get("warnings", []),
        "stats": plan.get("stats", {}),
        "progress": {
            "passed": passed_count,
            "total": len(tasks),
            "percent": round(100 * passed_count / len(tasks), 1) if tasks else 100.0,
            "active_task_id": active,
            "complete": complete,
            "graduated": graduated,
        },
        "milestone_results": session.get("milestone_results", {}),
    }


def get_task_detail(workspace_dir: str, task_id: str | None = None) -> dict:
    session, plan, manifest = load_session_bundle(workspace_dir)
    statuses = _compute_task_statuses(session, plan)
    status_by_id = {t["id"]: t["status"] for t in statuses}
    if task_id is None:
        task_id = next(
            (t["id"] for t in statuses if t["status"] in {"regressed", "milestone_pending", "unlocked"}),
            statuses[0]["id"] if statuses else None,
        )
    task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
    if task is None:
        raise ClientError("E_NOT_FOUND", f"task {task_id} not found")

    tf = task["target"]["files"][0]
    path = tf["path"]
    blobs = _load_target_blobs(plan, session["clone_dir"], {path})
    raw = blobs[path]
    ref = tf["source_ref"]
    target_slice = raw[ref["start_byte"]:ref["end_byte"]].decode("utf-8", "replace")
    expected_prefix = raw[:ref["end_byte"]].decode("utf-8", "replace")

    learner_path = _safe_join(session["workspace_dir"], path)
    learner_exists = os.path.exists(learner_path)
    learner_code = ""
    if learner_exists:
        with open(learner_path, "rb") as handle:
            learner_code = handle.read().decode("utf-8", "replace")

    directive_check = next((c for c in task["pass"]["checks"] if c["type"] == "directive_match"), None)
    milestone = None
    mid = task["pass"].get("milestone_id")
    if mid:
        milestone = next((m for m in plan.get("milestones", []) if m["id"] == mid), None)

    file_entry = next((f for f in manifest["files"] if f["path"] == path), {})
    return {
        "task": task,
        "status": status_by_id.get(task["id"], "locked"),
        "language": file_entry.get("language", "text"),
        "target_code": target_slice,
        "expected_prefix": expected_prefix,
        "learner_exists": learner_exists,
        "learner_code": learner_code,
        "directives": (directive_check or {}).get("expected", []),
        "milestone": milestone,
        "milestone_result": session.get("milestone_results", {}).get(mid) if mid else None,
        "last_checks": session.get("last_checks", {}).get(task["id"], []),
    }


def _downstream_dependents(plan: dict, seed_ids: set[str]) -> set[str]:
    by_id = {t["id"]: t for t in plan["tasks"]}
    visited: set[str] = set()
    stack = list(seed_ids)
    while stack:
        current = stack.pop()
        for unlocked in by_id.get(current, {}).get("unlocks", []):
            if unlocked not in visited:
                visited.add(unlocked)
                stack.append(unlocked)
    return visited


def save_and_check_file(
    workspace_dir: str,
    rel_path: str,
    *,
    content: str | None = None,
    task_id: str | None = None,
) -> dict:
    """Optionally save content to learner workspace, then check active task and revalidate completed tasks."""
    session, plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    if content is not None:
        dest = _safe_join(ws, rel_path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as handle:
            handle.write(content.encode("utf-8"))

    # Graduated / Free-Edit Mode: once the repo is 100% complete, learner customizations
    # never regress completed tasks or re-lock the roadmap.
    if session.get("graduated"):
        return {
            "ok": True,
            "graduated": True,
            "path": rel_path,
            "task_passed": False,
            "milestone_ready": False,
            "deps_satisfied": True,
            "error": "",
            "message": "Repo graduated (Free-Edit Mode): custom edits keep 100% completion.",
            "checks": [],
            "regressed": [],
            "relocked": [],
            "roadmap": get_roadmap_state(ws),
        }

    tasks_for_path = [
        t for t in plan["tasks"]
        if any(tf["path"] == rel_path for tf in t["target"]["files"])
    ]
    if not tasks_for_path:
        return {
            "ok": True,
            "path": rel_path,
            "message": "file is not an authorable task target",
            "regressed": [],
            "relocked": [],
            "checks": [],
            "roadmap": get_roadmap_state(ws),
        }

    blobs = _load_target_blobs(plan, session["clone_dir"], {rel_path})
    completed = set(session.get("completed_task_ids", []))
    code_passed = set(session.get("code_passed_task_ids", []))
    regressed = set(session.get("regressed_task_ids", []))

    # 1. Revalidate completed tasks for this file (spec 1.3 #10).
    # For multi-slice files, a non-final completed slice stays valid as long as the
    # leading AST/text prefix of the learner's file still matches that slice — so
    # appending lines for a later slice below never falsely regresses earlier slices.
    max_order_for_file = max(t["order"] for t in tasks_for_path)
    newly_regressed: set[str] = set()
    completed_for_file = [t for t in tasks_for_path if t["id"] in completed]
    for ct in completed_for_file:
        has_later = ct["order"] < max_order_for_file
        res = run_checks(ct, ws, blobs, manifest, skip_exec=True, allow_prefix_suffix=has_later)
        session["last_checks"][ct["id"]] = res
        if not all(r["ok"] for r in res):
            newly_regressed.add(ct["id"])

    relocked: set[str] = set()
    if newly_regressed:
        downstream = _downstream_dependents(plan, newly_regressed)
        relocked = downstream & (completed | code_passed)
        completed -= newly_regressed | downstream
        code_passed -= newly_regressed | downstream
        regressed |= newly_regressed

    # 2. Pick target task to evaluate now.
    statuses = {t["id"]: t["status"] for t in _compute_task_statuses({
        **session,
        "completed_task_ids": sorted(completed),
        "code_passed_task_ids": sorted(code_passed),
        "regressed_task_ids": sorted(regressed),
    }, plan)}

    target_task = None
    if task_id is not None:
        target_task = next((t for t in tasks_for_path if t["id"] == task_id), None)
    if target_task is None:
        target_task = next(
            (t for t in tasks_for_path if statuses.get(t["id"]) in {"regressed", "milestone_pending", "unlocked"}),
            tasks_for_path[-1],
        )

    deps_satisfied = all(d in completed for d in target_task["depends_on"])
    target_has_later = target_task["order"] < max_order_for_file
    checks = run_checks(
        target_task, ws, blobs, manifest, skip_exec=True, allow_prefix_suffix=target_has_later,
    )
    session["last_checks"][target_task["id"]] = checks
    all_code_ok = all(r["ok"] for r in checks)

    task_passed = False
    milestone_ready = False
    error_msg = ""
    if not deps_satisfied:
        error_msg = "Task is locked until all dependencies pass."
    elif all_code_ok:
        regressed.discard(target_task["id"])
        code_passed.add(target_task["id"])
        if target_task["pass"]["tier"] == "milestone":
            milestone_ready = True
        else:
            completed.add(target_task["id"])
            task_passed = True

    session["completed_task_ids"] = sorted(completed)
    session["code_passed_task_ids"] = sorted(code_passed)
    session["regressed_task_ids"] = sorted(regressed)
    all_ids = {t["id"] for t in plan.get("tasks", [])}
    if all_ids and all_ids.issubset(completed) and session.get("graduation_override") != "strict":
        session["graduated"] = True
        session.setdefault("graduated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        venv_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
    save_session_state(ws, session)

    return {
        "ok": all_code_ok and deps_satisfied,
        "task_id": target_task["id"],
        "path": rel_path,
        "task_passed": task_passed,
        "milestone_ready": milestone_ready,
        "deps_satisfied": deps_satisfied,
        "error": error_msg,
        "checks": checks,
        "regressed": sorted(newly_regressed),
        "relocked": sorted(relocked),
        "roadmap": get_roadmap_state(ws),
    }


def run_session_milestone(
    workspace_dir: str,
    task_id: str,
    *,
    consent: bool,
    workspace_trust: bool,
    timeout_s: float | None = None,
) -> dict:
    """Verify code checks pass, then run consent-gated milestone in learner workspace."""
    session, plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    task = next((t for t in plan["tasks"] if t["id"] == task_id), None)
    if task is None:
        raise ClientError("E_NOT_FOUND", f"task {task_id} not found")
    if task["pass"]["tier"] != "milestone":
        raise ClientError("E_MILESTONE", f"task {task_id} is not a milestone task")

    completed = set(session.get("completed_task_ids", []))
    if not all(d in completed for d in task["depends_on"]):
        raise ClientError("E_LOCKED", "milestone task dependencies are not complete")

    # Never execute milestone tests before code-match checks pass!
    path = task["target"]["files"][0]["path"]
    blobs = _load_target_blobs(plan, session["clone_dir"], {path})
    code_checks = run_checks(task, ws, blobs, manifest, skip_exec=True)
    session["last_checks"][task_id] = code_checks
    if not all(r["ok"] for r in code_checks):
        save_session_state(ws, session)
        return {
            "ok": False,
            "code": "code_check_failed",
            "error": "Code checks must pass before running milestone tests.",
            "checks": code_checks,
            "roadmap": get_roadmap_state(ws),
        }

    mid = task["pass"]["milestone_id"]
    milestone = next((m for m in plan.get("milestones", []) if m["id"] == mid), None)
    if milestone is None:
        raise ClientError("E_MILESTONE", f"milestone {mid} not found in plan")

    repo_venv = (session.get("repo_env") or {}).get("path")
    if not repo_venv and venv_mgr.venv_python(ws):
        repo_venv = venv_mgr.venv_dir(ws)

    exec_res = run_milestone(
        milestone,
        ws,
        consent=consent,
        workspace_trust=workspace_trust,
        location="client",
        timeout_s=timeout_s,
        venv_dir=repo_venv,
    )
    res_dict = exec_res.as_dict()
    session.setdefault("milestone_results", {})[mid] = res_dict
    if exec_res.ok:
        completed.add(task_id)
        code_passed = set(session.get("code_passed_task_ids", []))
        code_passed.add(task_id)
        regressed = set(session.get("regressed_task_ids", []))
        regressed.discard(task_id)
        session["completed_task_ids"] = sorted(completed)
        session["code_passed_task_ids"] = sorted(code_passed)
        session["regressed_task_ids"] = sorted(regressed)
        all_ids = {t["id"] for t in plan.get("tasks", [])}
        if all_ids and all_ids.issubset(completed) and session.get("graduation_override") != "strict":
            session["graduated"] = True
            session.setdefault("graduated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            venv_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
    save_session_state(ws, session)
    return {
        "ok": exec_res.ok,
        "code": exec_res.code,
        "result": res_dict,
        "checks": code_checks,
        "roadmap": get_roadmap_state(ws),
    }


def refresh_session_language(
    workspace_dir: str,
    language_llm: str,
    *,
    server_url: str | None = None,
    include_excerpts: bool = True,
    force_refresh: bool = False,
) -> dict:
    """Re-fetch teaching prose for the current session in another language while preserving progress."""
    session, old_plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    target_server = server_url or session["server_url"]

    excerpts: dict[str, str] | None = None
    if include_excerpts:
        blobs = _load_target_blobs(old_plan, session["clone_dir"])
        excerpts = {}
        used = 0
        # Always include root README first so LLM keeps full project context on language switch.
        readme_path = find_readme_path(f["path"] for f in manifest.get("files", []))
        if readme_path:
            readme_entry = next((f for f in manifest.get("files", []) if f["path"] == readme_path), None)
            if readme_entry and readme_entry.get("blob_oid"):
                try:
                    raw_readme = gitio.blob(session["clone_dir"], readme_entry["blob_oid"])[:12_000]
                    excerpts[readme_path] = raw_readme.decode("utf-8", "replace")
                    used += len(raw_readme)
                except OSError:
                    pass
        for rel_path in sorted(blobs):
            if rel_path in excerpts:
                continue
            snippet = blobs[rel_path][:32_000]
            if used + len(snippet) > 240_000:
                remaining = 240_000 - used
                if remaining < 256:
                    break
                snippet = snippet[:remaining]
            excerpts[rel_path] = snippet.decode("utf-8", "replace")
            used += len(snippet)

    response = upload_plan_request(
        target_server,
        manifest,
        excerpts=excerpts,
        options={
            "teaching_mode": "auto",
            "language_llm": language_llm,
            "enable_milestones": True,
            "force_refresh": force_refresh,
        },
    )
    new_plan = response["plan"]
    hydrated_blobs = hydrate_plan_from_clone(new_plan, session["clone_dir"], manifest)
    issues = validate_plan(new_plan, manifest, blobs=hydrated_blobs)
    if issues:
        raise ClientError(
            issues[0].code,
            f"local plan validation failed: {issues[0].message}",
            {"issues": [i.as_dict() for i in issues]},
        )

    session["server_url"] = target_server
    session["plan_id"] = new_plan["plan_id"]
    session["language_llm"] = new_plan.get("teaching_language", language_llm)
    session["cached_from_server"] = bool(response.get("cached", False))
    session["verification"] = response.get("verification", session.get("verification", {}))
    session["llm_stats"] = response.get("llm_stats", {})
    save_session_bundle(ws, session, new_plan, manifest)
    return get_roadmap_state(ws)


def _load_config_blobs_from_clone(clone_dir: str, manifest: dict) -> dict[str, bytes]:
    config_names = {".python-version", "pyproject.toml", "setup.cfg", "runtime.txt", ".tool-versions"}
    out: dict[str, bytes] = {}
    for entry in manifest.get("files", []):
        path = entry.get("path")
        oid = entry.get("blob_oid")
        if path in config_names and oid:
            try:
                out[path] = gitio.blob(clone_dir, oid)
            except (OSError, RuntimeError):
                pass
    return out


def set_session_mode(workspace_dir: str, mode: str) -> dict:
    """Switch a workspace between 'free-edit', 'strict' (AST checking), or 'reset' (practice again)."""
    session, _plan, _manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    if mode == "free-edit":
        session["graduated"] = True
        session.setdefault("graduated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        session.pop("graduation_override", None)
    elif mode == "strict":
        session["graduated"] = False
        session["graduation_override"] = "strict"
    elif mode == "reset":
        session["graduated"] = False
        session.pop("graduated_at", None)
        session.pop("graduation_override", None)
        session["completed_task_ids"] = []
        session["code_passed_task_ids"] = []
        session["regressed_task_ids"] = []
        session["milestone_results"] = {}
        session["last_checks"] = {}
    else:
        raise ClientError("E_MODE", f"unknown session mode {mode!r}; expected free-edit, strict, or reset")

    save_session_state(ws, session)
    venv_mgr.ensure_workspace_vscode_settings(
        ws, session.get("repo_env"), graduated=bool(session.get("graduated")),
    )
    return {"ok": True, "mode": mode, "roadmap": get_roadmap_state(ws)}


def setup_session_env(
    workspace_dir: str,
    *,
    python_version: str | None = None,
    recreate: bool = False,
) -> dict:
    """Create, verify, or recreate the isolated per-repo virtualenv inside the learner workspace."""
    session, plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    req_spec: str | None = None
    req_source: str | None = None
    if python_version and python_version.strip().lower() != "auto":
        req_spec = python_version.strip()
        req_source = "user"
    else:
        clone_blobs = _load_config_blobs_from_clone(session["clone_dir"], manifest)
        py_req = venv_mgr.detect_python_requirement(
            ws,
            clone_blobs=clone_blobs,
            readme_context=plan.get("readme_context"),
        )
        if py_req:
            req_spec = py_req["spec"]
            req_source = py_req["source"]

    info = venv_mgr.ensure_repo_venv(
        ws,
        manifest=manifest,
        force_python=True,
        required_python=req_spec,
        required_source=req_source,
        recreate=recreate,
    )
    venv_mgr.ensure_workspace_vscode_settings(ws, info)
    session["repo_env"] = info
    save_session_state(ws, session)
    return {"ok": bool(info.get("ready")), "repo_env": info, "roadmap": get_roadmap_state(ws)}


def install_session_deps(
    workspace_dir: str,
    *,
    consent: bool,
    workspace_trust: bool,
    timeout_s: float = 300.0,
) -> dict:
    """Consent-gated install of repo dependencies strictly inside the isolated per-repo venv."""
    session, _plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    res = venv_mgr.install_repo_deps(
        ws, consent=consent, workspace_trust=workspace_trust, timeout_s=timeout_s,
    )
    if res.get("ok") and res.get("code") == "installed":
        env_info = session.get("repo_env") or venv_mgr.ensure_repo_venv(ws, manifest=manifest)
        env_info["deps_installed"] = True
        session["repo_env"] = env_info
        save_session_state(ws, session)
    res["roadmap"] = get_roadmap_state(ws)
    return res
