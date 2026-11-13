#!/usr/bin/env python3
"""Render one self-contained HTML viewer for the aicore sample repo.

    prototype/.venv-hollowgit-proto/bin/python -I prototype/visualize.py \
        [--variant good|notests|failing|hanging] [--open-path-only]

The script builds a deterministic sample git repository in an OS temp directory,
runs manifest -> plan -> validators, embeds the result (with the source bytes of
every task) in a single static page and removes the temp repository again.

The page has no external assets and no network access.  It reads only the JSON
embedded in its own ``<script type="application/json">`` element.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from aicore import parsers  # noqa: E402
from aicore.manifest import build_manifest  # noqa: E402
from aicore.plan import build_plan  # noqa: E402
from aicore.validate import validate_plan  # noqa: E402
from sample_repo.build_sample import build_variant  # noqa: E402

VARIANTS = ("good", "notests", "failing", "hanging")
PHASE_COLOURS = [
    "#4f8cff", "#22a06b", "#d97706", "#a855f7", "#ec4899", "#14b8a6", "#64748b",
]


def _text(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def _short(value: str | None, length: int = 10) -> str:
    return value[:length] if value else ""


def _file_phase(files: list[dict], tasks: list[dict], provisioning: list[dict]) -> dict:
    """Map path -> (phase id/name/order, first task order, provisioned)."""
    by_path: dict[str, dict] = {}
    for entry in provisioning:
        phase = entry.get("phase") or {}
        by_path[entry.get("path")] = {
            "phase_id": phase.get("id"),
            "phase_name": phase.get("name"),
            "phase_order": 0,
            "plan_order": None,
            "provisioned": True,
        }
    for task in tasks:
        for target in task["target"]["files"]:
            path = target["path"]
            phase = task.get("phase") or {}
            current = by_path.setdefault(path, {
                "phase_id": phase.get("id"),
                "phase_name": phase.get("name"),
                "phase_order": phase.get("order", 0),
                "plan_order": task["order"],
                "provisioned": False,
            })
            if current.get("plan_order") is None:
                current["plan_order"] = task["order"]
                current["phase_id"] = phase.get("id")
                current["phase_name"] = phase.get("name")
                current["phase_order"] = phase.get("order", 0)
    return by_path


def _graph(files: list[dict], file_meta: dict, tasks: list[dict], cut_edges: int = 0) -> dict:
    paths = [f["path"] for f in files if not f.get("is_binary")]
    path_set = set(paths)
    adjacency: dict[str, list[str]] = {path: [] for path in paths}
    edge_list: list[tuple[str, str]] = []
    for entry in files:
        source = entry["path"]
        if source not in adjacency:
            continue
        for imported in entry.get("imports", []):
            target = imported.get("resolved_path")
            if target and target in path_set and target != source and target not in adjacency[source]:
                adjacency[source].append(target)
                edge_list.append((source, target))

    layers: dict[str, int] = {}

    def layer(path: str, seen: frozenset[str]) -> int:
        if path in layers:
            return layers[path]
        if path in seen:
            return 0
        deps = adjacency.get(path, [])
        value = 0 if not deps else 1 + max(layer(dep, seen | {path}) for dep in deps)
        layers[path] = value
        return value

    for path in paths:
        layer(path, frozenset())

    cycles: list[tuple[str, str]] = []
    colour: dict[str, int] = {}

    def visit(path: str) -> None:
        colour[path] = 1
        for dep in adjacency.get(path, []):
            state = colour.get(dep, 0)
            if state == 0:
                visit(dep)
            elif state == 1:
                cycles.append((path, dep))
        colour[path] = 2

    for path in paths:
        if colour.get(path, 0) == 0:
            visit(path)

    by_layer: dict[int, list[str]] = {}
    for path in paths:
        by_layer.setdefault(layers[path], []).append(path)
    for group in by_layer.values():
        group.sort()

    task_by_path: dict[str, list[str]] = {}
    for task in tasks:
        for target in task["targets"]:
            task_by_path.setdefault(target["path"], []).append(task["id"])

    node_width, node_height, gap_x, gap_y = 208, 46, 252, 66
    positions: dict[str, tuple[int, int]] = {}
    max_rows = 1
    for index, members in sorted(by_layer.items()):
        max_rows = max(max_rows, len(members))
        for row, path in enumerate(members):
            positions[path] = (40 + index * gap_x, 34 + row * gap_y)

    width = 80 + max(layers.values(), default=0) * gap_x + node_width
    height = 80 + max_rows * gap_y
    nodes = []
    for path in paths:
        meta = file_meta.get(path, {})
        order = layers[path]
        task_ids = task_by_path.get(path, [])
        nodes.append({
            "path": path,
            "label": path.rsplit("/", 1)[-1],
            "x": positions[path][0],
            "y": positions[path][1],
            "width": node_width,
            "height": node_height,
            "layer": order,
            "phaseId": meta.get("phase_id"),
            "phaseName": meta.get("phase_name"),
            "phaseOrder": meta.get("phase_order", 0),
            "planOrder": meta.get("plan_order"),
            "provisioned": bool(meta.get("provisioned")),
            "tasks": task_ids,
        })
    cycle_set = set(cycles)
    edges = [{
        "from": source, "to": target, "cycle": (source, target) in cycle_set,
    } for source, target in edge_list]
    return {
        "nodes": nodes,
        "edges": edges,
        "width": width,
        "height": height,
        "cycles": [{"from": a, "to": b} for a, b in cycles],
        "cutEdges": cut_edges,
    }


def build_payload(repo: str, variant: str) -> dict:
    extraction = build_manifest(repo)
    plan = build_plan(extraction)
    issues = [issue.as_dict() for issue in validate_plan(plan, extraction)]
    manifest = extraction.manifest
    file_meta = _file_phase(manifest["files"], plan["tasks"], plan["provisioning"])

    warnings = []
    for warning in manifest.get("warnings", []):
        warnings.append({"source": "manifest", **warning})
    for warning in plan.get("warnings", []):
        warnings.append({"source": "plan", **warning})

    tasks = []
    for task in plan["tasks"]:
        targets = []
        for target in task["target"]["files"]:
            path = target["path"]
            ref = target["source_ref"]
            blob = extraction.blobs.get(path, b"")
            targets.append({
                "path": path,
                "mode": target.get("mode"),
                "startLine": ref.get("start_line"),
                "endLine": ref.get("end_line"),
                "startByte": ref.get("start_byte"),
                "endByte": ref.get("end_byte"),
                "container": target.get("container"),
                "symbols": target.get("symbols", []),
                "targetCode": _text(blob[ref.get("start_byte", 0):ref.get("end_byte", 0)]),
                "expectedCode": _text(blob[:ref.get("end_byte", 0)]),
                "highlightStart": ref.get("start_line", 1),
                "highlightEnd": ref.get("end_line", 1),
                "expectedLines": _text(blob[:ref.get("end_byte", 0)]).count("\n")
                + (1 if blob[:ref.get("end_byte", 0)] and not blob[:ref.get("end_byte", 0)].endswith(b"\n") else 0),
                "directives": parsers.directives(
                    next(f for f in extraction.manifest["files"] if f["path"] == path)["language"],
                    blob[:ref.get("end_byte", 0)],
                ),
            })
        tasks.append({
            "id": task["id"],
            "order": task["order"],
            "title": task.get("title"),
            "kind": task.get("kind"),
            "phase": task.get("phase"),
            "dependsOn": task.get("depends_on", []),
            "unlocks": task.get("unlocks", []),
            "confidence": task.get("confidence", {}),
            "targets": targets,
            "tier": task.get("pass", {}).get("tier"),
            "milestoneId": task.get("pass", {}).get("milestone_id"),
            "checks": task.get("pass", {}).get("checks", []),
            "teaching": task.get("teaching", {}),
            "size": task.get("size", {}),
        })

    commit_by_sha = {entry["sha"]: entry for entry in manifest.get("commit_summaries", [])}
    timeline = []
    for entry in manifest["files"]:
        history = entry.get("history") or {}
        if not history.get("first_add_commit"):
            continue
        commit = commit_by_sha.get(history["first_add_commit"], {})
        groups = []
        for group in history.get("commit_groups", []):
            groups.append({
                "commit": group.get("commit"),
                "subject": group.get("subject") or (commit_by_sha.get(group.get("commit")) or {}).get("subject", ""),
                "date": group.get("date"),
                "ranges": group.get("line_ranges", []),
                "added": group.get("added"),
                "deleted": group.get("deleted"),
            })
        meta = file_meta.get(entry["path"], {})
        timeline.append({
            "path": entry["path"],
            "class": entry.get("class"),
            "planOrder": meta.get("plan_order"),
            "provisioned": bool(meta.get("provisioned")),
            "addIndex": history.get("add_index"),
            "firstAddCommit": history.get("first_add_commit"),
            "firstAddDate": history.get("first_add_date"),
            "subject": commit.get("subject", "(unknown commit)"),
            "growth": history.get("growth", "unknown"),
            "commitCount": history.get("commit_count", 0),
            "birthAddedLines": history.get("birth_added_lines", 0),
            "groups": groups,
        })
    timeline.sort(key=lambda item: (item["addIndex"] is None, item["addIndex"], item["path"]))

    milestones = []
    for milestone in plan.get("milestones", []):
        milestones.append({
            "id": milestone.get("id"),
            "afterTaskId": milestone.get("after_task_id"),
            "required": milestone.get("required"),
            "detectedFrom": milestone.get("detected_from"),
            "commands": milestone.get("commands", []),
        })

    provisioning = []
    for entry in plan.get("provisioning", []):
        provisioning.append({
            "path": entry.get("path"),
            "reason": entry.get("reason"),
            "action": entry.get("action"),
            "notRetyped": entry.get("not_retyped"),
            "sha256": (entry.get("source_ref") or {}).get("sha256"),
            "afterTaskId": entry.get("after_task_id"),
            "phase": entry.get("phase"),
        })

    meta = {
        "variant": variant,
        "repo": {
            key: manifest["repo"].get(key)
            for key in ("host", "owner", "name", "default_branch", "head_sha",
                        "head_committed_at", "license_spdx", "is_public")
        },
        "manifestHash": plan.get("manifest_hash"),
        "planId": plan.get("plan_id"),
        "plannerVersion": plan.get("planner_version"),
        "historyTrust": plan.get("history_trust"),
        "generatedAt": plan.get("generated_at"),
        "counts": {
            "files": len(manifest["files"]),
            "tasks": len(tasks),
            "phases": len(plan.get("phases", [])),
            "milestones": len(milestones),
            "provisioning": len(provisioning),
            "warnings": len(warnings),
            "issues": len(issues),
        },
        "stats": plan.get("stats", {}),
        "scope": plan.get("scope", {}),
    }

    return {
        "meta": meta,
        "phases": plan.get("phases", []),
        "tasks": tasks,
        "files": [{
            "path": entry["path"],
            "class": entry.get("class"),
            "role": entry.get("role"),
            "language": entry.get("language"),
            "lines": entry.get("lines"),
            "sizeBytes": entry.get("size_bytes"),
            "phaseId": file_meta.get(entry["path"], {}).get("phase_id"),
            "phaseName": file_meta.get(entry["path"], {}).get("phase_name"),
            "planOrder": file_meta.get(entry["path"], {}).get("plan_order"),
            "provisioned": bool(file_meta.get(entry["path"], {}).get("provisioned")),
            "imports": [{
                "raw": item.get("raw"),
                "resolved": item.get("resolved_path"),
            } for item in entry.get("imports", [])],
        } for entry in manifest["files"]],
        "graph": _graph(manifest["files"], file_meta, tasks,
                        int(plan.get("stats", {}).get("cycle_edges_cut", 0))),
        "timeline": timeline,
        "provisioning": provisioning,
        "milestones": milestones,
        "warnings": warnings,
        "issues": issues,
        "commits": manifest.get("commit_summaries", []),
        "phaseColours": PHASE_COLOURS,
    }


def render_html(payload: dict) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    title = f"aicore plan viewer · {payload['meta']['variant']}"
    return HTML_TEMPLATE.replace("__TITLE__", title).replace("__DATA__", data)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #f6f7fb;
  --panel: #ffffff;
  --panel-2: #eef2f8;
  --text: #172033;
  --muted: #5c677d;
  --border: #d5dce8;
  --accent: #2457d6;
  --accent-soft: #e4ecff;
  --code-bg: #0f172a;
  --code-text: #e6edf7;
  --code-hl: #253b63;
  --good: #18794e;
  --warn: #a15c00;
  --bad: #b42318;
  --shadow: 0 8px 28px rgba(20, 32, 60, .08);
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1220;
    --panel: #121b2c;
    --panel-2: #182338;
    --text: #e6edf7;
    --muted: #9ca9bf;
    --border: #2a3852;
    --accent: #7aa2ff;
    --accent-soft: #1c2d4f;
    --code-bg: #070d18;
    --code-text: #dbe6f5;
    --code-hl: #263a5e;
    --good: #4ade80;
    --warn: #fbbf24;
    --bad: #f87171;
    --shadow: 0 8px 28px rgba(0, 0, 0, .3);
  }
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
h1, h2, h3, h4 { line-height: 1.25; margin: 0; }
h1 { font-size: 22px; }
h2 { font-size: 17px; }
h3 { font-size: 14px; }
h4 { font-size: 13px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
p { margin: 6px 0; }
a { color: var(--accent); }
code, pre, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; }
code { font-size: 12px; background: var(--panel-2); border: 1px solid var(--border); border-radius: 5px; padding: 1px 5px; overflow-wrap: anywhere; }
pre { margin: 0; }
.wrap { max-width: 1500px; margin: 0 auto; padding: 18px; }
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); }
.pad { padding: 16px; }
.muted { color: var(--muted); }
.small { font-size: 12px; }
.tiny { font-size: 11px; }
.row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.spread { justify-content: space-between; }
.badge {
  display: inline-flex; align-items: center; gap: 4px;
  border: 1px solid var(--border); background: var(--panel-2); color: var(--text);
  border-radius: 999px; padding: 2px 9px; font-size: 11px; white-space: nowrap;
}
.badge.good { color: var(--good); border-color: color-mix(in srgb, var(--good) 40%, var(--border)); }
.badge.warn { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 40%, var(--border)); }
.badge.bad { color: var(--bad); border-color: color-mix(in srgb, var(--bad) 40%, var(--border)); }
.badge.accent { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 40%, var(--border)); background: var(--accent-soft); }
.hash { font-size: 11px; overflow-wrap: anywhere; }
header.hero { padding: 20px; margin-bottom: 14px; }
.hero-grid { display: grid; grid-template-columns: minmax(260px, 2fr) minmax(260px, 1.4fr); gap: 18px; }
.kv { display: grid; grid-template-columns: 150px 1fr; gap: 5px 12px; align-items: baseline; }
.kv dt { color: var(--muted); font-size: 12px; }
.kv dd { margin: 0; overflow-wrap: anywhere; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(84px, 1fr)); gap: 8px; }
.stat { background: var(--panel-2); border: 1px solid var(--border); border-radius: 9px; padding: 9px 10px; }
.stat b { display: block; font-size: 20px; line-height: 1.1; }
.stat span { color: var(--muted); font-size: 11px; }
.layout { display: grid; grid-template-columns: 360px minmax(0, 1fr); gap: 14px; align-items: start; }
.sidebar { position: sticky; top: 10px; max-height: calc(100vh - 20px); overflow: auto; }
.sidebar .pad { padding: 12px; }
.phase-head { display: flex; justify-content: space-between; gap: 8px; margin: 14px 4px 6px; padding-top: 8px; border-top: 1px solid var(--border); }
.phase-head:first-child { border-top: 0; margin-top: 0; padding-top: 0; }
.phase-dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; margin-right: 6px; vertical-align: middle; }
.task-btn {
  width: 100%; text-align: left; border: 1px solid transparent; background: transparent;
  color: var(--text); border-radius: 8px; padding: 7px 8px; margin: 2px 0; cursor: pointer;
  font: inherit;
}
.task-btn:hover { background: var(--panel-2); }
.task-btn.active { background: var(--accent-soft); border-color: color-mix(in srgb, var(--accent) 45%, var(--border)); }
.task-btn.locked { opacity: .62; }
.task-btn.file-hit { outline: 2px solid color-mix(in srgb, var(--accent) 55%, transparent); outline-offset: 1px; }
.task-line { display: flex; gap: 7px; align-items: baseline; }
.task-order { color: var(--muted); font-size: 11px; min-width: 24px; font-variant-numeric: tabular-nums; }
.task-title { font-weight: 600; font-size: 13px; }
.task-meta { color: var(--muted); font-size: 11px; margin-left: 31px; overflow-wrap: anywhere; }
.content { display: grid; gap: 14px; min-width: 0; }
.section-title { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; padding: 13px 16px; border-bottom: 1px solid var(--border); }
.section-title h2 { display: flex; align-items: center; gap: 8px; }
.detail-head { padding: 16px; border-bottom: 1px solid var(--border); }
.detail-head h2 { font-size: 20px; margin: 4px 0 7px; }
.meta-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 10px; margin-top: 12px; }
.meta-box { background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }
.meta-box b { display: block; font-size: 11px; color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: .03em; }
.chips { display: flex; gap: 5px; flex-wrap: wrap; }
.chip { border: 1px solid var(--border); background: var(--panel-2); border-radius: 6px; padding: 1px 6px; font-size: 11px; cursor: pointer; color: var(--text); }
.chip:hover { border-color: var(--accent); }
.code-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; padding: 14px 16px 16px; }
.code-card { border: 1px solid var(--border); border-radius: 9px; overflow: hidden; min-width: 0; }
.code-card h3 { padding: 8px 11px; background: var(--panel-2); border-bottom: 1px solid var(--border); font-size: 12px; display: flex; justify-content: space-between; gap: 8px; }
.code-scroll { max-height: 440px; overflow: auto; background: var(--code-bg); color: var(--code-text); }
.code-table { border-collapse: collapse; width: 100%; font-size: 12px; }
.code-table td { vertical-align: top; padding: 0; }
.code-table td.ln { width: 1%; min-width: 42px; padding: 0 9px; text-align: right; color: #7d8ca8; user-select: none; border-right: 1px solid #24314b; font-variant-numeric: tabular-nums; }
.code-table td.src { padding: 0 10px; white-space: pre; tab-size: 4; }
.code-table tr.hl td { background: var(--code-hl); }
.code-table tr.hl td.ln { color: #c8d7f5; }
.code-table tr.directive td.ln { color: #fbbf24; font-weight: 700; }
.empty { padding: 12px 16px; color: var(--muted); font-style: italic; }
.teaching { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; padding: 0 16px 16px; }
.teach-box { background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px; }
.teach-box b { display: block; font-size: 11px; color: var(--muted); margin-bottom: 3px; }
.checks { padding: 0 16px 16px; display: grid; gap: 7px; }
.check { border: 1px solid var(--border); border-radius: 7px; padding: 7px 9px; background: var(--panel-2); font-size: 12px; overflow-wrap: anywhere; }
.graph-wrap { padding: 12px 16px 16px; overflow: auto; }
.graph-svg { width: 100%; min-width: 680px; height: auto; display: block; }
.graph-node { cursor: pointer; }
.graph-node:hover rect { stroke-width: 3; }
.graph-node text { fill: #fff; font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; pointer-events: none; }
.graph-node .sub { font-size: 9.5px; opacity: .85; }
.graph-edge { stroke: var(--muted); stroke-width: 1.4; fill: none; opacity: .7; marker-end: url(#arrow); }
.graph-edge.cycle { stroke: var(--bad); stroke-dasharray: 5 4; stroke-width: 2; marker-end: url(#arrow-bad); }
.legend { display: flex; gap: 10px; flex-wrap: wrap; padding: 0 16px 12px; color: var(--muted); font-size: 11px; }
.timeline { padding: 0 16px 16px; display: grid; gap: 8px; }
.tl-item { border: 1px solid var(--border); border-radius: 8px; padding: 9px 11px; background: var(--panel-2); position: relative; }
.tl-item .when { color: var(--muted); font-size: 11px; }
.tl-groups { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 5px; }
.tl-group { border: 1px solid var(--border); border-radius: 5px; padding: 1px 6px; font-size: 10.5px; background: var(--panel); }
table.data { border-collapse: collapse; width: 100%; font-size: 12px; }
table.data th, table.data td { border-bottom: 1px solid var(--border); padding: 7px 9px; text-align: left; vertical-align: top; }
table.data th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .03em; }
table.data tr:last-child td { border-bottom: 0; }
.sim-controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; padding: 14px 16px; border-bottom: 1px solid var(--border); }
button.action { border: 1px solid var(--accent); background: var(--accent); color: #fff; border-radius: 8px; padding: 7px 13px; font: inherit; font-weight: 600; cursor: pointer; }
button.action:disabled { opacity: .5; cursor: default; }
button.ghost { border: 1px solid var(--border); background: var(--panel-2); color: var(--text); border-radius: 8px; padding: 7px 13px; font: inherit; cursor: pointer; }
.sim-grid { display: grid; grid-template-columns: minmax(240px, .9fr) minmax(260px, 1.1fr); gap: 12px; padding: 14px 16px 16px; }
.tree { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; background: var(--code-bg); color: var(--code-text); border-radius: 8px; padding: 11px; min-height: 190px; overflow: auto; }
.tree ul { list-style: none; margin: 0; padding-left: 15px; }
.tree > ul { padding-left: 0; }
.tree li { margin: 2px 0; }
.tree .dir { color: #9eb4dd; }
.tree .file { color: #dbe6f5; }
.tree .new { color: #71e6a8; font-weight: 700; }
.sim-status { display: grid; gap: 4px; max-height: 290px; overflow: auto; }
.sim-row { display: flex; gap: 7px; align-items: baseline; padding: 4px 6px; border-radius: 5px; font-size: 11.5px; }
.sim-row.passed { color: var(--good); background: color-mix(in srgb, var(--good) 9%, transparent); }
.sim-row.unlocked { color: var(--accent); }
.sim-row.locked { color: var(--muted); }
.sim-row .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; flex: none; }
.footer { color: var(--muted); font-size: 11px; text-align: center; padding: 20px 10px 8px; }
@media (max-width: 980px) {
  .hero-grid, .layout, .sim-grid { grid-template-columns: 1fr; }
  .sidebar { position: static; max-height: none; }
}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero panel">
    <div class="row spread">
      <div>
        <h1>aicore plan viewer</h1>
        <div class="muted small" id="subtitle"></div>
      </div>
      <div class="row">
        <span class="badge" id="variantBadge"></span>
        <span class="badge" id="issuesBadge"></span>
      </div>
    </div>
    <div class="hero-grid" style="margin-top:16px">
      <dl class="kv" id="metaList"></dl>
      <div class="stats" id="statGrid"></div>
    </div>
    <div class="row" id="warningList" style="margin-top:12px"></div>
    <div class="small" id="issueList" style="margin-top:10px"></div>
  </header>

  <div class="layout">
    <aside class="sidebar panel">
      <div class="pad">
        <div class="row spread">
          <h2>Tasks</h2>
          <span class="muted small" id="taskCount"></span>
        </div>
        <div id="taskList"></div>
      </div>
    </aside>

    <main class="content">
      <section class="panel" id="detailPanel">
        <div class="section-title"><h2>Task detail</h2><span class="muted small" id="selectedTaskLabel"></span></div>
        <div id="taskDetail"></div>
      </section>

      <section class="panel">
        <div class="section-title">
          <h2>Target code and expected partial file</h2>
          <span class="muted small">new lines of the selected task are highlighted in the partial file</span>
        </div>
        <div id="codePanels"></div>
      </section>

      <section class="panel">
        <div class="section-title">
          <h2>Dependency graph</h2>
          <span class="muted small" id="graphSummary"></span>
        </div>
        <div class="legend" id="graphLegend"></div>
        <div class="graph-wrap"><svg class="graph-svg" id="graphSvg" role="img" aria-label="File dependency graph"></svg></div>
      </section>

      <section class="panel">
        <div class="section-title">
          <h2>History timeline</h2>
          <span class="muted small">plan order vs git add order</span>
        </div>
        <div class="timeline" id="timeline"></div>
      </section>

      <section class="panel">
        <div class="section-title"><h2>Provisioning</h2><span class="muted small" id="provSummary"></span></div>
        <div id="provisioning"></div>
      </section>

      <section class="panel">
        <div class="section-title"><h2>Milestones</h2><span class="muted small">consent-gated test execution</span></div>
        <div id="milestones"></div>
      </section>

      <section class="panel">
        <div class="section-title"><h2>Simulate learner</h2><span class="muted small">offline replay of the validated plan; no checking is performed</span></div>
        <div class="sim-controls">
          <button class="action" id="simNext">Next task</button>
          <button class="ghost" id="simReset">Reset</button>
          <span class="muted small" id="simStep"></span>
        </div>
        <div class="sim-grid">
          <div>
            <h4 style="margin:0 0 6px">Workspace tree</h4>
            <div class="tree" id="simTree"></div>
          </div>
          <div>
            <h4 style="margin:0 0 6px">Task states</h4>
            <div class="sim-status" id="simStatus"></div>
          </div>
        </div>
      </section>
    </main>
  </div>
  <div class="footer">Generated from the embedded manifest and plan. No network, no external assets.</div>
</div>

<script type="application/json" id="aicore-data">__DATA__</script>
<script>
"use strict";
const DATA = JSON.parse(document.getElementById("aicore-data").textContent);
const TASKS = DATA.tasks;
const TASKS_BY_ID = new Map(TASKS.map(t => [t.id, t]));
const PHASES = DATA.phases.slice().sort((a, b) => a.order - b.order);
const PHASE_INDEX = new Map(PHASES.map((p, i) => [p.id, i]));
const COLOURS = DATA.phaseColours || ["#64748b"];
const SVG_NS = "http" + "://www.w3.org/2000/svg";
const esc = value => String(value == null ? "" : value).replace(/[&<>"']/g, ch => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[ch]));
const short = (value, n) => value ? String(value).slice(0, n || 10) : "";
const phaseColour = phaseId => COLOURS[(PHASE_INDEX.get(phaseId) || 0) % COLOURS.length];
const fmtDate = value => value ? String(value).replace("T", " ").replace("+00:00", " UTC") : "—";
const taskPath = task => task.targets.length ? task.targets[0].path : "—";
const taskMode = task => task.targets.map(t => t.mode).join(" / ");
const splitLines = value => {
  if (!value) return [];
  const lines = value.split("\\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  return lines;
};

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function renderHeader() {
  const m = DATA.meta, repo = m.repo || {}, c = m.counts || {};
  document.getElementById("subtitle").textContent =
    `${repo.host || ""}/${repo.owner || ""}/${repo.name || ""} · HEAD ${short(repo.head_sha, 12)}`;
  const variant = document.getElementById("variantBadge");
  variant.textContent = `variant: ${m.variant}`;
  variant.className = "badge accent";
  const issues = document.getElementById("issuesBadge");
  issues.textContent = (c.issues || 0) === 0 ? "validators: 0 issues" : `validators: ${c.issues} issues`;
  issues.className = "badge " + ((c.issues || 0) === 0 ? "good" : "bad");
  const rows = [
    ["repo", `${repo.owner || ""}/${repo.name || ""}`],
    ["HEAD", repo.head_sha || "—"],
    ["default branch", repo.default_branch || "—"],
    ["HEAD committed", fmtDate(repo.head_committed_at)],
    ["manifest_hash", m.manifestHash || "—"],
    ["plan_id", m.planId || "—"],
    ["planner_version", m.plannerVersion || "—"],
    ["history_trust", m.historyTrust || "—"],
    ["generated_at", fmtDate(m.generatedAt)],
    ["license", repo.license_spdx || "—"],
  ];
  const meta = document.getElementById("metaList");
  meta.innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd class="mono hash">${esc(v)}</dd>`).join("");
  const stats = [
    ["files", c.files], ["tasks", c.tasks], ["phases", c.phases],
    ["milestones", c.milestones], ["provisioning", c.provisioning],
    ["warnings", c.warnings], ["issues", c.issues],
  ];
  document.getElementById("statGrid").innerHTML = stats.map(([k, v]) =>
    `<div class="stat"><b>${esc(v)}</b><span>${esc(k)}</span></div>`).join("");
  const warnings = document.getElementById("warningList");
  if (!DATA.warnings.length) {
    warnings.innerHTML = `<span class="badge good">no warnings</span>`;
  } else {
    warnings.innerHTML = DATA.warnings.map(w =>
      `<span class="badge warn" title="${esc(w.message)}">${esc(w.source)}: ${esc(w.code || "warning")}</span>`
    ).join("");
    const box = el("div", "small muted");
    box.style.flexBasis = "100%";
    box.textContent = DATA.warnings.map(w => `${w.source} ${w.code || ""}: ${w.message}`).join(" · ");
    warnings.appendChild(box);
  }
  const issueBox = document.getElementById("issueList");
  if (!DATA.issues.length) {
    issueBox.innerHTML = `<span class="badge good">validator issues: 0</span>`;
  } else {
    issueBox.innerHTML = `<div class="badge bad" style="margin-bottom:5px">validator issues: ${esc(DATA.issues.length)}</div>` +
      `<div class="checks" style="padding:0">` + DATA.issues.map(issue =>
        `<div class="check"><b>${esc(issue.code)}</b> ${esc(issue.message)}` +
        (issue.path ? ` <span class="muted">path=${esc(issue.path)}</span>` : "") +
        (issue.task_id ? ` <span class="muted">task=${esc(issue.task_id)}</span>` : "") + `</div>`
      ).join("") + `</div>`;
  }
}

function renderTaskList() {
  const list = document.getElementById("taskList");
  list.innerHTML = "";
  document.getElementById("taskCount").textContent = `${TASKS.length} tasks`;
  PHASES.forEach(phase => {
    const members = TASKS.filter(t => t.phase && t.phase.id === phase.id);
    const head = el("div", "phase-head");
    head.innerHTML = `<div><span class="phase-dot" style="background:${phaseColour(phase.id)}"></span>` +
      `<b>${esc(phase.name)}</b> <span class="muted tiny">${esc(phase.id)}</span></div>` +
      `<span class="muted tiny">${members.length} task${members.length === 1 ? "" : "s"}</span>`;
    list.appendChild(head);
    if (!members.length) {
      list.appendChild(el("div", "muted small", "No tasks in this phase."));
      return;
    }
    members.forEach(task => {
      const button = el("button", "task-btn");
      button.type = "button";
      button.dataset.taskId = task.id;
      button.dataset.path = taskPath(task);
      button.innerHTML = `<div class="task-line"><span class="task-order">#${esc(task.order)}</span>` +
        `<span class="task-title">${esc(task.title)}</span></div>` +
        `<div class="task-meta"><span class="mono">${esc(task.id)}</span> · ${esc(taskPath(task))} · ${esc(task.tier)}` +
        `${task.milestoneId ? " · milestone" : ""}</div>`;
      button.addEventListener("click", () => selectTask(task.id));
      list.appendChild(button);
    });
  });
}

let selectedTaskId = TASKS.length ? TASKS[0].id : null;

function selectTask(id) {
  if (!TASKS_BY_ID.has(id)) return;
  selectedTaskId = id;
  document.querySelectorAll(".task-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.taskId === id);
    btn.setAttribute("aria-expanded", btn.dataset.taskId === id ? "true" : "false");
  });
  renderTaskDetail(TASKS_BY_ID.get(id));
  renderCode(TASKS_BY_ID.get(id));
}

function selectFile(path) {
  const matches = TASKS.filter(task => task.targets.some(target => target.path === path));
  if (matches.length) selectTask(matches[0].id);
  document.querySelectorAll(".task-btn").forEach(btn => {
    btn.classList.toggle("file-hit", btn.dataset.path === path);
  });
}

function renderTaskDetail(task) {
  const detail = document.getElementById("taskDetail");
  document.getElementById("selectedTaskLabel").textContent = `${task.id} · order ${task.order}`;
  const conf = task.confidence || {};
  const deps = task.dependsOn.map(id => `<button class="chip" data-select="${esc(id)}">${esc(id)}</button>`).join("") || `<span class="muted">none</span>`;
  const unlocks = task.unlocks.map(id => `<button class="chip" data-select="${esc(id)}">${esc(id)}</button>`).join("") || `<span class="muted">none</span>`;
  const symbols = task.targets.flatMap(t => t.symbols || []);
  const checks = task.checks.map(check => {
    const bits = Object.entries(check).filter(([k]) => k !== "type")
      .map(([k, v]) => `${k}=${typeof v === "string" ? short(v, 24) : JSON.stringify(v)}`);
    return `<div class="check"><b>${esc(check.type)}</b> <span class="muted">${esc(bits.join(" · "))}</span></div>`;
  }).join("") || `<div class="muted">No checks.</div>`;
  const milestone = DATA.milestones.find(m => m.id === task.milestoneId);
  const milestoneText = milestone
    ? `<div class="check"><b>milestone ${esc(milestone.id)}</b> after this task · ` +
      milestone.commands.map(c => `<code>${esc(c.command)}</code>`).join(" ") + `</div>`
    : "";
  const teaching = task.teaching || {};
  const teachBox = (label, value) =>
    `<div class="teach-box"><b>${esc(label)}</b>${esc(value || "(empty placeholder)")}</div>`;
  detail.innerHTML = `
    <div class="detail-head">
      <div class="row">
        <span class="badge accent">#${esc(task.order)}</span>
        <span class="badge">${esc(task.kind)}</span>
        <span class="badge ${task.tier === "milestone" ? "warn" : "good"}">tier: ${esc(task.tier)}</span>
        ${task.milestoneId ? `<span class="badge warn">milestone ${esc(task.milestoneId)}</span>` : ""}
      </div>
      <h2>${esc(task.title)}</h2>
      <div class="muted">${esc(task.phase ? task.phase.name + " · " + task.phase.id : "no phase")} · ${esc(taskPath(task))}</div>
      <div class="meta-grid">
        <div class="meta-box"><b>id</b><span class="mono">${esc(task.id)}</span></div>
        <div class="meta-box"><b>file / lines</b><span class="mono">${esc(task.targets.map(t => `${t.path}:${t.startLine}-${t.endLine}`).join(", "))}</span></div>
        <div class="meta-box"><b>mode</b><span class="mono">${esc(taskMode(task))}</span></div>
        <div class="meta-box"><b>size</b>${esc((task.size.lines || 0) + " lines · " + (task.size.bytes || 0) + " bytes · " + (task.size.symbols || 0) + " symbols")}</div>
        <div class="meta-box"><b>confidence</b>${esc(`overall ${conf.overall ?? "—"} · order ${conf.ordering ?? "—"} · split ${conf.splitting ?? "—"} · teaching ${conf.teaching ?? "—"}`)}</div>
        <div class="meta-box"><b>symbols</b>${symbols.length ? symbols.map(s => `<code>${esc(s.name)}</code>`).join(" ") : `<span class="muted">none</span>`}</div>
      </div>
      <div class="meta-grid">
        <div class="meta-box"><b>depends_on</b><div class="chips">${deps}</div></div>
        <div class="meta-box"><b>unlocks</b><div class="chips">${unlocks}</div></div>
      </div>
    </div>
    <div style="padding:14px 16px 0"><h4>Pass checks</h4><div class="checks" style="padding:7px 0 0">${checks}${milestoneText}</div></div>
    <div style="padding:0 16px 4px"><h4>Teaching fields (deterministic placeholders in this prototype)</h4></div>
    <div class="teaching">
      ${teachBox("goal", teaching.goal)}
      ${teachBox("why_here", teaching.why_here)}
      ${teachBox("history_note", teaching.history_note)}
      ${teachBox("walkthrough", (teaching.walkthrough || []).join(" / "))}
      ${teachBox("senior_tradeoffs", (teaching.senior_tradeoffs || []).join(" / "))}
    </div>`;
  detail.querySelectorAll("[data-select]").forEach(button => {
    button.addEventListener("click", () => selectTask(button.dataset.select));
  });
}

function codeTable(lines, firstLine, highlightStart, highlightEnd, directiveLines) {
  const directives = directiveLines || new Set();
  const rows = lines.map((line, index) => {
    const number = firstLine + index;
    const highlight = highlightStart != null && highlightEnd != null &&
      number >= highlightStart && number <= highlightEnd;
    const directive = directives.has(number);
    const classes = [highlight ? "hl" : "", directive ? "directive" : ""].filter(Boolean).join(" ");
    return `<tr${classes ? ` class="${classes}"` : ""}><td class="ln"${directive ? ' title="directive comment"' : ""}>${number}${directive ? " D" : ""}</td><td class="src">${esc(line) || " "}</td></tr>`;
  }).join("");
  return `<table class="code-table"><tbody>${rows || `<tr><td class="ln">—</td><td class="src muted">(empty file)</td></tr>`}</tbody></table>`;
}

function renderCode(task) {
  const holder = document.getElementById("codePanels");
  holder.innerHTML = "";
  task.targets.forEach(target => {
    const grid = el("div", "code-grid");
    grid.style.padding = "0";
    const targetLines = splitLines(target.targetCode);
    const expectedLines = splitLines(target.expectedCode);
    const directiveLines = new Set((target.directives || []).map(item => item.line));
    const targetDirectiveLines = new Set([...directiveLines].filter(
      line => line >= (target.startLine || 1) && line <= (target.endLine || 0)));
    const badge = count => count
      ? `<span class="badge warn">${count} directive${count === 1 ? "" : "s"}</span>`
      : "";
    const targetCard = el("div", "code-card");
    targetCard.innerHTML = `<h3><span>Target slice · ${esc(target.path)}</span>` +
      `<span class="muted">lines ${esc(target.startLine)}–${esc(target.endLine)} · ${esc(target.mode)} ${badge(targetDirectiveLines.size)}</span></h3>` +
      `<div class="code-scroll">${codeTable(targetLines, target.startLine || 1, null, null, targetDirectiveLines)}</div>`;
    const expectedCard = el("div", "code-card");
    expectedCard.innerHTML = `<h3><span>Expected partial file · ${esc(target.path)}</span>` +
      `<span class="muted">lines 1–${esc(target.endLine)} ${badge(directiveLines.size)}</span></h3>` +
      `<div class="code-scroll">${codeTable(expectedLines, 1, target.highlightStart, target.highlightEnd, directiveLines)}</div>`;
    grid.append(targetCard, expectedCard);
    holder.appendChild(grid);
  });
}

function renderGraph() {
  const svg = document.getElementById("graphSvg");
  const graph = DATA.graph;
  svg.setAttribute("viewBox", `0 0 ${graph.width} ${graph.height}`);
  svg.innerHTML = "";
  const defs = document.createElementNS(SVG_NS, "defs");
  defs.innerHTML = `
    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor"></path></marker>
    <marker id="arrow-bad" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="var(--bad)"></path></marker>`;
  svg.appendChild(defs);
  const positions = new Map(graph.nodes.map(node => [node.path, node]));
  graph.edges.forEach(edge => {
    const from = positions.get(edge.from), to = positions.get(edge.to);
    if (!from || !to) return;
    const x1 = from.x, y1 = from.y + from.height / 2;
    const x2 = to.x + to.width, y2 = to.y + to.height / 2;
    const mid = (x1 + x2) / 2;
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", `M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`);
    path.setAttribute("class", "graph-edge" + (edge.cycle ? " cycle" : ""));
    path.setAttribute("color", "var(--muted)");
    const title = document.createElementNS(SVG_NS, "title");
    title.textContent = `${edge.from} imports ${edge.to}` + (edge.cycle ? " (cycle)" : "");
    path.appendChild(title);
    svg.appendChild(path);
  });
  graph.nodes.forEach(node => {
    const group = document.createElementNS(SVG_NS, "g");
    group.setAttribute("class", "graph-node");
    group.setAttribute("transform", `translate(${node.x} ${node.y})`);
    group.setAttribute("tabindex", "0");
    group.setAttribute("role", "button");
    group.dataset.path = node.path;
    const rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("width", node.width);
    rect.setAttribute("height", node.height);
    rect.setAttribute("rx", 8);
    rect.setAttribute("fill", node.provisioned ? "var(--muted)" : phaseColour(node.phaseId));
    rect.setAttribute("stroke", "var(--border)");
    rect.setAttribute("stroke-width", "1.5");
    const title = document.createElementNS(SVG_NS, "title");
    title.textContent = `${node.path} · ${node.phaseName || "no phase"}` +
      (node.planOrder ? ` · plan #${node.planOrder}` : node.provisioned ? " · provisioned" : "");
    rect.appendChild(title);
    const label = document.createElementNS(SVG_NS, "text");
    label.setAttribute("x", 10);
    label.setAttribute("y", 18);
    label.textContent = node.label.length > 27 ? node.label.slice(0, 26) + "…" : node.label;
    const sub = document.createElementNS(SVG_NS, "text");
    sub.setAttribute("x", 10);
    sub.setAttribute("y", 34);
    sub.setAttribute("class", "sub");
    sub.textContent = (node.planOrder ? `plan #${node.planOrder}` : node.provisioned ? "provisioned" : "no task") +
      ` · ${node.phaseName || "—"}`;
    group.append(rect, label, sub);
    group.addEventListener("click", () => selectFile(node.path));
    group.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectFile(node.path);
      }
    });
    svg.appendChild(group);
  });
  document.getElementById("graphSummary").textContent =
    `${graph.nodes.length} files · ${graph.edges.length} import edges · ` +
    `${graph.cycles.length} cycle back-edge${graph.cycles.length === 1 ? "" : "s"} · ` +
    `${graph.cutEdges || 0} cut edge${graph.cutEdges === 1 ? "" : "s"}`;
  const legend = document.getElementById("graphLegend");
  legend.innerHTML = PHASES.map(phase =>
    `<span><span class="phase-dot" style="background:${phaseColour(phase.id)}"></span>${esc(phase.name)}</span>`
  ).join("") + `<span><span class="phase-dot" style="background:var(--bad)"></span>cycle / back edge</span>`;
}

function renderTimeline() {
  const holder = document.getElementById("timeline");
  if (!DATA.timeline.length) {
    holder.innerHTML = `<div class="empty">No history found.</div>`;
    return;
  }
  holder.innerHTML = DATA.timeline.map(item => {
    const plan = item.planOrder ? `plan #${item.planOrder}` : item.provisioned ? "provisioned" : "no task";
    const groups = (item.groups || []).map(group =>
      `<span class="tl-group" title="${esc(group.subject)}">${esc(short(group.commit, 7))} ` +
      `${esc((group.ranges || []).map(r => r.join("–")).join(", "))} · ${esc(group.subject || "")}</span>`).join("");
    return `<div class="tl-item">
      <div class="row spread">
        <div><b class="mono">${esc(item.path)}</b> <span class="badge">${esc(plan)}</span></div>
        <span class="badge ${item.growth === "born_whole" ? "good" : "warn"}">${esc(item.growth)}</span>
      </div>
      <div class="when">git add #${esc(item.addIndex ?? "—")} · ${esc(fmtDate(item.firstAddDate))} · ` +
      `<span class="mono">${esc(short(item.firstAddCommit, 8))}</span> · ${esc(item.subject)}</div>
      <div class="small">${esc(item.commitCount)} commit(s) · birth +${esc(item.birthAddedLines)} line(s)</div>
      <div class="tl-groups">${groups || `<span class="muted tiny">no commit groups</span>`}</div>
    </div>`;
  }).join("");
}

function renderProvisioning() {
  const holder = document.getElementById("provisioning");
  const rows = DATA.provisioning;
  document.getElementById("provSummary").textContent = `${rows.length} file(s) not retyped`;
  if (!rows.length) {
    holder.innerHTML = `<div class="empty">Nothing provisioned.</div>`;
    return;
  }
  holder.innerHTML = `<table class="data"><thead><tr><th>path</th><th>reason</th><th>action</th><th>after task</th><th>sha256</th></tr></thead><tbody>` +
    rows.map(row => `<tr><td class="mono">${esc(row.path)}</td><td>${esc(row.reason)}</td>` +
      `<td>${esc(row.action)}${row.notRetyped ? " · not_retyped" : ""}</td>` +
      `<td class="mono">${esc(row.afterTaskId || "—")}</td><td class="mono hash">${esc(short(row.sha256, 24))}…</td></tr>`).join("") +
    `</tbody></table>`;
}

function renderMilestones() {
  const holder = document.getElementById("milestones");
  if (!DATA.milestones.length) {
    holder.innerHTML = `<div class="empty">No milestones: this variant has no detected test command.</div>`;
    return;
  }
  holder.innerHTML = DATA.milestones.map(m => `<div class="pad" style="border-bottom:1px solid var(--border)">` +
    `<div class="row"><span class="badge warn">${esc(m.id)}</span>` +
    `<span class="badge">after ${esc(m.afterTaskId)}</span>` +
    `<span class="badge ${m.required ? "warn" : ""}">${m.required ? "required" : "optional"}</span></div>` +
    `<p class="small muted">detected from ${esc(m.detectedFrom || "—")}</p>` +
    `<div class="checks" style="padding:0">` + m.commands.map(c =>
      `<div class="check"><b>${esc(c.kind)}</b> <code>${esc(c.command)}</code> <span class="muted">cwd=${esc(c.cwd || ".")} · timeout=${esc(c.timeout_s)}s</span></div>`
    ).join("") + `</div></div>`).join("");
}

const sim = { passed: new Set(), step: 0, last: null };

function taskUnlocked(task) {
  return task.dependsOn.every(id => sim.passed.has(id));
}

function nextTask() {
  return TASKS.find(task => !sim.passed.has(task.id) && taskUnlocked(task)) || null;
}

function renderSimulator() {
  const tree = document.getElementById("simTree");
  const status = document.getElementById("simStatus");
  const next = nextTask();
  document.getElementById("simStep").textContent =
    `step ${sim.step}/${TASKS.length}` + (next ? ` · next: #${next.order} ${next.title}` : " · complete");
  document.getElementById("simNext").disabled = !next;

  const dirs = { name: "", dirs: new Map(), files: [] };
  TASKS.filter(task => sim.passed.has(task.id)).forEach(task => {
    task.targets.forEach(target => {
      const parts = target.path.split("/");
      let node = dirs;
      parts.slice(0, -1).forEach(part => {
        if (!node.dirs.has(part)) node.dirs.set(part, { name: part, dirs: new Map(), files: [] });
        node = node.dirs.get(part);
      });
      const name = parts[parts.length - 1];
      const lineCount = target.highlightEnd || 0;
      const existing = node.files.find(file => file.name === name);
      if (existing) {
        existing.lines = Math.max(existing.lines, lineCount);
        existing.new = existing.new || sim.last === task.id;
      } else {
        node.files.push({ name, lines: lineCount, new: sim.last === task.id });
      }
    });
  });
  function treeHtml(node) {
    let html = `<ul>`;
    for (const dir of [...node.dirs.values()].sort((a, b) => a.name.localeCompare(b.name))) {
      html += `<li><span class="dir">${esc(dir.name)}/</span>${treeHtml(dir)}</li>`;
    }
    for (const file of node.files.sort((a, b) => a.name.localeCompare(b.name))) {
      html += `<li><span class="${file.new ? "new" : "file"}">${esc(file.name)}</span>` +
        ` <span class="muted tiny">${esc(file.lines)} lines</span></li>`;
    }
    return html + `</ul>`;
  }
  tree.innerHTML = (dirs.files.length || dirs.dirs.size) ? treeHtml(dirs) : `<span class="muted">(empty workspace)</span>`;

  status.innerHTML = TASKS.map(task => {
    const state = sim.passed.has(task.id) ? "passed" : taskUnlocked(task) ? "unlocked" : "locked";
    return `<div class="sim-row ${state}" data-sim-task="${esc(task.id)}">` +
      `<span class="dot"></span><span>#${esc(task.order)} ${esc(task.title)}</span>` +
      `<span style="margin-left:auto" class="tiny">${state}</span></div>`;
  }).join("");
  status.querySelectorAll("[data-sim-task]").forEach(row => {
    row.addEventListener("click", () => selectTask(row.dataset.simTask));
  });
}

function stepSimulator() {
  const task = nextTask();
  if (!task) return;
  sim.passed.add(task.id);
  sim.step += 1;
  sim.last = task.id;
  selectTask(task.id);
  renderSimulator();
}

function initSimulator() {
  document.getElementById("simNext").addEventListener("click", stepSimulator);
  document.getElementById("simReset").addEventListener("click", () => {
    sim.passed.clear();
    sim.step = 0;
    sim.last = null;
    renderSimulator();
  });
  renderSimulator();
}

renderHeader();
renderTaskList();
if (selectedTaskId) selectTask(selectedTaskId);
renderGraph();
renderTimeline();
renderProvisioning();
renderMilestones();
initSimulator();
</script>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=VARIANTS, default="good")
    parser.add_argument("--open-path-only", action="store_true",
                        help="print only the absolute output path")
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="aicore-visualize-")
    try:
        repo = build_variant(tmp, args.variant)
        payload = build_payload(repo, args.variant)
        out_dir = HERE / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        output = out_dir / f"{args.variant}.html"
        output.write_text(render_html(payload), encoding="utf-8")
        path = str(output.resolve())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if args.open_path_only:
        print(path)
    else:
        meta = payload["meta"]
        print(f"variant: {args.variant}")
        print(f"repo: {meta['repo']['owner']}/{meta['repo']['name']} @ {_short(meta['repo']['head_sha'], 12)}")
        print(f"tasks: {meta['counts']['tasks']} · phases: {meta['counts']['phases']} "
              f"· milestones: {meta['counts']['milestones']} · issues: {meta['counts']['issues']}")
        print(f"wrote: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
