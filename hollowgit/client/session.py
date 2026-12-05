"""End-to-end HollowGit client session: clone, plan via HTTP, materialise, check, relock, milestones."""

from __future__ import annotations

import gzip
import json
import os
import posixpath
import secrets
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timezone

from hollowgit.core import env as env_mgr
from hollowgit.core import gitio
from hollowgit.core.hydrate import hydrate_plan_from_clone
from hollowgit.core.manifest import build_manifest, build_teaching_excerpts, find_readme_path, sha256_hex
from hollowgit.core.milestones import run_milestone
from hollowgit.core.practice import PRACTICE_FORMATS
from hollowgit.core.sample import build_sample_repo
from hollowgit.core.validate import run_checks, validate_plan
from hollowgit.server.cli_llm import TEACHING_BATCH_SIZE
from hollowgit.server.llm_teaching import has_mentor_guide

from .storage import (
    clone_target_dir,
    default_storage_dir,
    load_session_bundle,
    save_json_if_changed,
    save_session_bundle,
    save_session_state,
    session_dir,
)
from .url_check import resolve_source, validate_http_url

PREGEN_WINDOW = TEACHING_BATCH_SIZE
PREFETCH_THRESHOLD = 4
MAX_HTTP_RESPONSE_BYTES = 64 * 1024 * 1024  # 64 MB
PROGRESS_PREFIX = "HOLLOWGIT_PROGRESS:"


def _notify_progress(
    on_progress,
    *,
    stage: str,
    step: int,
    total_steps: int,
    percent: int,
    label: str,
    detail: str = "",
    meta: dict | None = None,
) -> None:
    if on_progress is None:
        return
    payload: dict = {
        "stage": stage,
        "step": step,
        "total_steps": total_steps,
        "percent": max(0, min(100, int(percent))),
        "label": label,
        "detail": detail,
    }
    if meta:
        payload["meta"] = meta
    try:
        on_progress(payload)
    except Exception:
        pass


def is_local_server_url(server_url: str | None) -> bool:
    """Return True when HollowGit should run the planning engine directly in-process (zero-server)."""
    if server_url is None:
        return True
    cleaned = str(server_url).strip().lower()
    return cleaned in {"", "local", "direct", "in-process"}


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
    try:
        inside = os.path.commonpath([os.path.normcase(root), os.path.normcase(full)]) == os.path.normcase(root)
    except ValueError:
        inside = False
    if not inside:
        raise ClientError("E_PATH", f"path escapes workspace: {rel_path!r}")
    return full


def _post_gzip_json(url: str, body_obj: dict, *, timeout_s: float | None = None) -> dict:
    try:
        safe_url = validate_http_url(url, label="aicore server URL")
    except ValueError as err:
        raise ClientError("E_BAD_URL", str(err)) from err
    raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw)
    req = urllib.request.Request(
        safe_url,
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
            resp_raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(resp_raw) > MAX_HTTP_RESPONSE_BYTES:
                raise ClientError("E_TOO_LARGE", "server response exceeded 64 MB limit")
            return json.loads(resp_raw.decode("utf-8", "replace"))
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


def upload_plan_request(
    server_url: str,
    manifest: dict,
    *,
    excerpts: dict[str, str] | None = None,
    options: dict | None = None,
    timeout_s: float | None = None,
) -> dict:
    """Send gzipped POST /v1/plans to the aicore server."""
    url = server_url.rstrip("/") + "/v1/plans"
    body_obj: dict = {"manifest": manifest, "options": options or {}}
    if excerpts:
        body_obj["excerpts"] = excerpts
    return _post_gzip_json(url, body_obj, timeout_s=timeout_s)


def upload_enrich_batch_request(
    server_url: str,
    payload: dict,
    *,
    timeout_s: float | None = None,
) -> dict:
    """Send gzipped POST /v1/plans/enrich-batch to the aicore server."""
    url = server_url.rstrip("/") + "/v1/plans/enrich-batch"
    return _post_gzip_json(url, payload, timeout_s=timeout_s)


def _open_local_aicore_service(storage_dir: str | None = None, *, llm_config=None):
    """Instantiate an in-process ``AicoreService`` backed by a local SQLite cache."""
    from hollowgit.server.app import AicoreService, ServerConfig
    from hollowgit.server.llm_teaching import resolve_llm_config_from_env

    storage = storage_dir or default_storage_dir()
    cache_path = os.path.join(storage, "local-cache.sqlite3")
    resolved_llm = llm_config if llm_config is not None else resolve_llm_config_from_env()
    cfg = ServerConfig(
        cache_path=cache_path,
        verify_github=False,
        llm_config=resolved_llm,
    )
    return AicoreService(cfg)


def _request_plan(
    server_url: str | None,
    manifest: dict,
    *,
    load_excerpts=None,
    options: dict | None = None,
    storage_dir: str | None = None,
    llm_config=None,
    on_progress=None,
) -> dict:
    """Request a plan via direct local in-process planning or remote HTTP server."""
    if is_local_server_url(server_url):
        service = _open_local_aicore_service(storage_dir=storage_dir, llm_config=llm_config)
        try:
            body_obj: dict = {"manifest": manifest, "options": options or {}}
            status, result = service.create_plan(body_obj, on_progress=on_progress, load_excerpts=load_excerpts)
            if status != 200:
                raise ClientError(
                    result.get("error", f"LOCAL_{status}"),
                    result.get("message", f"local planner returned status {status}"),
                    result,
                )
            return result
        finally:
            service.close()
    _notify_progress(
        on_progress,
        stage="teaching",
        step=4,
        total_steps=5,
        percent=60,
        label="Requesting roadmap from server",
        detail=f"Waiting for planner at {server_url}...",
    )
    excerpts = None
    if load_excerpts is not None:
        from hollowgit.core.plan import build_plan_from_manifest
        from hollowgit.server.llm_teaching import teaching_window

        plan = build_plan_from_manifest(manifest, enable_milestones=bool((options or {}).get("enable_milestones", True)))
        window = teaching_window((options or {}).get("initial_window"))
        if (options or {}).get("teaching_mode") == "deterministic":
            window = 0
        excerpts = load_excerpts(plan, window)
    return upload_plan_request(server_url or "", manifest, excerpts=excerpts, options=options)


def _request_enrich_batch(
    server_url: str | None,
    payload: dict,
    *,
    storage_dir: str | None = None,
    llm_config=None,
) -> dict:
    """Enrich a rolling batch of tasks locally in-process or via HTTP server."""
    if is_local_server_url(server_url):
        service = _open_local_aicore_service(storage_dir=storage_dir, llm_config=llm_config)
        try:
            status, result = service.enrich_batch(payload)
            if status != 200:
                raise ClientError(
                    result.get("error", f"LOCAL_{status}"),
                    result.get("message", f"local batch enrichment returned status {status}"),
                    result,
                )
            return result
        finally:
            service.close()
    return upload_enrich_batch_request(server_url or "", payload)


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
    server_url: str = "local",
    *,
    storage_dir: str | None = None,
    allow_local: bool = True,
    include_excerpts: bool = True,
    teaching_mode: str = "auto",
    language_llm: str = "en",
    enable_milestones: bool = True,
    materialize_now: bool = True,
    setup_venv: bool = True,
    initial_window: int | None = None,
    llm_config=None,
    on_progress=None,
) -> dict:
    """Clone -> extract manifest -> plan (local-first or HTTP server) -> verify -> prepare learner workspace."""
    storage = storage_dir or default_storage_dir()
    normalized_server = "local" if is_local_server_url(server_url) else server_url
    spec = resolve_source(source, allow_local=allow_local)

    repo_label = f"{spec.owner}/{spec.name}" + (f" ({spec.subpath})" if spec.subpath else "")
    _notify_progress(
        on_progress,
        stage="clone",
        step=1,
        total_steps=5,
        percent=5,
        label="Cloning repository",
        detail=f"Cloning {repo_label}" + (f" @ {spec.ref}" if spec.ref else "") + "...",
    )

    clone_source_url = spec.clone_url
    if spec.kind == "sample":
        sample_root = os.path.join(storage, "samples")
        clone_source_url = build_sample_repo(sample_root, spec.sample_variant or "good")

    workspace_abs = os.path.abspath(workspace_dir)
    workspace_existed_before = os.path.exists(workspace_abs)
    staging_clone = clone_target_dir(
        storage, spec.owner, spec.name, f"staging-{os.getpid()}-{secrets.token_hex(4)}",
    )
    final_clone: str | None = None
    final_clone_created = False
    completed = False

    def _prune_empty_clone_parents(clone_path: str) -> None:
        clones_root = os.path.abspath(os.path.join(storage, "clones"))
        cur = os.path.dirname(os.path.abspath(clone_path))
        while cur and cur != clones_root:
            try:
                if os.path.commonpath([clones_root, cur]) != clones_root:
                    break
                os.rmdir(cur)
            except (OSError, ValueError):
                break
            cur = os.path.dirname(cur)

    try:
        try:
            clone_res = gitio.clone_no_checkout(
                clone_source_url,
                staging_clone,
                try_partial_filter=(spec.kind == "github"),
                branch=spec.ref,
            )
            final_clone = clone_target_dir(storage, spec.owner, spec.name, clone_res.head_sha)
            if os.path.abspath(staging_clone) != os.path.abspath(final_clone):
                existed_before = os.path.exists(final_clone)
                if existed_before:
                    gitio.rmtree_force(final_clone)
                os.makedirs(os.path.dirname(final_clone), exist_ok=True)
                shutil.move(staging_clone, final_clone)
                final_clone_created = not existed_before
            else:
                final_clone_created = True
        finally:
            if os.path.exists(staging_clone):
                gitio.rmtree_force(staging_clone)

        _notify_progress(
            on_progress,
            stage="clone",
            step=1,
            total_steps=5,
            percent=20,
            label="Cloning repository",
            detail=f"Cloned {repo_label} @ {clone_res.head_sha[:7]}",
        )

        extraction = build_manifest(
            final_clone,
            repo_meta=spec.repo_meta(),
            clone_info={"mode": clone_res.mode, "filter_used": clone_res.filter_used},
            subpath=spec.subpath,
            on_progress=on_progress,
        )
        total_files = len(extraction.manifest.get("files", []))
        authorable_count = len(extraction.authorable)
        _notify_progress(
            on_progress,
            stage="plan",
            step=3,
            total_steps=5,
            percent=48,
            label="Building roadmap",
            detail=f"Ordering {authorable_count} authorable files (from {total_files} total)...",
            meta={"total_files": total_files, "authorable": authorable_count},
        )
        from hollowgit.server.llm_teaching import teaching_paths

        def load_excerpts(plan, window):
            return build_teaching_excerpts(extraction, paths=teaching_paths(plan["tasks"], window))

        plan_options: dict = {
            "teaching_mode": teaching_mode,
            "include_excerpts": include_excerpts,
            "language_llm": language_llm,
            "enable_milestones": enable_milestones,
        }
        if initial_window is not None:
            plan_options["initial_window"] = int(initial_window)
        response = _request_plan(
            normalized_server,
            extraction.manifest,
            load_excerpts=load_excerpts if include_excerpts else None,
            options=plan_options,
            storage_dir=storage,
            llm_config=llm_config,
            on_progress=on_progress,
        )
        plan = response["plan"]
        task_count = len(plan.get("tasks", []))

        _notify_progress(
            on_progress,
            stage="workspace",
            step=5,
            total_steps=5,
            percent=86,
            label="Preparing workspace",
            detail=f"Verifying hashes & hydrating {task_count} tasks...",
            meta={"total_files": total_files, "authorable": authorable_count, "tasks": task_count},
        )

        # Defence in depth: hydrate & verify plan against our own local git clone.
        blobs = hydrate_plan_from_clone(plan, final_clone, extraction.manifest)
        issues = validate_plan(plan, extraction.manifest, blobs=blobs)
        if issues:
            raise ClientError(
                issues[0].code,
                f"local plan validation failed: {issues[0].message}",
                {"issues": [i.as_dict() for i in issues]},
            )

        os.makedirs(workspace_abs, exist_ok=True)
        prov_count = len(plan.get("provisioning", []))
        if materialize_now and prov_count:
            _notify_progress(
                on_progress,
                stage="workspace",
                step=5,
                total_steps=5,
                percent=90,
                label="Preparing workspace",
                detail=f"Materializing {prov_count} support files...",
                meta={"total_files": total_files, "authorable": authorable_count, "tasks": task_count},
            )
        provisioned = materialize_provisioning(workspace_abs, plan, final_clone) if materialize_now else []
        if setup_venv:
            active_langs = env_mgr.detect_repo_languages(extraction.manifest, workspace_abs)
            if active_langs:
                env_detail = (
                    "Setting up isolated Python virtual environment..."
                    if active_langs == ["python"]
                    else "Checking language toolchains & repo environment..."
                )
                _notify_progress(
                    on_progress,
                    stage="workspace",
                    step=5,
                    total_steps=5,
                    percent=94,
                    label="Preparing workspace",
                    detail=env_detail,
                    meta={"total_files": total_files, "authorable": authorable_count, "tasks": task_count},
                )
        repo_env = (
            env_mgr.ensure_repo_env(
                workspace_abs,
                manifest=extraction.manifest,
                clone_blobs=extraction.blobs,
                readme_context=plan.get("readme_context"),
            )
            if setup_venv
            else {
                "kind": "none",
                "languages": env_mgr.detect_repo_languages(extraction.manifest, workspace_abs),
                "environments": [],
                "ready": True,
                "path": None,
                "python_bin": None,
                "python_version": None,
                "required_python": None,
                "required_source": None,
                "version_match": True,
                "creator": None,
                "dep_files": env_mgr.detect_dependency_files(workspace_abs, extraction.manifest),
                "deps_installed": False,
            }
        )
        env_mgr.ensure_workspace_vscode_settings(workspace_abs, repo_env)

        session = {
            "version": "1",
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "include_excerpts": include_excerpts,
            "source": spec.raw,
            "source_kind": spec.kind,
            "server_url": normalized_server,
            "storage_dir": storage,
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
        completed = True
    finally:
        if os.path.exists(staging_clone):
            try:
                gitio.rmtree_force(staging_clone)
            except OSError:
                pass
        if not completed:
            if final_clone and final_clone_created and os.path.exists(final_clone):
                try:
                    gitio.rmtree_force(final_clone)
                    _prune_empty_clone_parents(final_clone)
                except OSError:
                    pass
            if (
                not workspace_existed_before
                and os.path.exists(workspace_abs)
                and not os.path.exists(os.path.join(workspace_abs, ".hollowgit", "session.json"))
            ):
                try:
                    gitio.rmtree_force(workspace_abs)
                except OSError:
                    pass
    _notify_progress(
        on_progress,
        stage="ready",
        step=5,
        total_steps=5,
        percent=100,
        label="Session ready",
        detail=f"{task_count} tasks ready",
        meta={"total_files": total_files, "authorable": authorable_count, "tasks": task_count},
    )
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
        teaching_enriched = has_mentor_guide(task)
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
            "teaching_enriched": teaching_enriched,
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
            env_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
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
    enriched_count = sum(1 for t in tasks if t.get("teaching_enriched"))
    pending_count = max(0, len(tasks) - enriched_count)
    active_idx = next((idx for idx, t in enumerate(tasks) if t["id"] == active), 0)
    ahead_enriched = 0
    for t in tasks[active_idx:]:
        if t.get("teaching_enriched"):
            ahead_enriched += 1
        else:
            break
    llm_stats = plan.get("mentor_guide_stats") or session.get("llm_stats") or {}
    llm_active = bool(plan.get("teaching_status") in {"enriched", "degraded"} or llm_stats.get("enabled"))
    rolling_enrichment = {
        "window_size": PREGEN_WINDOW,
        "enriched_count": enriched_count,
        "total_tasks": len(tasks),
        "pending_count": pending_count,
        "ahead_enriched": ahead_enriched,
        "prefetch_threshold": PREFETCH_THRESHOLD,
        "needs_prefetch": bool(llm_active and pending_count > 0 and ahead_enriched < PREFETCH_THRESHOLD),
    }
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
            "llm_stats": llm_stats,
            "repo_env": session.get("repo_env", {}),
            "provisioned_count": session.get("provisioned_count", 0),
        },
        "repo": plan["repo"],
        "history_trust": plan.get("history_trust", "unverified"),
        "teaching_status": plan.get("teaching_status", "deterministic"),
        "teaching_language": plan.get("teaching_language", session.get("language_llm", "en")),
        "rolling_enrichment": rolling_enrichment,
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

    from .practice import existing_practice

    file_entry = next((f for f in manifest["files"] if f["path"] == path), {})
    language = file_entry.get("language", "text")
    return {
        "task": task,
        "practice_path": existing_practice(session["workspace_dir"], path, language),
        "practice_eligible": file_entry.get("class") == "source" and language in PRACTICE_FORMATS and bool(raw.strip()),
        "status": status_by_id.get(task["id"], "locked"),
        "language": language,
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
        env_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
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
    if not repo_venv and env_mgr.venv_python(ws):
        repo_venv = env_mgr.venv_dir(ws)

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
            env_mgr.ensure_workspace_vscode_settings(ws, session.get("repo_env"), graduated=True)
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
    storage_dir: str | None = None,
    include_excerpts: bool = True,
    force_refresh: bool = False,
    initial_window: int | None = None,
    llm_config=None,
) -> dict:
    """Re-fetch teaching prose for the current session in another language while preserving progress."""
    session, old_plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    raw_server = server_url if server_url is not None else session.get("server_url", "local")
    target_server = "local" if is_local_server_url(raw_server) else raw_server
    storage = storage_dir or session.get("storage_dir") or default_storage_dir()

    from hollowgit.server.llm_teaching import teaching_paths

    def load_excerpts(_plan, window):
        paths = set(teaching_paths(old_plan["tasks"], window))
        blobs = _load_target_blobs(old_plan, session["clone_dir"], paths) if paths else {}
        excerpts = {path: raw.decode("utf-8", "replace") for path, raw in blobs.items()}
        readme_path = find_readme_path(f["path"] for f in manifest.get("files", []))
        if readme_path:
            entry = next(f for f in manifest["files"] if f["path"] == readme_path)
            if entry.get("blob_oid"):
                try:
                    raw_readme = gitio.blob(session["clone_dir"], entry["blob_oid"])[:12_000]
                    excerpts[readme_path] = raw_readme.decode("utf-8", "replace")
                except OSError:
                    pass
        return excerpts

    plan_options: dict = {
        "teaching_mode": "auto",
        "include_excerpts": include_excerpts,
        "language_llm": language_llm,
        "enable_milestones": True,
        "force_refresh": force_refresh,
    }
    if initial_window is not None:
        plan_options["initial_window"] = int(initial_window)
    response = _request_plan(
        target_server,
        manifest,
        load_excerpts=load_excerpts if include_excerpts else None,
        options=plan_options,
        storage_dir=storage,
        llm_config=llm_config,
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

    latest_session, _, _ = load_session_bundle(ws)
    if latest_session["plan_id"] != session["plan_id"]:
        return get_roadmap_state(ws)
    session = latest_session
    session["server_url"] = target_server
    session["include_excerpts"] = include_excerpts
    session["storage_dir"] = storage
    session["plan_id"] = new_plan["plan_id"]
    session["language_llm"] = new_plan.get("teaching_language", language_llm)
    session["cached_from_server"] = bool(response.get("cached", False))
    session["verification"] = response.get("verification", session.get("verification", {}))
    session["llm_stats"] = response.get("llm_stats", {})
    save_session_bundle(ws, session, new_plan, manifest)
    return get_roadmap_state(ws)


def enrich_next_session_window(
    workspace_dir: str,
    *,
    start_task_id: str | None = None,
    window_size: int = PREGEN_WINDOW,
    server_url: str | None = None,
    storage_dir: str | None = None,
    llm_config=None,
    force_refresh: bool = False,
    include_excerpts: bool | None = None,
) -> dict:
    """Enrich the next rolling window (up to eight unenriched tasks) with full per-batch excerpts.

    Works seamlessly in both Local-First zero-server mode and HTTP server mode, merging
    newly enriched prose into local ``.hollowgit/plan.json`` (and server/local SQLite cache)
    without altering task order, cuts, dependencies, or learner progress.
    """
    from hollowgit.server.llm_teaching import MAX_BATCH_WINDOW, apply_task_enrichment_updates

    session, plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    raw_server = server_url if server_url is not None else session.get("server_url", "local")
    target_server = "local" if is_local_server_url(raw_server) else raw_server
    storage = storage_dir or session.get("storage_dir") or default_storage_dir()

    tasks = plan.get("tasks") or []
    limit = max(1, min(MAX_BATCH_WINDOW, int(window_size or PREGEN_WINDOW)))

    anchor_id = start_task_id
    if anchor_id is None:
        statuses = _compute_task_statuses(session, plan)
        anchor_id = next(
            (t["id"] for t in statuses if t["status"] in {"regressed", "milestone_pending", "unlocked"}),
            tasks[0]["id"] if tasks else None,
        )
    start_idx = next((idx for idx, t in enumerate(tasks) if t["id"] == anchor_id), 0)

    # Pick up to `limit` unenriched tasks at or after `start_idx` (wrapping to earlier unenriched if none ahead).
    candidates = [t for t in tasks[start_idx:] if force_refresh or not has_mentor_guide(t)]
    if not candidates:
        candidates = [t for t in tasks[:start_idx] if force_refresh or not has_mentor_guide(t)]
    batch_tasks = candidates[:limit]

    if not batch_tasks:
        return {
            "ok": True,
            "enriched_count": 0,
            "enriched_task_ids": [],
            "skipped": True,
            "roadmap": get_roadmap_state(ws),
        }

    if include_excerpts is None:
        include_excerpts = bool(session.get("include_excerpts", True))
    batch_excerpts = {}
    if include_excerpts:
        batch_paths = {t["target"]["files"][0]["path"] for t in batch_tasks}
        blobs = _load_target_blobs(plan, session["clone_dir"], batch_paths)
        batch_excerpts = {path: raw.decode("utf-8", "replace") for path, raw in blobs.items()}

    dep_paths_by_id = {t["id"]: t["target"]["files"][0]["path"] for t in tasks}
    language_llm = session.get("language_llm") or plan.get("teaching_language") or "en"
    payload = {
        "plan_id": plan["plan_id"],
        "repo": plan["repo"],
        "manifest_hash": plan.get("manifest_hash"),
        "language_llm": language_llm,
        "readme_context": plan.get("readme_context"),
        "tasks": batch_tasks,
        "excerpts": batch_excerpts,
        "include_excerpts": include_excerpts,
        "dep_paths_by_id": dep_paths_by_id,
        "force_refresh": force_refresh,
    }
    response = _request_enrich_batch(
        target_server,
        payload,
        storage_dir=storage,
        llm_config=llm_config,
    )
    updates = response.get("updates") or {}
    # A background provider response must not write an earlier copy of learner progress.
    latest_session, latest_plan, _ = load_session_bundle(ws)
    applied_ids = []
    if latest_plan["plan_id"] == plan["plan_id"] and latest_session.get("language_llm") == session.get("language_llm"):
        applied_ids = apply_task_enrichment_updates(latest_plan, updates)
        if applied_ids:
            latest_plan["mentor_guide_stats"] = response.get("llm_stats", {})
            save_json_if_changed(session_dir(ws) / "plan.json", latest_plan)

    return {
        "ok": True,
        "enriched_count": len(applied_ids),
        "enriched_task_ids": applied_ids,
        "cached": bool(response.get("cached", False)),
        "llm_stats": response.get("llm_stats", {}),
        "roadmap": get_roadmap_state(ws),
    }


def _load_config_blobs_from_clone(clone_dir: str, manifest: dict) -> dict[str, bytes]:
    config_names = {
        ".python-version", "pyproject.toml", "setup.cfg", "runtime.txt", ".tool-versions",
        ".nvmrc", ".node-version", "package.json",
        "CMakeLists.txt", "Makefile", "GNUmakefile", "meson.build", "vcpkg.json",
    }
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
    env_mgr.ensure_workspace_vscode_settings(
        ws, session.get("repo_env"), graduated=bool(session.get("graduated")),
    )
    return {"ok": True, "mode": mode, "roadmap": get_roadmap_state(ws)}


def setup_session_env(
    workspace_dir: str,
    *,
    python_version: str | None = None,
    recreate: bool = False,
) -> dict:
    """Detect, verify, or recreate the language-scoped environment(s) for this repository."""
    session, plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    clone_blobs = _load_config_blobs_from_clone(session["clone_dir"], manifest)
    req_spec: str | None = None
    req_source: str | None = None
    explicit_python = bool(python_version)
    if python_version and python_version.strip().lower() != "auto":
        req_spec = python_version.strip()
        req_source = "user"

    info = env_mgr.ensure_repo_env(
        ws,
        manifest=manifest,
        clone_blobs=clone_blobs,
        readme_context=plan.get("readme_context"),
        force_python=explicit_python,
        required_python=req_spec,
        required_source=req_source,
        recreate=recreate,
    )
    env_mgr.ensure_workspace_vscode_settings(ws, info)
    session["repo_env"] = info
    save_session_state(ws, session)
    return {"ok": bool(info.get("ready")), "repo_env": info, "roadmap": get_roadmap_state(ws)}


def install_session_deps(
    workspace_dir: str,
    *,
    consent: bool,
    workspace_trust: bool,
    timeout_s: float = 300.0,
    target: str | None = None,
) -> dict:
    """Consent-gated install of repo dependencies strictly inside the learner workspace."""
    session, _plan, manifest = load_session_bundle(workspace_dir)
    ws = session["workspace_dir"]
    res = env_mgr.install_repo_deps(
        ws, consent=consent, workspace_trust=workspace_trust, timeout_s=timeout_s, target=target,
    )
    if res.get("ok") and res.get("code") == "installed":
        env_info = session.get("repo_env") or env_mgr.ensure_repo_env(ws, manifest=manifest)
        env_info["deps_installed"] = True
        for sub_env in env_info.get("environments") or []:
            if target is None or sub_env.get("kind") == target:
                if sub_env.get("can_install_deps"):
                    sub_env["deps_installed"] = True
        session["repo_env"] = env_info
        save_session_state(ws, session)
    res["roadmap"] = get_roadmap_state(ws)
    return res
