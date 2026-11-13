"""Negative tests that work for any repository in the prototype."""

from __future__ import annotations

import copy
import tempfile

from . import parsers
from .manifest import Extraction
from .simulate import simulate, _write
from .validate import run_checks, validate_plan

CODE_LANGUAGES = {parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx"}


def _code_task(plan: dict, extraction: Extraction) -> dict:
    candidates = []
    for task in plan["tasks"]:
        target = task["target"]["files"][0]
        entry = next(f for f in extraction.manifest["files"] if f["path"] == target["path"])
        if (
            entry["class"] == "source"
            and entry["language"] in CODE_LANGUAGES
            and any(c["type"] == "ast_match" for c in task["pass"]["checks"])
            and target["source_ref"]["end_byte"] > 0
        ):
            candidates.append(task)
    # A partial AST task has no byte-exact final check; use it so the test
    # measures the semantic pass rule, not the optional file hash.
    for task in candidates:
        if not any(c["type"] == "file_sha256" for c in task["pass"]["checks"]):
            return task
    if candidates:
        return candidates[0]
    raise RuntimeError("no code task with an AST check")


def wrong_character(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    path = target["path"]
    prefix = bytearray(extraction.blobs[path][: target["source_ref"]["end_byte"]])
    names = [s["name"] for s in target.get("symbols", []) if s.get("name")]
    needle = next((n.encode("utf-8") for n in names if n.encode("utf-8") in prefix), None)
    if needle is None:
        needle = b"const"
    index = prefix.find(needle)
    if index < 0:
        index = next((i for i, b in enumerate(prefix) if 65 <= b <= 90 or 97 <= b <= 122), 0)
    prefix[index] = ord("X") if prefix[index] != ord("X") else ord("Y")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, path, bytes(prefix))
        results = run_checks(task, workspace, extraction)
    return {"name": "wrong character", "rejected": not all(r["ok"] for r in results),
            "path": path, "checks": results}


def swapped_order(plan: dict, extraction: Extraction) -> dict:
    broken = copy.deepcopy(plan)
    by_id = {t["id"]: t for t in broken["tasks"]}
    dependent = next((t for t in broken["tasks"] if t["depends_on"]), broken["tasks"][2])
    dependency = by_id[dependent["depends_on"][0]]
    dependent["order"], dependency["order"] = dependency["order"], dependent["order"]
    issues = validate_plan(broken, extraction)
    return {"name": "swapped task order",
            "rejected": any(i.code == "E_ORDER" for i in issues),
            "codes": sorted({i.code for i in issues})}


def missing_chunk(plan: dict, extraction: Extraction) -> dict:
    broken = copy.deepcopy(plan)
    split_paths = {}
    for task in broken["tasks"]:
        target = task["target"]["files"][0]
        split_paths.setdefault(target["path"], []).append(task)
    victim = next(
        (t for t in broken["tasks"] if t["kind"] == "chunk" and len(split_paths[t["target"]["files"][0]["path"]]) > 1),
        broken["tasks"][0],
    )
    broken["tasks"] = [t for t in broken["tasks"] if t["id"] != victim["id"]]
    for index, task in enumerate(broken["tasks"], start=1):
        task["order"] = index
    issues = validate_plan(broken, extraction)
    return {"name": "missing chunk", "rejected": any(i.code == "E_GAP" for i in issues),
            "path": victim["target"]["files"][0]["path"],
            "codes": sorted({i.code for i in issues})}


def whitespace_only(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    expected = extraction.blobs[target["path"]][: target["source_ref"]["end_byte"]]
    changed = expected.replace(b"\n", b"\r\n")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, target["path"], changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "CRLF/whitespace-only", "accepted_by_design": all(r["ok"] for r in results),
            "path": target["path"], "checks": results}


def comment_only(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    expected = extraction.blobs[target["path"]][: target["source_ref"]["end_byte"]]
    changed = expected + b"\n// a comment the learner added\n"
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, target["path"], changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "comment-only", "accepted_by_design": all(r["ok"] for r in results),
            "path": target["path"], "checks": results}


def before_dependency(plan: dict, extraction: Extraction) -> dict:
    task = next((t for t in plan["tasks"] if t["depends_on"]), plan["tasks"][1])
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        result = simulate(plan, extraction, workspace, start_at_task=task["id"])
    return {"name": "task before dependency", "rejected": not result["ok"],
            "path": task["target"]["files"][0]["path"], "error": result.get("error")}


def all_negatives(plan: dict, extraction: Extraction) -> list[dict]:
    return [
        wrong_character(plan, extraction),
        swapped_order(plan, extraction),
        missing_chunk(plan, extraction),
        whitespace_only(plan, extraction),
        comment_only(plan, extraction),
        before_dependency(plan, extraction),
    ]
