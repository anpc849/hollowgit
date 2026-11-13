"""Learner simulator and pass-check execution."""

from __future__ import annotations

import copy
import os
import tempfile

from .manifest import Extraction, sha256_hex
from .validate import run_checks


class SimulationError(RuntimeError):
    pass


def _read(workspace: str, path: str) -> bytes | None:
    try:
        with open(f"{workspace}/{path}", "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _write(workspace: str, path: str, data: bytes) -> None:
    target = f"{workspace}/{path}"
    os.makedirs(os.path.dirname(target) or workspace, exist_ok=True)
    with open(target, "wb") as handle:
        handle.write(data)


def materialize_provisioning(plan: dict, extraction: Extraction, workspace: str) -> list[dict]:
    results: list[dict] = []
    for entry in plan.get("provisioning", []):
        path = entry["path"]
        data = extraction.blobs[path]
        if sha256_hex(data) != entry["source_ref"]["sha256"]:
            raise SimulationError(f"provisioning hash mismatch for {path}")
        _write(workspace, path, data)
        results.append({"path": path, "ok": True, "bytes": len(data)})
    return results


def simulate(plan: dict, extraction: Extraction, workspace: str,
             start_at_task: str | None = None,
             milestone_executor=None,
             stop_after_task: str | None = None,
             mutate=None) -> dict:
    """Run every task in order, writing only the target slice.

    The workspace must equal the original prefix before a slice is written, so
    a missing/extra byte or a skipped chunk fails closed.
    """
    os.makedirs(workspace, exist_ok=True)
    materialize_provisioning(plan, extraction, workspace)
    completed: set[str] = set()
    task_results: list[dict] = []
    started = start_at_task is None

    for task in sorted(plan["tasks"], key=lambda t: t["order"]):
        if not started:
            if task["id"] != start_at_task:
                continue
            started = True
        missing = [dep for dep in task["depends_on"] if dep not in completed]
        if missing:
            task_results.append({
                "id": task["id"], "order": task["order"], "ok": False,
                "error": "dependency not completed", "missing": missing,
            })
            return {"ok": False, "tasks": task_results, "completed": sorted(completed),
                    "workspace": workspace, "error": "task submitted before its dependency"}
        for target_file in task["target"]["files"]:
            path = target_file["path"]
            ref = target_file["source_ref"]
            blob = extraction.blobs[path]
            expected_prefix = blob[: ref["start_byte"]]
            current = _read(workspace, path)
            if current is None:
                current = b""
            if current != expected_prefix:
                task_results.append({
                    "id": task["id"], "order": task["order"], "ok": False,
                    "error": f"workspace prefix mismatch for {path}",
                })
                return {"ok": False, "tasks": task_results, "completed": sorted(completed),
                        "workspace": workspace, "error": "workspace is not the expected prefix"}
            mode = target_file["mode"]
            if mode == "create" and current:
                raise SimulationError(f"{path} already exists but mode is create")
            slice_bytes = blob[ref["start_byte"]: ref["end_byte"]]
            _write(workspace, path, current + slice_bytes)
        if mutate is not None:
            mutate(task, workspace)
        checks = run_checks(task, workspace, extraction, skip_exec=True)
        ok = all(check["ok"] for check in checks)
        task_result = {
            "id": task["id"], "order": task["order"], "ok": ok,
            "checks": checks, "error": None if ok else "pass checks failed",
        }
        if ok and task.get("pass", {}).get("tier") == "milestone":
            milestone_id = task["pass"].get("milestone_id")
            milestone = next(
                (m for m in plan.get("milestones", []) if m["id"] == milestone_id),
                None,
            )
            if milestone is None:
                task_result.update({"ok": False, "error": f"missing milestone {milestone_id}"})
            elif milestone_executor is None:
                task_result.update({"ok": False, "error": "milestone executor required"})
            else:
                execution = milestone_executor.run(milestone, workspace)
                task_result["exec"] = execution.as_dict()
                if not execution.ok:
                    task_result.update({
                        "ok": False,
                        "error": f"milestone {milestone_id}: {execution.code}",
                    })
        task_results.append(task_result)
        if not task_result["ok"]:
            return {"ok": False, "tasks": task_results, "completed": sorted(completed),
                    "workspace": workspace,
                    "error": task_result.get("error", "a pass check failed")}
        completed.add(task["id"])
        if stop_after_task is not None and task["id"] == stop_after_task:
            return {"ok": True, "partial": True, "tasks": task_results,
                    "completed": sorted(completed), "workspace": workspace}

    # Final comparison: every HEAD file must be byte-identical.
    mismatches: list[dict] = []
    extra: list[str] = []
    for entry in extraction.manifest["files"]:
        path = entry["path"]
        actual = _read(workspace, path)
        expected = extraction.blobs[path]
        if actual != expected:
            mismatches.append({"path": path, "actual_bytes": None if actual is None else len(actual),
                               "expected_bytes": len(expected)})
    expected_paths = set(extraction.blobs)
    for root, _dirs, filenames in os.walk(workspace):
        for filename in filenames:
            full = os.path.join(root, filename)
            rel = os.path.relpath(full, workspace).replace(os.sep, "/")
            if rel not in expected_paths:
                extra.append(rel)
    return {
        "ok": not mismatches and not extra,
        "tasks": task_results,
        "completed": sorted(completed),
        "workspace": workspace,
        "mismatches": mismatches,
        "extra": sorted(extra),
        "files_compared": len(expected_paths),
    }


# --------------------------------------------------------------------------
# Negative tests


def negative_wrong_character(plan: dict, extraction: Extraction) -> dict:
    """Change one byte of a code slice; AST match must reject it."""
    task = next(t for t in plan["tasks"] if t["target"]["files"][0]["path"] == "nodes.py")
    ref = task["target"]["files"][0]["source_ref"]
    blob = extraction.blobs["nodes.py"]
    prefix = bytearray(blob[: ref["end_byte"]])
    marker = b"get_content_for_indices"
    index = prefix.find(marker)
    if index < 0:
        raise SimulationError("marker not found for wrong-character test")
    prefix[index] = ord("X")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, "nodes.py", bytes(prefix))
        results = run_checks(task, workspace, extraction)
    return {"name": "wrong character", "rejected": not all(r["ok"] for r in results),
            "checks": results}


def negative_swapped_order(plan: dict, extraction: Extraction) -> dict:
    from .validate import validate_plan

    broken = copy.deepcopy(plan)
    first, second = broken["tasks"][5], broken["tasks"][6]
    first["order"], second["order"] = second["order"], first["order"]
    issues = validate_plan(broken, extraction)
    return {"name": "swapped task order", "rejected": any(i.code in {"E_ORDER"} for i in issues),
            "codes": sorted({i.code for i in issues})}


def negative_missing_chunk(plan: dict, extraction: Extraction) -> dict:
    from .validate import validate_plan

    broken = copy.deepcopy(plan)
    broken["tasks"] = [t for t in broken["tasks"] if t["target"]["files"][0]["source_ref"]["start_line"] != 84
                       or t["target"]["files"][0]["path"] != "nodes.py"]
    for index, task in enumerate(broken["tasks"], start=1):
        task["order"] = index
    issues = validate_plan(broken, extraction)
    return {"name": "missing chunk", "rejected": any(i.code in {"E_GAP"} for i in issues),
            "codes": sorted({i.code for i in issues})}


def negative_whitespace(plan: dict, extraction: Extraction) -> dict:
    """CRLF-only change: section 6.3 says whitespace is ignored, so it passes."""
    task = next(t for t in plan["tasks"] if t["target"]["files"][0]["path"] == "nodes.py")
    ref = task["target"]["files"][0]["source_ref"]
    expected = extraction.blobs["nodes.py"][: ref["end_byte"]]
    changed = expected.replace(b"\n", b"\r\n")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, "nodes.py", changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "CRLF/whitespace-only", "accepted_by_design": all(r["ok"] for r in results),
            "checks": results}


def negative_comment_only(plan: dict, extraction: Extraction) -> dict:
    """Comment-only change: section 6.3 says comments are ignored, so it passes."""
    task = next(t for t in plan["tasks"] if t["target"]["files"][0]["path"] == "nodes.py")
    ref = task["target"]["files"][0]["source_ref"]
    expected = extraction.blobs["nodes.py"][: ref["end_byte"]]
    changed = expected + b"\n# a comment the learner added\n"
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, "nodes.py", changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "comment-only", "accepted_by_design": all(r["ok"] for r in results),
            "checks": results}


def negative_before_dependency(plan: dict, extraction: Extraction) -> dict:
    dependent = next(t for t in plan["tasks"] if t["target"]["files"][0]["path"] == "flow.py")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        result = simulate(plan, extraction, workspace, start_at_task=dependent["id"])
    return {"name": "task before dependency", "rejected": not result["ok"],
            "error": result.get("error")}
