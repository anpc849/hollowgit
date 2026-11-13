"""Shared runner for the JS/TS repository prototypes."""

from __future__ import annotations

import json
import os
import resource
import shutil
import tempfile
import time

from . import negatives, parsers
from .manifest import build_manifest
from .plan import PlanRejected, build_plan
from .simulate import simulate
from .validate import validate_plan


def _publish(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f": {detail}" if detail else ""))
    return ok


def _median(values: list[int]) -> int:
    values = sorted(values)
    return values[len(values) // 2] if values else 0


def _p90(values: list[int]) -> int:
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * 0.9))] if values else 0


def _repo_metrics(plan: dict, extraction) -> dict:
    tasks = plan["tasks"]
    files = {f["path"]: f for f in extraction.manifest["files"]}
    html_tasks = [t for t in tasks if t["target"]["files"][0]["path"] == "index.html"]
    html_sizes = [t["size"]["lines"] for t in html_tasks]

    def page_kind(path: str) -> bool:
        return (
            ("/app/" in path or path.startswith("app/"))
            and ".test." not in path and ".spec." not in path
            and path.rsplit("/", 1)[-1].split(".", 1)[0] in {"page", "route"}
        )

    authorable = set(extraction.authorable)
    next_pages = [p for p in files if p in authorable and page_kind(p)]
    next_layouts = [
        p for p in files
        if p in authorable and ("/app/" in p or p.startswith("app/"))
        and ".test." not in p and ".spec." not in p
        and p.rsplit("/", 1)[-1].split(".", 1)[0] == "layout"
    ]
    layout_ids = {
        t["id"] for t in tasks
        if t["target"]["files"][0]["path"] in set(next_layouts)
    }
    next_edges = sum(
        1 for t in tasks
        if t["target"]["files"][0]["path"] in set(next_pages)
        and any(dep in layout_ids for dep in t["depends_on"])
    )
    css_modules = [
        i for f in files.values() for i in f["imports"]
        if (i.get("resolved_path") or "").endswith(".module.css")
    ]
    local_imports = [
        i for f in files.values() for i in f["imports"]
        if i.get("raw", "").startswith(("./", "../", "~/", "@/"))
    ]
    alias_imports = [
        i for f in files.values() for i in f["imports"]
        if i.get("raw", "").startswith(("~/", "@/"))
    ]
    dynamic = [i for f in files.values() for i in f["imports"] if i.get("kind") == "dynamic"]
    barrels = [
        i for f in files.values() for i in f["imports"]
        if (i.get("resolved_path") or "").rsplit("/", 1)[-1].startswith("index.")
    ]
    append_in_examples = []
    for task in tasks:
        target = task["target"]["files"][0]
        if target.get("mode") != "append_in":
            continue
        path = target["path"]
        prefix = extraction.blobs[path][: target["source_ref"]["end_byte"]]
        language = files[path]["language"]
        plain, _ = parsers.syntax_ok(prefix, language, allow_container_closure=False)
        closed, meta = parsers.syntax_ok(prefix, language, allow_container_closure=True)
        append_in_examples.append({
            "path": path,
            "start_line": target["source_ref"]["start_line"],
            "end_line": target["source_ref"]["end_line"],
            "container": target.get("container"),
            "prefix_parses_plain": plain,
            "prefix_parses_with_closure": closed,
            "closure": meta,
        })
    reason_counts: dict[str, int] = {}
    for entry in plan["provisioning"]:
        reason_counts[entry["reason"]] = reason_counts.get(entry["reason"], 0) + 1
    return {
        "manifest_hash": extraction.manifest["manifest_hash"],
        "plan_id": plan["plan_id"],
        "files": len(extraction.manifest["files"]),
        "authorable": len(extraction.authorable),
        "authorable_lines": plan["stats"]["authorable_lines"],
        "tasks": len(tasks),
        "phases": len(plan["phases"]),
        "provisioning": len(plan["provisioning"]),
        "provisioning_reasons": reason_counts,
        "split_files": plan["stats"]["split_files"],
        "append_in_tasks": plan["stats"]["append_in_tasks"],
        "append_in_examples": append_in_examples[:8],
        "oversized_symbol_tasks": plan["stats"]["oversized_symbol_tasks"],
        "imports_total": plan["stats"]["imports_total"],
        "imports_unresolved": plan["stats"]["imports_unresolved"],
        "local_imports": len(local_imports),
        "local_unresolved": sum(1 for i in local_imports if not i.get("resolved_path")),
        "alias_imports": len(alias_imports),
        "alias_unresolved": sum(1 for i in alias_imports if not i.get("resolved_path")),
        "dynamic_imports": len(dynamic),
        "dynamic_unresolved": sum(1 for i in dynamic if not i.get("resolved_path")),
        "barrel_imports": len(barrels),
        "graph_edges": plan["stats"]["graph_edges"],
        "sccs_before": plan["stats"]["sccs_before"],
        "sccs_after": plan["stats"]["sccs_after"],
        "cycle_edges_cut": plan["stats"]["cycle_edges_cut"],
        "html_tasks": len(html_tasks),
        "html_step_lines": {
            "min": min(html_sizes) if html_sizes else 0,
            "median": _median(html_sizes),
            "p90": _p90(html_sizes),
            "max": max(html_sizes) if html_sizes else 0,
            "total": sum(html_sizes),
        },
        "next_pages": len(next_pages),
        "next_layouts": len(next_layouts),
        "next_edges": next_edges,
        "css_module_imports": len(css_modules),
        "caps": {
            "max_files": 20000,
            "max_source_files": 5000,
            "max_authorable_lines": 300000,
            "fits": (
                len(extraction.manifest["files"]) <= 20000
                and plan["stats"]["source_files"] <= 5000
                and plan["stats"]["authorable_lines"] <= 300000
            ),
        },
        "scope": plan["scope"],
    }


def run_repo(name: str, repo: str) -> int:
    failures: list[str] = []
    timings: dict[str, float] = {}
    print(f"== {name} ==")
    try:
        started = time.time()
        extraction = build_manifest(repo)
        timings["manifest_s"] = round(time.time() - started, 2)
        manifest = extraction.manifest
        source_files = sum(1 for f in manifest["files"] if f["class"] == "source")
        _publish(
            "manifest extracted",
            bool(manifest["files"]),
            f"{len(manifest['files'])} files, {source_files} source, "
            f"{len(extraction.authorable)} authorable, {manifest['manifest_hash']}",
        )

        started = time.time()
        # Existing JS/TS runs are code-only: executing npm/bun is out of scope here.
        plan = build_plan(extraction, enable_milestones=False)
        timings["plan_s"] = round(time.time() - started, 2)
        _publish(
            "plan built",
            bool(plan["tasks"]),
            f"{len(plan['tasks'])} tasks, {len(plan['provisioning'])} provisioning, "
            f"{plan['stats']['append_in_tasks']} append_in, {plan['plan_id']}",
        )
        _publish(
            "repo fits caps",
            plan["stats"]["total_files"] <= 20000
            and plan["stats"]["source_files"] <= 5000
            and plan["stats"]["authorable_lines"] <= 300000,
            f"files={plan['stats']['total_files']}/20000 "
            f"source={plan['stats']['source_files']}/5000 "
            f"lines={plan['stats']['authorable_lines']}/300000",
        )

        started = time.time()
        issues = validate_plan(plan, extraction)
        timings["validate_s"] = round(time.time() - started, 2)
        _publish("plan validates", not issues,
                 "no issues" if not issues else json.dumps([i.as_dict() for i in issues[:8]]))
        if issues:
            failures.append("validator")

        started = time.time()
        workspace = tempfile.mkdtemp(prefix=f"aicore-{name}-", dir=tempfile.gettempdir())
        try:
            result = simulate(plan, extraction, workspace)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)
        timings["simulate_s"] = round(time.time() - started, 2)
        _publish(
            "learner simulation completes",
            result["ok"],
            f"{len(result['completed'])}/{len(plan['tasks'])} tasks, "
            f"{result.get('files_compared', 0)} files compared",
        )
        _publish(
            "workspace is byte-identical",
            not result.get("mismatches") and not result.get("extra"),
            f"{result.get('files_compared', 0)} files",
        )
        if not result["ok"]:
            failures.append("simulation")
            print(json.dumps({k: result[k] for k in ("error", "mismatches", "extra") if k in result}, indent=2))

        started = time.time()
        negative_results = negatives.all_negatives(plan, extraction)
        timings["negative_s"] = round(time.time() - started, 2)
        for item in negative_results:
            if "rejected" in item:
                ok = item["rejected"]
                _publish(f"negative: {item['name']} rejected", ok, ", ".join(item.get("codes", [])))
            else:
                ok = item["accepted_by_design"]
                _publish(f"negative: {item['name']} accepted per spec", ok)
            if not ok:
                failures.append(item["name"])

        metrics = _repo_metrics(plan, extraction)
        metrics["timings_s"] = timings
        metrics["peak_rss_mb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        print("METRICS " + json.dumps(metrics, sort_keys=True))
        if os.environ.get("AICORE_METRICS_OUT"):
            with open(os.environ["AICORE_METRICS_OUT"], "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"repo": name, **metrics}, sort_keys=True) + "\n")
    except PlanRejected as error:
        _publish("repo rejected by cap", False, f"{error.code}: {error.message}")
        failures.append(error.code)
    except Exception as error:  # noqa: BLE001 - prototype runner must report, not hide
        import traceback
        traceback.print_exc()
        _publish("run completed without exception", False, repr(error))
        failures.append("exception")
    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {', '.join(failures)}")
        return 1
    print("RESULT: PASS")
    return 0
