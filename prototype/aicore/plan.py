"""Deterministic planner, sections 3-5.  No model calls."""

from __future__ import annotations

import bisect
import hashlib
from dataclasses import dataclass, field

from . import parsers
from .manifest import (
    Extraction,
    PLANNER_VERSION,
    byte_range_for_lines,
    line_count,
    line_offsets,
    sha256_hex,
)

ROLE_RANK = {
    "bootstrap": 0,
    "package-init": 1,
    "utility": 2,
    "core": 3,
    "entry": 4,
    "test": 5,
    "doc": 6,
}

PHASES = [
    ("p0", "Bootstrap", "Add the dependency manifest and package marker."),
    ("p1", "Utilities", "Implement the shared utility modules."),
    ("p2", "Core pipeline", "Build the tutorial pipeline node classes."),
    ("p3", "Flow wiring", "Connect the nodes into a PocketFlow flow."),
    ("p4", "CLI entry", "Expose the flow through a command line entry point."),
    ("p5", "Docs", "Document how to run the reconstructed project."),
]

PHASES_JS = [
    ("p0", "Bootstrap", "Add the package manifest and run-critical config."),
    ("p1", "Utilities", "Implement shared libraries and helpers."),
    ("p2", "Core", "Build components, features and server modules."),
    ("p3", "Entry", "Add routes, pages, layouts and CLI entry points."),
    ("p4", "Tests", "Add the test files after the code they exercise."),
    ("p5", "Docs", "Documentation is provisioned by default."),
]

CODE_LANGUAGES = {
    parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx",
    parsers.CSS, parsers.HTML,
}


class PlanRejected(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class FilePlan:
    path: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    container: str | None = None
    oversized: bool = False
    symbols: list[dict] = field(default_factory=list)


def _task_id(path: str, start: int, end: int, kind: str) -> str:
    material = f"{path}\0{start}\0{end}\0{kind}".encode("utf-8")
    return "t_" + hashlib.sha256(material).hexdigest()[:10]


def _file_by_path(manifest: dict) -> dict[str, dict]:
    return {f["path"]: f for f in manifest["files"]}


def _top_level_symbols(file_entry: dict) -> list[dict]:
    return [s for s in file_entry["symbols"] if s.get("parent") is None]


def _slice_lines(data: bytes, start_line: int, end_line: int) -> tuple[int, int]:
    total = line_count(data)
    if total == 0:
        return 0, 0
    return byte_range_for_lines(data, start_line, end_line)


def _line_of_byte(offsets: list[int], byte: int) -> int:
    return max(1, bisect.bisect_right(offsets, byte))


def _chunk_plans(path: str, file_entry: dict, data: bytes, cuts: list[int],
                 containers: dict[int, str], total: int,
                 symbol_list: list[dict] | None = None) -> list[FilePlan]:
    boundaries = [1] + sorted(set(c for c in cuts if 1 < c <= total)) + [total + 1]
    plans: list[FilePlan] = []
    all_symbols = symbol_list if symbol_list is not None else _top_level_symbols(file_entry)
    for index in range(len(boundaries) - 1):
        start_line = boundaries[index]
        end_line = boundaries[index + 1] - 1
        start, end = _slice_lines(data, start_line, end_line)
        contained = [
            s for s in all_symbols
            if s["start_line"] >= start_line and s["end_line"] <= end_line
        ]
        container = containers.get(start_line)
        lines = end_line - start_line + 1
        if lines > 400 and container is None and len(contained) == 1:
            kind = "symbol"
            oversized = True
        else:
            kind = "chunk"
            oversized = False
        plans.append(
            FilePlan(path, kind, start_line, end_line, start, end,
                     container=container, oversized=oversized, symbols=contained)
        )
    return plans


def _generic_symbol_chunks(path: str, file_entry: dict, data: bytes,
                           max_whole: int = 400, min_target: int = 80) -> list[FilePlan]:
    total = line_count(data)
    if total == 0:
        return [FilePlan(path, "file-group", 0, 0, 0, 0)]
    symbols = _top_level_symbols(file_entry)
    if total <= max_whole:
        start, end = _slice_lines(data, 1, total)
        return [FilePlan(path, "file-group", 1, total, start, end,
                         symbols=[s for s in symbols if 1 <= s["start_line"] and s["end_line"] <= total])]

    candidates: list[tuple[int, str | None]] = []
    for symbol in symbols:
        if 1 < symbol["start_line"] <= total:
            candidates.append((symbol["start_line"], None))
        # Large classes/components: cut at method boundaries with append_in.
        if symbol.get("kind") in {"class", "component", "interface"}:
            methods = [
                s for s in file_entry["symbols"]
                if s.get("parent") == symbol.get("name")
                and symbol["start_line"] < s["start_line"] <= symbol["end_line"]
            ]
            span = symbol["end_line"] - symbol["start_line"] + 1
            if span > 400 and len(methods) >= 3:
                for method in methods:
                    if symbol["start_line"] < method["start_line"] <= total:
                        candidates.append((method["start_line"], symbol["name"]))

        # A huge function stays one oversized symbol task if it has no safe
        # inner boundary; this is reported rather than split arbitrarily.
    candidates.sort(key=lambda item: item[0])
    cuts: list[int] = []
    containers: dict[int, str] = {}
    chunk_start = 1
    for line, container in candidates:
        if line <= chunk_start:
            continue
        if line - chunk_start >= min_target:
            cuts.append(line)
            if container:
                containers[line] = container
            chunk_start = line
    plans = _chunk_plans(path, file_entry, data, cuts, containers, total)
    return plans


def _html_regions(data: bytes, result) -> list[dict]:
    regions: list[dict] = []

    def walk(node):
        for child in node.named_children:
            if child.type in {"script_element", "style_element"}:
                start_tag = next((c for c in child.named_children if c.type == "start_tag"), None)
                raw = next((c for c in child.named_children if c.type == "raw_text"), None)
                if raw is not None and raw.end_byte > raw.start_byte:
                    regions.append({
                        "kind": "script" if child.type == "script_element" else "style",
                        "start": raw.start_byte,
                        "end": raw.end_byte,
                        "node": raw,
                    })
            walk(child)

    walk(result)
    return regions


def _html_split(path: str, file_entry: dict, data: bytes,
                max_whole: int = 400, target: int = 200) -> list[FilePlan]:
    total = line_count(data)
    if total <= max_whole:
        start, end = _slice_lines(data, 1, total)
        return [FilePlan(path, "file-group", 1, total, start, end,
                         symbols=[s for s in file_entry["symbols"] if s["end_line"] <= total])]
    result = parsers.tree(parsers.HTML, data)
    offsets = line_offsets(data)
    regions = _html_regions(data, result.root_node)
    candidates: dict[int, str | None] = {}

    def add_candidate(byte: int, container: str | None):
        line = _line_of_byte(offsets, byte)
        if 1 < line <= total:
            candidates.setdefault(line, container)

    # HTML element starts at every depth.
    def walk(node):
        for child in node.named_children:
            if child.type in {"element", "script_element", "style_element"}:
                add_candidate(child.start_byte, None)
            walk(child)

    walk(result.root_node)

    # JS/CSS boundaries inside inline script/style regions.  Top-level nodes
    # are preferred; for a single huge object/IIFE, nested statement/property
    # starts are used too so one task does not span thousands of lines.
    for region in regions:
        raw: bytes = data[region["start"]:region["end"]]
        language = parsers.JAVASCRIPT if region["kind"] == "script" else parsers.CSS
        try:
            inner = parsers.tree(language, raw)
        except ValueError:
            continue
        nested_types = {
            "function_declaration", "lexical_declaration", "variable_declaration",
            "pair", "if_statement", "for_statement", "while_statement",
            "switch_statement", "try_statement", "class_declaration",
        }

        def walk_inner(node):
            for child in node.named_children:
                if child.type in {"comment", "html_comment"}:
                    continue
                if child.type in nested_types or node.type == inner.root_node.type:
                    add_candidate(region["start"] + child.start_byte, region["kind"])
                walk_inner(child)

        walk_inner(inner.root_node)

    cuts: list[int] = []
    containers: dict[int, str] = {}
    chunk_start = 1
    for line in sorted(candidates):
        if line <= chunk_start:
            continue
        if line - chunk_start >= target:
            cuts.append(line)
            container = candidates[line]
            if container:
                containers[line] = container
            chunk_start = line
    return _chunk_plans(path, file_entry, data, cuts, containers, total,
                        symbol_list=file_entry["symbols"])


def split_file(path: str, file_entry: dict, data: bytes, max_whole: int = 400,
               min_target: int = 80) -> list[FilePlan]:
    """Split one file at safe source-order boundaries.

    Python/JS/TS/TSX: top-level declarations, plus method boundaries inside a
    large class/component (``append_in``).  CSS: top-level rules.  HTML:
    element starts plus top-level JS/CSS nodes inside inline script/style.
    A single huge function remains one ``symbol`` task with ``oversized`` set.
    """
    language = file_entry.get("language")
    if language == parsers.HTML:
        return _html_split(path, file_entry, data, max_whole=max_whole)
    return _generic_symbol_chunks(path, file_entry, data, max_whole=max_whole,
                                  min_target=min_target)



def _file_role_rank(path: str, file_entry: dict) -> int:
    if path.rsplit("/", 1)[-1] == "__init__.py":
        return ROLE_RANK["package-init"]
    return ROLE_RANK.get(file_entry.get("role", "unknown"), 3)


def _phase_for(path: str, file_entry: dict, js_profile: bool = False) -> str:
    name = path.rsplit("/", 1)[-1]
    if name in {"__init__.py"} or path in {
        "requirements.txt", "package.json", "tsconfig.json", "jsconfig.json",
        "pyproject.toml", "Cargo.toml", "go.mod",
    } or name.startswith(("next.config.", "postcss.config.", "tailwind.config.")):
        return "p0"
    if file_entry.get("role") == "test" or "/tests/" in path or "/test/" in path:
        return "p4" if js_profile else "p2"
    if js_profile:
        if path.startswith(("src/lib/", "src/utils/", "src/hooks/", "scripts/", "card/lib/")):
            return "p1"
        if path.startswith("card/render/"):
            return "p2"
        if path.startswith(("src/app/", "src/pages/", "cli/", "card/")) or name in {"index.html", "index.tsx", "index.ts", "main.ts", "main.js"}:
            base = name.split(".", 1)[0]
            if path.startswith(("cli/", "card/")) or base in {
                "page", "layout", "template", "loading", "error", "global-error",
                "not-found", "default", "route", "middleware",
            } or name == "index.html":
                return "p3"
        return "p2"
    if path.startswith("utils/") or file_entry.get("role") == "utility":
        return "p1"
    if path == "nodes.py" or file_entry.get("role") == "core" and name not in {"flow.py"}:
        return "p2"
    if name == "flow.py":
        return "p3"
    if file_entry.get("role") == "entry":
        return "p4"
    if file_entry.get("class") == "doc":
        return "p5"
    return "p2"


def build_graph(authorable: list[str], by_path: dict[str, dict]) -> tuple[dict[str, set[str]], list[dict]]:
    """Hard edges dependent -> dependency, plus language/framework conventions."""
    graph: dict[str, set[str]] = {path: set() for path in authorable}
    warnings: list[dict] = []
    authorable_set = set(authorable)
    for path in authorable:
        entry = by_path[path]
        for imp in entry["imports"]:
            resolved = imp.get("resolved_path")
            if resolved and resolved in authorable_set and resolved != path:
                graph[path].add(resolved)
    # Every module in a package needs the package marker first.
    for path in authorable:
        if path.endswith("/__init__.py"):
            package = path[: -len("__init__.py")]
            for other in authorable:
                if other != path and other.startswith(package) and "/" not in other[len(package):]:
                    graph[other].add(path)
    # Next.js: page/route -> nearest layout -> parent layout.  This is the
    # section 3.2 convention edge; the import graph already covers components.
    layouts: list[str] = []
    for path in authorable:
        if "/app/" in path or path.startswith("app/"):
            base = path.rsplit("/", 1)[-1].split(".", 1)[0]
            if base == "layout":
                layouts.append(path)
    layouts.sort(key=lambda p: (p.count("/"), p))
    for path in authorable:
        if not ("/app/" in path or path.startswith("app/")):
            continue
        base = path.rsplit("/", 1)[-1].split(".", 1)[0]
        if ".test." in path or ".spec." in path:
            continue
        if base not in {"page", "route", "template", "loading", "error", "global-error", "not-found", "default", "layout"}:
            continue
        directory = path.rsplit("/", 1)[0]
        candidates = [l for l in layouts if directory == l.rsplit("/", 1)[0] or directory.startswith(l.rsplit("/", 1)[0] + "/")]
        if candidates:
            nearest = max(candidates, key=lambda l: len(l))
            if nearest != path:
                graph[path].add(nearest)
    return graph, warnings


def _strongly_connected(nodes: list[str], graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for dep in sorted(graph[node]):
            if dep not in indices:
                visit(dep)
                low[node] = min(low[node], low[dep])
            elif dep in on_stack:
                low[node] = min(low[node], indices[dep])
        if low[node] == indices[node]:
            component: list[str] = []
            while True:
                item = stack.pop()
                on_stack.remove(item)
                component.append(item)
                if item == node:
                    break
            components.append(sorted(component))

    for node in sorted(nodes):
        if node not in indices:
            visit(node)
    return components


def break_cycles(nodes: list[str], graph: dict[str, set[str]], by_path: dict[str, dict]) -> tuple[dict[str, set[str]], list[dict]]:
    """Drop lowest-priority edge until each SCC is a singleton.

    Priority follows section 3.3: dynamic edges first, then edges with fewer
    references, then the dependency added later.  PocketFlow is acyclic; this
    is still implemented so the validator is not vacuous.
    """
    warnings: list[dict] = []
    result = {node: set(deps) for node, deps in graph.items()}

    def is_acyclic() -> bool:
        return all(len(c) == 1 for c in _strongly_connected(nodes, result))

    guard = 0
    while not is_acyclic() and guard < 1000:
        guard += 1
        components = [c for c in _strongly_connected(nodes, result) if len(c) > 1]
        component = components[0]
        candidates: list[tuple[tuple, str, str]] = []
        for dependent in component:
            for dep in result[dependent]:
                if dep not in component:
                    continue
                entry = by_path[dependent]
                dynamic = any(
                    i.get("kind") == "dynamic" and i.get("resolved_path") == dep
                    for i in entry["imports"]
                )
                refs = sum(1 for i in entry["imports"] if i.get("resolved_path") == dep)
                dep_add = by_path[dep]["history"].get("add_index", 0)
                priority = (0 if dynamic else 1, refs, -dep_add, dependent, dep)
                candidates.append((priority, dependent, dep))
        if not candidates:
            break
        _, dependent, dep = min(candidates)
        result[dependent].discard(dep)
        warnings.append({
            "code": "cycle_break",
            "edge": {"from": dependent, "to": dep},
            "reason": "SCC acyclic cut (dynamic/ref-count/history priority)",
            "affected_tasks": [],
        })
    return result, warnings


def _dependency_depth(nodes: list[str], graph: dict[str, set[str]]) -> dict[str, int]:
    memo: dict[str, int] = {}

    def depth(node: str, seen: tuple[str, ...] = ()) -> int:
        if node in memo:
            return memo[node]
        if node in seen:
            return 0
        deps = graph.get(node, set())
        value = 0 if not deps else 1 + max(depth(d, seen + (node,)) for d in sorted(deps))
        memo[node] = value
        return value

    for node in nodes:
        depth(node)
    return memo


def base_order(authorable: list[str], graph: dict[str, set[str]], by_path: dict[str, dict]) -> list[str]:
    depths = _dependency_depth(authorable, graph)
    remaining = set(authorable)
    emitted: list[str] = []
    done: set[str] = set()
    while remaining:
        ready = [p for p in remaining if graph[p] <= done]
        if not ready:
            # Should not happen after cycle breaking; fall back to sorted order.
            ready = sorted(remaining)
        ready.sort(key=lambda p: (
            _file_role_rank(p, by_path[p]),
            depths.get(p, 0),
            by_path[p]["history"].get("add_index", 10**9),
            p.encode("utf-8"),
        ))
        chosen = ready[0]
        emitted.append(chosen)
        done.add(chosen)
        remaining.remove(chosen)
    return emitted


def _teaching(path: str, file_entry: dict) -> dict:
    history = file_entry["history"]
    note = (
        f"First added in {history.get('first_add_commit', 'unknown')[:7]} "
        f"(add index {history.get('add_index', '?')}); "
        f"growth={history.get('growth', 'unknown')}."
    )
    return {
        "goal": f"Reproduce {path}.",
        "why_here": "Placeholder teaching text; the deterministic planner writes no model prose.",
        "walkthrough": [],
        "senior_tradeoffs": [],
        "history_note": note,
    }


def build_plan(extraction: Extraction, enable_milestones: bool = True,
               compare_mode: str | None = None) -> dict:
    compare_mode = compare_mode or parsers.DEFAULT_COMPARE_MODE
    manifest = extraction.manifest
    by_path = _file_by_path(manifest)
    authorable = list(extraction.authorable)
    source_files = [f for f in manifest["files"] if f["class"] == "source"]
    authorable_lines = sum(by_path[p]["lines"] for p in authorable)
    if len(manifest["files"]) > 20000:
        raise PlanRejected("E_CAP_FILES", f"{len(manifest['files'])} files exceeds 20,000")
    if len(source_files) > 5000:
        raise PlanRejected("E_CAP_SOURCE", f"{len(source_files)} source files exceeds 5,000")
    if authorable_lines > 300000:
        raise PlanRejected("E_CAP_LINES", f"{authorable_lines} authorable lines exceeds 300,000")
    js_profile = any(f["language"] in {parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx"} for f in source_files)

    graph, graph_warnings = build_graph(authorable, by_path)
    sccs_before = [c for c in _strongly_connected(authorable, graph) if len(c) > 1]
    graph, cycle_warnings = break_cycles(authorable, graph, by_path)
    sccs_after = [c for c in _strongly_connected(authorable, graph) if len(c) > 1]
    ordered_files = base_order(authorable, graph, by_path)
    phase_rank = {f"p{i}": i for i in range(len(PHASES_JS if js_profile else PHASES))}
    phase_by_path: dict[str, str] = {}
    for path in ordered_files:
        static_phase = _phase_for(path, by_path[path], js_profile)
        dep_phases = [phase_by_path[dep] for dep in graph.get(path, set()) if dep in phase_by_path]
        phase_by_path[path] = max([static_phase] + dep_phases, key=lambda p: phase_rank[p])

    # Task plans in file order; chunks stay in source order.
    file_plans: dict[str, list[FilePlan]] = {}
    for path in ordered_files:
        data = extraction.blobs[path]
        file_plans[path] = split_file(path, by_path[path], data)

    phase_objects = {
        pid: {"id": pid, "order": index + 1, "name": name, "goal": goal}
        for index, (pid, name, goal) in enumerate(PHASES_JS if js_profile else PHASES)
    }
    tasks: list[dict] = []
    file_task_ids: dict[str, list[str]] = {}
    task_warnings: list[dict] = list(graph_warnings) + list(cycle_warnings)

    for path in ordered_files:
        file_entry = by_path[path]
        data = extraction.blobs[path]
        phase_id = phase_by_path[path]
        ids: list[str] = []
        for index, fp in enumerate(file_plans[path]):
            task_id = _task_id(fp.path, fp.start_byte, fp.end_byte, fp.kind)
            ids.append(task_id)
            slice_bytes = data[fp.start_byte:fp.end_byte]
            prefix_bytes = data[:fp.end_byte]
            mode = "create" if fp.start_byte == 0 else "append"
            if fp.container:
                mode = "append_in" if fp.start_byte != 0 else "create"
            symbol_dicts = [
                {"name": s["name"], "kind": s["kind"],
                 "start_line": s["start_line"], "end_line": s["end_line"]}
                for s in fp.symbols
            ]
            checks = _checks_for(path, file_entry, fp, data, index == len(file_plans[path]) - 1, compare_mode)
            tasks.append({
                "id": task_id,
                "order": 0,  # filled after all files are known
                "phase": phase_objects[phase_id],
                "title": _title(path, fp, len(file_plans[path])),
                "kind": fp.kind,
                "depends_on": [],  # filled below
                "unlocks": [],
                "target": {
                    "files": [{
                        "path": path,
                        "mode": mode,
                        "source_ref": {
                            "commit": manifest["repo"]["head_sha"],
                            "path": path,
                            "blob_oid": file_entry["blob_oid"],
                            "start_line": fp.start_line,
                            "end_line": fp.end_line,
                            "start_byte": fp.start_byte,
                            "end_byte": fp.end_byte,
                            "sha256": sha256_hex(slice_bytes),
                        },
                        "file_sha256": file_entry["content_sha256"],
                        "expected_prefix_sha256": sha256_hex(prefix_bytes),
                        "container": fp.container,
                        "symbols": symbol_dicts,
                    }]
                },
                "teaching": _teaching(path, file_entry),
                "confidence": _confidence(file_entry),
                "pass": {"tier": "task", "checks": checks, "milestone_id": None},
                "size": {"lines": max(0, fp.end_line - fp.start_line + 1) if data else 0,
                         "bytes": len(slice_bytes), "symbols": len(symbol_dicts)},
            })
        file_task_ids[path] = ids

    # Order is the file order followed by chunk order.
    for index, task in enumerate(tasks, start=1):
        task["order"] = index

    by_id = {task["id"]: task for task in tasks}

    # Dependencies: previous chunk, import dependencies, docs after code.
    p0_paths = {path for path in ordered_files if phase_by_path[path] == "p0"}
    p0_ids = {task["id"] for task in tasks if task["phase"]["id"] == "p0"}
    for path in ordered_files:
        ids = file_task_ids[path]
        for index, task_id in enumerate(ids):
            deps: set[str] = set()
            if index > 0:
                deps.add(ids[index - 1])
            elif path not in p0_paths:
                imported = [
                    file_task_ids[dep_path][-1]
                    for dep_path in sorted(graph.get(path, set()))
                    if dep_path not in p0_paths
                ]
                if imported:
                    deps.update(imported)
                else:
                    deps.update(p0_ids)
            if by_path[path]["class"] == "doc":
                for other_path in reversed(ordered_files):
                    if by_path[other_path]["class"] != "doc":
                        deps = set(file_task_ids[other_path][-1:])
                        break
            by_id[task_id]["depends_on"] = sorted(deps)
    for task in tasks:
        for dep in task["depends_on"]:
            by_id[dep]["unlocks"].append(task["id"])

    # Every parsed source task gets its code-match (or HTML text) check here.
    for task in tasks:
        target = task["target"]["files"][0]
        path = target["path"]
        entry = by_path[path]
        language = entry.get("language")
        checks = task["pass"]["checks"]
        if entry["class"] == "source" and entry.get("parser", {}).get("mode") == "tree-sitter" and entry["lines"] > 0:
            if language != parsers.HTML and not any(c["type"] == "ast_match" for c in checks):
                checks.append({
                    "type": "ast_match", "path": path,
                    "normalizer": _normalizer_for(language),
                    "mode": compare_mode,
                    "expected": "prefix",
                    "prefix_sha256": target["expected_prefix_sha256"],
                })

    provisioning: list[dict] = []
    for entry in manifest["files"]:
        path = entry["path"]
        if path in file_task_ids:
            continue
        reason = entry.get("excluded_reason") or (
            "doc" if entry["class"] == "doc" else
            "config" if entry["class"] == "config" else
            entry.get("role") if entry.get("role") in {"fixture", "example", "agent-instruction", "legal"} else
            "unknown"
        )
        provisioning.append({
            "path": path,
            "action": "materialize",
            "reason": reason,
            "not_retyped": True,
            "source_ref": {
                "commit": manifest["repo"]["head_sha"],
                "path": path,
                "blob_oid": entry["blob_oid"],
                "sha256": entry["content_sha256"],
            },
            "after_task_id": None,
            "phase": {"id": "p0", "name": "Bootstrap"},
        })
    provisioning.sort(key=lambda p: (p["after_task_id"] is not None,
                                     p["after_task_id"] or "", p["path"].encode("utf-8")))

    plan_milestones = (
        _place_milestones(plan_tasks=tasks, by_path=by_path, manifest=manifest)
        if enable_milestones else []
    )

    excluded = _stats_excluded(manifest, set(authorable))
    total_imports = sum(len(f["imports"]) for f in manifest["files"])
    unresolved_imports = sum(1 for f in manifest["files"] for i in f["imports"] if i.get("resolved_path") is None)
    append_in_tasks = sum(
        1 for t in tasks if t["target"]["files"][0].get("mode") == "append_in"
    )
    oversized_tasks = sum(1 for t in tasks if t["kind"] == "symbol")
    split_files = sum(1 for p in file_plans if len(file_plans[p]) > 1)
    plan = {
        "schema_version": "1.0.0",
        "plan_id": None,
        "repo": {
            "owner": manifest["repo"]["owner"],
            "name": manifest["repo"]["name"],
            "url": manifest["repo"]["url"],
            "head_sha": manifest["repo"]["head_sha"],
        },
        "manifest_hash": manifest["manifest_hash"],
        "planner_version": PLANNER_VERSION,
        "generated_at": manifest["repo"].get("head_committed_at") or "2026-11-13T00:00:00Z",
        "history_trust": "unverified",
        "scope": {
            "name": "source+run-critical-config",
            "docs": "provisioned",
            "include_tests": True,
            "include_docs": sorted(p for p in authorable if by_path[p]["class"] == "doc"),
        },
        "phases": list(phase_objects.values()),
        "tasks": tasks,
        "milestones": plan_milestones,
        "provisioning": provisioning,
        "stats": {
            "files": len(authorable),
            "tasks": len(tasks),
            "authorable_lines": authorable_lines,
            "excluded": excluded,
            "phases": len(phase_objects),
            "milestones": len(plan_milestones),
            "compare_mode": compare_mode,
            "source_files": len(source_files),
            "total_files": len(manifest["files"]),
            "split_files": split_files,
            "append_in_tasks": append_in_tasks,
            "oversized_symbol_tasks": oversized_tasks,
            "imports_total": total_imports,
            "imports_unresolved": unresolved_imports,
            "graph_edges": sum(len(v) for v in graph.values()),
            "sccs_before": len(sccs_before),
            "sccs_after": len(sccs_after),
            "cycle_edges_cut": len(cycle_warnings),
        },
        "warnings": (
            [{"code": "W_HISTORY", "message": "history is local-only; GitHub sampling was not run"}]
            + [w for w in task_warnings if w.get("code") != "cycle_break"]
        ),
    }
    for warning in task_warnings:
        if warning.get("code") == "cycle_break":
            plan["warnings"].append(warning)
    plan["warnings"].sort(key=lambda w: (w.get("code", ""), str(w.get("message", ""))))
    repo_id = f"github.com/{plan['repo']['owner']}/{plan['repo']['name']}".lower()
    plan["plan_id"] = "sha256:" + sha256_hex(
        (repo_id + "\0" + plan["repo"]["head_sha"] + "\0" + plan["manifest_hash"] + "\0" + PLANNER_VERSION).encode("utf-8")
    )
    # plan_id calculation deliberately excludes generated_at, so reorder keys
    # to the natural envelope order for readability.
    ordered = {key: plan[key] for key in [
        "schema_version", "plan_id", "repo", "manifest_hash", "planner_version",
        "generated_at", "history_trust", "scope", "phases", "tasks", "milestones",
        "provisioning", "stats", "warnings",
    ]}
    return ordered


def _normalizer_for(language: str) -> str:
    return {
        parsers.PYTHON: "py-tree-sitter-v1",
        parsers.JAVASCRIPT: "js-tree-sitter-v1",
        parsers.TYPESCRIPT: "ts-tree-sitter-v1",
        parsers.TSX: "tsx-tree-sitter-v1",
        parsers.CSS: "css-tree-sitter-v1",
        parsers.HTML: "html-tree-sitter-v1",
    }.get(language, "text-v1")


def _place_milestones(plan_tasks: list[dict], by_path: dict[str, dict], manifest: dict) -> list[dict]:
    """Attach one single-package milestone after the last non-doc task (8.2)."""
    test_commands = manifest.get("tooling", {}).get("test_commands") or []
    if not test_commands:
        return []
    covered = [
        t for t in plan_tasks
        if by_path[t["target"]["files"][0]["path"]]["class"] != "doc"
    ]
    if not covered:
        return []
    last = max(covered, key=lambda t: t["order"])
    milestone = {
        "id": "m1",
        "after_task_id": last["id"],
        "commands": [
            {
                "kind": "test",
                "command": c["command"],
                "cwd": c.get("cwd", "."),
                "timeout_s": 600,
            }
            for c in test_commands
        ],
        "required": True,
        "detected_from": test_commands[0].get("source", "tooling.test_commands"),
    }
    last["pass"]["tier"] = "milestone"
    last["pass"]["milestone_id"] = "m1"
    last["pass"]["checks"].append({"type": "exec", "milestone_id": "m1"})
    return [milestone]


def _checks_for(path: str, entry: dict, fp: FilePlan, data: bytes, final: bool,
                compare_mode: str) -> list[dict]:
    checks: list[dict] = []
    language = entry.get("language")
    if entry["class"] == "source" and entry.get("parser", {}).get("mode") == "tree-sitter":
        if language != parsers.HTML:
            checks.append({
                "type": "ast_match", "path": path,
                "normalizer": _normalizer_for(language),
                "mode": compare_mode,
                "expected": "prefix", "prefix_sha256": sha256_hex(data[:fp.end_byte]),
            })
        else:
            # HTML is the accepted exact-text exception; embedded script/style
            # is still source-ordered and checked as the exact prefix.
            checks.append({
                "type": "text_match", "path": path,
                "expected_prefix_sha256": sha256_hex(data[:fp.end_byte]),
                "encoding": "utf-8",
            })
        expected_directives = parsers.directives(language, data[:fp.end_byte])
        if expected_directives:
            checks.append({
                "type": "directive_match", "path": path,
                "expected": expected_directives,
            })
    else:
        checks.append({
            "type": "text_match", "path": path,
            "expected_prefix_sha256": sha256_hex(data[:fp.end_byte]),
            "encoding": "utf-8",
        })
    if fp.start_byte == fp.end_byte and entry["language"] != "binary":
        checks = [{"type": "file_exists", "path": path},
                  {"type": "file_sha256", "path": path, "sha256": entry["content_sha256"]}]
    elif final and entry["class"] != "source":
        # Byte-exact hash is evidence for text/config tasks.  Code tasks are
        # gated by AST match, because comments/whitespace are not retyped
        # (10.3 decision 7) and a file_sha256 gate would contradict that.
        checks.append({"type": "file_sha256", "path": path, "sha256": entry["content_sha256"]})
    return checks


def _title(path: str, fp: FilePlan, parts: int) -> str:
    if fp.kind == "file-group":
        return f"Write {path}"
    if parts == 1:
        return f"Write {path}"
    if fp.symbols:
        names = ", ".join(s["name"] for s in fp.symbols[:2])
        return f"Write {path} ({names})"
    return f"Write {path} part {fp.start_line}-{fp.end_line}"


def _confidence(entry: dict) -> dict:
    # Section 3.7, then cap at 0.5 because history_trust is unverified.
    ordering = 0.45 * 1.0 + 0.25 * 0.5 + 0.15 * 1.0 + 0.15 * 0.8
    ordering = min(ordering, 0.5)
    splitting = 0.6 if entry.get("parser", {}).get("errors", 0) else 0.8
    return {
        "overall": round((ordering + splitting + 0.5) / 3, 3),
        "ordering": round(ordering, 3),
        "splitting": round(splitting, 3),
        "teaching": 0.0,
    }


def _stats_excluded(manifest: dict, authorable: set[str]) -> dict:
    generated = sum(1 for f in manifest["files"] if f["class"] == "generated")
    docs = sum(1 for f in manifest["files"] if f["class"] == "doc" and f["path"] not in authorable)
    configs = sum(1 for f in manifest["files"] if f["class"] == "config" and f["path"] not in authorable)
    assets = sum(1 for f in manifest["files"] if f["class"] == "asset")
    return {
        "doc_class": docs + generated,
        "of_which_generated_docs": generated,
        "asset": assets,
        "config": configs,
    }
