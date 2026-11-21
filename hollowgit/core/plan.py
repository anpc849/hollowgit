"""Deterministic AST-only planner (works from Manifest JSON alone — no git or blobs on server)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import classify, gitio, parsers
from .manifest import Extraction, PLANNER_VERSION, sha256_hex

ROLE_RANK = {
    "bootstrap": 0,
    "package-init": 1,
    "utility": 2,
    "core": 3,
    "entry": 4,
    "test": 5,
    "doc": 6,
}

PHASES_PY = [
    ("p0", "Bootstrap", "Add the dependency manifest and package marker."),
    ("p1", "Utilities", "Implement shared helper and utility modules."),
    ("p2", "Core", "Build the core application modules and data models."),
    ("p3", "Wiring", "Connect core components into pipelines or workflows."),
    ("p4", "Entry", "Expose the application entry points and CLI."),
    ("p5", "Docs", "Project documentation."),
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
    prefix_sha256: str | None = None
    container: str | None = None
    oversized: bool = False
    symbols: list[dict] = field(default_factory=list)


def _task_id(path: str, start: int, end: int, kind: str) -> str:
    material = f"{path}\0{start}\0{end}\0{kind}".encode("utf-8")
    return "t_" + hashlib.sha256(material).hexdigest()[:10]


def _file_by_path(manifest: dict) -> dict[str, dict]:
    return {f["path"]: f for f in manifest["files"]}


def _top_level_symbols(file_entry: dict) -> list[dict]:
    return [s for s in file_entry.get("symbols", []) if s.get("parent") is None]


def infer_authorable_paths(manifest: dict, include_docs: set[str] | None = None) -> list[str]:
    """Derive authorable file list deterministically from manifest entries alone."""
    authorable: list[str] = []
    for entry in manifest.get("files", []):
        if entry.get("excluded_reason") is not None:
            continue
        if entry.get("is_binary"):
            continue
        if entry.get("language") in {"binary", "unknown"}:
            continue
        if classify.path_is_authorable(
            entry["path"], entry["class"], entry.get("role", "unknown"), include_docs,
        ):
            authorable.append(entry["path"])
    return sorted(authorable)


def split_file_from_manifest(
    path: str,
    file_entry: dict,
    max_whole: int = 400,
    min_target: int = 80,
) -> list[FilePlan]:
    """Split a file using only manifest metadata (cut_points, symbols, size_bytes, lines)."""
    total_lines = int(file_entry.get("lines", 0))
    size_bytes = int(file_entry.get("size_bytes", 0))
    whole_sha = file_entry["content_sha256"]
    language = file_entry.get("language")
    all_symbols = file_entry.get("symbols", [])
    top_symbols = _top_level_symbols(file_entry)

    if total_lines == 0:
        return [FilePlan(path, "file-group", 0, 0, 0, 0, prefix_sha256=whole_sha)]
    if total_lines <= max_whole:
        return [FilePlan(
            path, "file-group", 1, total_lines, 0, size_bytes,
            prefix_sha256=whole_sha,
            symbols=[s for s in top_symbols if 1 <= s["start_line"] and s["end_line"] <= total_lines],
        )]

    cut_points = file_entry.get("cut_points") or []
    if not cut_points:
        # No safe split points in manifest; keep as one oversized symbol/file task.
        return [FilePlan(
            path, "symbol" if len(top_symbols) == 1 else "file-group",
            1, total_lines, 0, size_bytes,
            prefix_sha256=whole_sha,
            oversized=(total_lines > max_whole),
            symbols=top_symbols,
        )]

    step_target = 200 if language == parsers.HTML else min_target
    selected: list[dict] = []
    chunk_start = 1
    for pt in sorted(cut_points, key=lambda p: p["line"]):
        line = pt["line"]
        if line <= chunk_start or line > total_lines:
            continue
        if line - chunk_start >= step_target:
            selected.append(pt)
            chunk_start = line

    if not selected:
        return [FilePlan(
            path, "symbol" if len(top_symbols) == 1 else "file-group",
            1, total_lines, 0, size_bytes,
            prefix_sha256=whole_sha,
            oversized=(total_lines > max_whole),
            symbols=top_symbols,
        )]

    symbol_pool = all_symbols if language == parsers.HTML else top_symbols
    boundaries = [
        {"line": 1, "start_byte": 0, "prefix_sha256": None, "container": None},
        *selected,
        {"line": total_lines + 1, "start_byte": size_bytes, "prefix_sha256": whole_sha, "container": None},
    ]

    plans: list[FilePlan] = []
    for index in range(len(boundaries) - 1):
        cur = boundaries[index]
        nxt = boundaries[index + 1]
        start_line = cur["line"]
        end_line = nxt["line"] - 1
        start_byte = cur["start_byte"]
        end_byte = nxt["start_byte"]
        prefix_sha = nxt["prefix_sha256"]
        container = cur["container"]
        contained = [
            s for s in symbol_pool
            if s["start_line"] >= start_line and s["end_line"] <= end_line
        ]
        span = end_line - start_line + 1
        if span > max_whole and container is None and len(contained) == 1:
            kind = "symbol"
            oversized = True
        else:
            kind = "chunk"
            oversized = False
        plans.append(FilePlan(
            path, kind, start_line, end_line, start_byte, end_byte,
            prefix_sha256=prefix_sha, container=container,
            oversized=oversized, symbols=contained,
        ))
    return plans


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
    if file_entry.get("role") == "test" or "/tests/" in path or path.startswith("tests/") or "/test/" in path:
        return "p4" if js_profile else "p2"
    if js_profile:
        if path.startswith(("src/lib/", "src/utils/", "src/hooks/", "scripts/", "card/lib/")):
            return "p1"
        if path.startswith("card/render/"):
            return "p2"
        if path.startswith(("src/app/", "src/pages/", "cli/", "card/")) or name in {
            "index.html", "index.tsx", "index.ts", "main.ts", "main.js",
        }:
            base = name.split(".", 1)[0]
            if path.startswith(("cli/", "card/")) or base in {
                "page", "layout", "template", "loading", "error", "global-error",
                "not-found", "default", "route", "middleware",
            } or name == "index.html":
                return "p3"
        return "p2"
    if path.startswith("utils/") or file_entry.get("role") == "utility":
        return "p1"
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
        for imp in entry.get("imports", []):
            resolved = imp.get("resolved_path")
            if resolved and resolved in authorable_set and resolved != path:
                graph[path].add(resolved)
    for path in authorable:
        if path.endswith("/__init__.py"):
            package = path[: -len("__init__.py")]
            for other in authorable:
                if other != path and other.startswith(package) and "/" not in other[len(package):]:
                    graph[other].add(path)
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
        if base not in {
            "page", "route", "template", "loading", "error", "global-error",
            "not-found", "default", "layout",
        }:
            continue
        directory = path.rsplit("/", 1)[0]
        candidates = [
            layout_path for layout_path in layouts
            if directory == layout_path.rsplit("/", 1)[0]
            or directory.startswith(layout_path.rsplit("/", 1)[0] + "/")
        ]
        if candidates:
            nearest = max(candidates, key=len)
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


def break_cycles(
    nodes: list[str], graph: dict[str, set[str]], by_path: dict[str, dict],
) -> tuple[dict[str, set[str]], list[dict]]:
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
                    for i in entry.get("imports", [])
                )
                refs = sum(1 for i in entry.get("imports", []) if i.get("resolved_path") == dep)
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


def base_order(
    authorable: list[str], graph: dict[str, set[str]], by_path: dict[str, dict],
    ignore_history: bool = False,
) -> list[str]:
    depths = _dependency_depth(authorable, graph)
    remaining = set(authorable)
    emitted: list[str] = []
    done: set[str] = set()
    while remaining:
        ready = [p for p in remaining if graph[p] <= done]
        if not ready:
            ready = sorted(remaining)
        ready.sort(key=lambda p: (
            _file_role_rank(p, by_path[p]),
            depths.get(p, 0),
            0 if ignore_history else by_path[p]["history"].get("add_index", 10**9),
            p.encode("utf-8"),
        ))
        chosen = ready[0]
        emitted.append(chosen)
        done.add(chosen)
        remaining.remove(chosen)
    return emitted


def _default_teaching(path: str, file_entry: dict, history_degraded: bool) -> dict:
    history = file_entry["history"]
    if history_degraded:
        note = "History is not informative (shallow or squashed); this order is AST/dependency-derived."
    else:
        sha = (history.get("first_add_commit") or "unknown")[:7]
        note = (
            f"First added in {sha} "
            f"(add index {history.get('add_index', '?')}); "
            f"growth={history.get('growth', 'unknown')}."
        )
    symbols = [s["name"] for s in file_entry.get("symbols", []) if s.get("parent") is None][:4]
    sym_hint = f" Defines: {', '.join(symbols)}." if symbols else ""
    return {
        "goal": f"Reproduce {path}.{sym_hint}",
        "why_here": f"Placed in role '{file_entry.get('role', 'core')}' after all of its resolved dependencies.",
        "walkthrough": [],
        "senior_tradeoffs": [],
        "history_note": note,
    }


def _normalizer_for(language: str) -> str:
    return {
        parsers.PYTHON: "py-tree-sitter-v1",
        parsers.JAVASCRIPT: "js-tree-sitter-v1",
        parsers.TYPESCRIPT: "ts-tree-sitter-v1",
        parsers.TSX: "tsx-tree-sitter-v1",
        "jsx": "js-tree-sitter-v1",
        parsers.CSS: "css-tree-sitter-v1",
        parsers.HTML: "html-tree-sitter-v1",
    }.get(language, "text-v1")


def _checks_for_manifest(path: str, entry: dict, fp: FilePlan, final: bool) -> list[dict]:
    """Emit AST-only checks using manifest metadata alone."""
    checks: list[dict] = []
    language = entry.get("language")
    prefix_sha = fp.prefix_sha256 or (entry["content_sha256"] if final else None)

    if fp.start_byte == fp.end_byte and language != "binary":
        return [
            {"type": "file_exists", "path": path},
            {"type": "file_sha256", "path": path, "sha256": entry["content_sha256"]},
        ]

    if entry["class"] == "source" and entry.get("parser", {}).get("mode") == "tree-sitter":
        if language != parsers.HTML:
            checks.append({
                "type": "ast_match",
                "path": path,
                "normalizer": _normalizer_for(language),
                "mode": "ast",
                "expected": "prefix",
                "prefix_sha256": prefix_sha,
            })
        else:
            checks.append({
                "type": "text_match",
                "path": path,
                "expected_prefix_sha256": prefix_sha,
                "encoding": "utf-8",
            })
        all_directives = entry.get("directives") or []
        prefix_directives = [d for d in all_directives if d.get("line", 0) <= fp.end_line]
        if prefix_directives:
            checks.append({
                "type": "directive_match",
                "path": path,
                "expected": prefix_directives,
            })
    else:
        checks.append({
            "type": "text_match",
            "path": path,
            "expected_prefix_sha256": prefix_sha,
            "encoding": "utf-8",
        })
        if final:
            checks.append({
                "type": "file_sha256",
                "path": path,
                "sha256": entry["content_sha256"],
            })
    return checks


def _place_milestones(plan_tasks: list[dict], by_path: dict[str, dict], manifest: dict) -> list[dict]:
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


def _title(path: str, fp: FilePlan, parts: int) -> str:
    if fp.kind == "file-group" or parts == 1:
        return f"Write {path}"
    if fp.symbols:
        names = ", ".join(s["name"] for s in fp.symbols[:2])
        return f"Write {path} ({names})"
    return f"Write {path} part {fp.start_line}-{fp.end_line}"


def _confidence(entry: dict, history_trust: str) -> dict:
    cap = 0.85 if history_trust == "verified" else (0.35 if history_trust == "degraded" else 0.5)
    ordering = min(0.45 * 1.0 + 0.25 * 0.5 + 0.15 * 1.0 + 0.15 * 0.8, cap)
    splitting = 0.6 if entry.get("parser", {}).get("errors", 0) else 0.85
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


def build_plan_from_manifest(
    manifest: dict,
    *,
    enable_milestones: bool = True,
    include_docs: set[str] | None = None,
    history_trust: str = "unverified",
    blobs: dict[str, bytes] | None = None,
) -> dict:
    """Build a deterministic AST-only plan strictly from a manifest dict (no git)."""
    by_path = _file_by_path(manifest)
    authorable = infer_authorable_paths(manifest, include_docs=include_docs)
    source_files = [f for f in manifest["files"] if f["class"] == "source"]
    authorable_lines = sum(by_path[p]["lines"] for p in authorable)
    if len(manifest["files"]) > 20000:
        raise PlanRejected("E_CAP_FILES", f"{len(manifest['files'])} files exceeds 20,000")
    if len(source_files) > 5000:
        raise PlanRejected("E_CAP_SOURCE", f"{len(source_files)} source files exceeds 5,000")
    if authorable_lines > 300000:
        raise PlanRejected("E_CAP_LINES", f"{authorable_lines} authorable lines exceeds 300,000")

    history_degraded = bool(
        manifest.get("clone", {}).get("is_shallow")
        or manifest.get("git", {}).get("history_degraded")
    )
    if history_degraded:
        history_trust = "degraded"

    js_profile = any(
        f["language"] in {parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx"}
        for f in source_files
    )

    graph, graph_warnings = build_graph(authorable, by_path)
    sccs_before = [c for c in _strongly_connected(authorable, graph) if len(c) > 1]
    graph, cycle_warnings = break_cycles(authorable, graph, by_path)
    sccs_after = [c for c in _strongly_connected(authorable, graph) if len(c) > 1]
    ordered_files = base_order(authorable, graph, by_path, ignore_history=history_degraded)

    phase_defs = PHASES_JS if js_profile else PHASES_PY
    phase_index = {pid: idx for idx, (pid, _, _) in enumerate(phase_defs)}
    phase_by_file: dict[str, str] = {}
    for path in ordered_files:
        base_pid = _phase_for(path, by_path[path], js_profile=js_profile)
        dep_pids = [phase_by_file[d] for d in graph[path] if d in phase_by_file]
        if dep_pids:
            max_dep = max(dep_pids, key=lambda pid: phase_index[pid])
            if phase_index[max_dep] > phase_index[base_pid]:
                base_pid = max_dep
        phase_by_file[path] = base_pid

    # Keep phase ordering contiguous and monotonic with dependencies.
    phase_order_files = sorted(
        ordered_files,
        key=lambda p: (phase_index[phase_by_file[p]], ordered_files.index(p)),
    )

    plan_tasks: list[dict] = []
    last_task_for_file: dict[str, str] = {}
    phase_task_counts: dict[str, int] = {}
    oversized_warnings: list[dict] = []

    for path in phase_order_files:
        entry = by_path[path]
        slices = split_file_from_manifest(path, entry)
        prev_in_file: str | None = None
        pid = phase_by_file[path]
        phase_name = next(name for p_id, name, _ in phase_defs if p_id == pid)
        file_blob = blobs.get(path) if blobs else None

        for idx, fp in enumerate(slices):
            tid = _task_id(path, fp.start_byte, fp.end_byte, fp.kind)
            is_first = idx == 0
            is_final = idx == len(slices) - 1
            mode = "create" if is_first else ("append_in" if fp.container else "append")
            depends: list[str] = []
            if prev_in_file is not None:
                depends.append(prev_in_file)
            else:
                for dep_path in sorted(graph[path]):
                    dep_tid = last_task_for_file.get(dep_path)
                    if dep_tid and dep_tid not in depends:
                        depends.append(dep_tid)

            slice_sha = None
            prefix_sha = fp.prefix_sha256
            if file_blob is not None:
                slice_sha = sha256_hex(file_blob[fp.start_byte:fp.end_byte])
                prefix_sha = sha256_hex(file_blob[:fp.end_byte])
            elif is_first:
                slice_sha = prefix_sha

            checks = _checks_for_manifest(path, entry, fp, is_final)
            if file_blob is not None:
                # Re-sync exact prefix directives when blobs are locally available.
                lang = entry.get("language")
                if lang in parsers.DIRECTIVE_LANGUAGES and entry["class"] == "source":
                    checks = [c for c in checks if c["type"] != "directive_match"]
                    exact_dirs = parsers.directives(lang, file_blob[:fp.end_byte])
                    if exact_dirs:
                        checks.append({"type": "directive_match", "path": path, "expected": exact_dirs})

            target_file: dict = {
                "path": path,
                "mode": mode,
                "source_ref": {
                    "commit": manifest["repo"]["head_sha"],
                    "blob_oid": entry["blob_oid"],
                    "start_line": fp.start_line,
                    "end_line": fp.end_line,
                    "start_byte": fp.start_byte,
                    "end_byte": fp.end_byte,
                    "sha256": slice_sha,
                },
                "file_sha256": entry["content_sha256"],
                "expected_prefix_sha256": prefix_sha,
                "symbols": [
                    {
                        "name": s["name"],
                        "kind": s["kind"],
                        "start_line": s["start_line"],
                        "end_line": s["end_line"],
                    }
                    for s in fp.symbols
                ],
            }
            if fp.container:
                target_file["container"] = fp.container

            task_obj = {
                "id": tid,
                "order": len(plan_tasks) + 1,
                "phase": {"id": pid, "name": phase_name},
                "title": _title(path, fp, len(slices)),
                "kind": fp.kind,
                "depends_on": depends,
                "unlocks": [],
                "target": {"files": [target_file]},
                "teaching": _default_teaching(path, entry, history_degraded),
                "pass": {
                    "tier": "task",
                    "checks": checks,
                    "milestone_id": None,
                },
                "confidence": _confidence(entry, history_trust),
            }
            plan_tasks.append(task_obj)
            phase_task_counts[pid] = phase_task_counts.get(pid, 0) + 1
            prev_in_file = tid
            if fp.oversized:
                oversized_warnings.append({
                    "code": "W_OVERSIZED",
                    "path": path,
                    "task_id": tid,
                    "message": f"oversized symbol task ({fp.end_line - fp.start_line + 1} lines)",
                })
        if prev_in_file is not None:
            last_task_for_file[path] = prev_in_file

    by_id = {t["id"]: t for t in plan_tasks}
    for task in plan_tasks:
        for dep in task["depends_on"]:
            if dep in by_id and task["id"] not in by_id[dep]["unlocks"]:
                by_id[dep]["unlocks"].append(task["id"])

    phases_out = []
    for idx, (pid, name, summary) in enumerate(phase_defs, start=1):
        phases_out.append({
            "id": pid,
            "order": idx,
            "name": name,
            "summary": summary,
            "history_evidence": "weak" if history_degraded else "local",
            "task_count": phase_task_counts.get(pid, 0),
        })

    authorable_set = set(authorable)
    provisioning = []
    for entry in manifest["files"]:
        if entry["path"] in authorable_set:
            continue
        reason = entry.get("excluded_reason")
        if reason is None:
            if entry.get("role") == "legal":
                reason = "legal"
            elif entry.get("role") == "fixture":
                reason = "fixture"
            elif entry["class"] == "doc":
                reason = "doc"
            elif entry["class"] == "config":
                reason = "config"
            else:
                reason = "unsupported"
        provisioning.append({
            "path": entry["path"],
            "reason": reason,
            "action": "materialize",
            "not_retyped": True,
            "blob_oid": entry["blob_oid"],
            "sha256": entry["content_sha256"],
            "mode": entry.get("mode", "100644"),
            "after_task_id": None,
            "phase": {"id": "p0", "name": phase_defs[0][1]},
        })

    milestones = _place_milestones(plan_tasks, by_path, manifest) if enable_milestones else []

    warnings = [*graph_warnings, *cycle_warnings, *oversized_warnings]
    if history_trust == "unverified":
        warnings.append({
            "code": "W_HISTORY",
            "message": "history is local-only; GitHub sampling verification was not run",
        })
    elif history_trust == "degraded":
        warnings.append({
            "code": "W_HISTORY_DEGRADED",
            "message": "history is shallow or squashed; ordering relies on dependency graph and AST",
        })
    warnings.sort(key=lambda w: (w.get("code", ""), str(w.get("message", ""))))

    repo_block = {
        "owner": manifest["repo"]["owner"],
        "name": manifest["repo"]["name"],
        "url": manifest["repo"]["url"],
        "head_sha": manifest["repo"]["head_sha"],
    }
    repo_id = f"{manifest['repo'].get('host', 'github.com')}/{repo_block['owner']}/{repo_block['name']}".lower()
    plan_id = "sha256:" + sha256_hex(
        (repo_id + "\0" + repo_block["head_sha"] + "\0" + manifest["manifest_hash"] + "\0" + PLANNER_VERSION).encode("utf-8")
    )

    plan = {
        "schema_version": manifest["schema_version"],
        "plan_id": plan_id,
        "repo": repo_block,
        "manifest_hash": manifest["manifest_hash"],
        "planner_version": PLANNER_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "history_trust": history_trust,
        "teaching_status": "deterministic",
        "scope": {
            "name": "source+run-critical-config",
            "docs": "provisioned" if not include_docs else "partial",
            "include_docs": sorted(include_docs) if include_docs else [],
            "include_tests": True,
        },
        "phases": phases_out,
        "tasks": plan_tasks,
        "milestones": milestones,
        "provisioning": provisioning,
        "stats": {
            "total_files_in_repo": len(manifest["files"]),
            "authorable_files": len(authorable),
            "authorable_lines": authorable_lines,
            "task_count": len(plan_tasks),
            "phase_count": len(phases_out),
            "provisioning_count": len(provisioning),
            "milestone_count": len(milestones),
            "graph_edges": sum(len(v) for v in graph.values()),
            "sccs_before": len(sccs_before),
            "sccs_after": len(sccs_after),
            "excluded": _stats_excluded(manifest, authorable_set),
        },
        "warnings": warnings,
    }
    return plan


def build_plan(
    extraction: Extraction,
    enable_milestones: bool = True,
    include_docs: set[str] | None = None,
    history_trust: str = "unverified",
) -> dict:
    """Convenience wrapper when local blobs are already extracted."""
    return build_plan_from_manifest(
        extraction.manifest,
        enable_milestones=enable_milestones,
        include_docs=include_docs,
        history_trust=history_trust,
        blobs=extraction.blobs,
    )


def hydrate_plan_from_clone(plan: dict, repo_dir: str, manifest: dict) -> dict[str, bytes]:
    """Verify target blobs from local git clone and fill exact slice/prefix hashes & directives.

    Implements spec 5.4: reads raw bytes via ``cat-file blob <blob_oid>``,
    verifies ``sha256(blob) == file_sha256`` and ``git_blob_oid(blob) == blob_oid``,
    never reads the learner workspace.
    """
    obj_fmt = gitio.object_format(repo_dir)
    by_path = _file_by_path(manifest)
    blobs: dict[str, bytes] = {}

    for task in plan.get("tasks", []):
        for tf in task["target"]["files"]:
            path = tf["path"]
            ref = tf["source_ref"]
            if path not in blobs:
                raw = gitio.blob(repo_dir, ref["blob_oid"])
                if sha256_hex(raw) != tf["file_sha256"]:
                    raise RuntimeError(f"blob sha256 mismatch for {path}")
                if gitio.git_blob_oid(raw, obj_fmt) != ref["blob_oid"]:
                    raise RuntimeError(f"git blob_oid mismatch for {path}")
                blobs[path] = raw
            raw = blobs[path]
            start_b, end_b = ref["start_byte"], ref["end_byte"]
            ref["sha256"] = sha256_hex(raw[start_b:end_b])
            expected_prefix_sha = sha256_hex(raw[:end_b])
            if tf.get("expected_prefix_sha256") and tf["expected_prefix_sha256"] != expected_prefix_sha:
                raise RuntimeError(f"expected_prefix_sha256 mismatch for {path} at {end_b}")
            tf["expected_prefix_sha256"] = expected_prefix_sha

            lang = by_path.get(path, {}).get("language", "unknown")
            for check in task["pass"]["checks"]:
                if check.get("path") != path:
                    continue
                if check["type"] == "ast_match":
                    check["prefix_sha256"] = expected_prefix_sha
                elif check["type"] == "text_match":
                    check["expected_prefix_sha256"] = expected_prefix_sha
                elif check["type"] == "directive_match" and lang in parsers.DIRECTIVE_LANGUAGES:
                    check["expected"] = parsers.directives(lang, raw[:end_b])
    return blobs
