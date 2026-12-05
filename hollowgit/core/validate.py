"""Manifest validator (Layer 1-2), plan validator (server & client), and local check runner."""

from __future__ import annotations

import ast
import os
import posixpath
from dataclasses import dataclass

from . import parsers
from .manifest import PLANNER_VERSION, manifest_hash, sha256_hex
from .plan import infer_authorable_paths


MAX_FILES = 20000
MAX_SOURCE_FILES = 5000
MAX_AUTHORABLE_LINES = 300000


@dataclass
class Issue:
    code: str
    message: str
    path: str | None = None
    task_id: str | None = None

    def as_dict(self) -> dict:
        out: dict = {"code": self.code, "message": self.message}
        if self.path is not None:
            out["path"] = self.path
        if self.task_id is not None:
            out["task_id"] = self.task_id
        return out


def _safe_repo_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    if "\0" in path or "\\" in path:
        return False
    if path.startswith("/") or path.endswith("/") or path.startswith("./"):
        return False
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    if posixpath.normpath(path) != path:
        return False
    return True


def validate_manifest(manifest: dict) -> list[Issue]:
    """Validate an untrusted manifest on the server (spec 2.9 Layers 1-2)."""
    issues: list[Issue] = []
    if not isinstance(manifest, dict):
        return [Issue("E_SCHEMA", "manifest must be a JSON object")]

    for key in ("schema_version", "repo", "git", "files", "manifest_hash"):
        if key not in manifest:
            issues.append(Issue("E_SCHEMA", f"missing required manifest field {key}"))
    if issues:
        return issues

    repo = manifest.get("repo")
    if not isinstance(repo, dict):
        issues.append(Issue("E_SCHEMA", "repo must be an object"))
    else:
        for req in ("owner", "name", "head_sha"):
            if not isinstance(repo.get(req), str) or not repo.get(req):
                issues.append(Issue("E_SCHEMA", f"repo.{req} must be a non-empty string"))

    files = manifest.get("files")
    if not isinstance(files, list):
        issues.append(Issue("E_SCHEMA", "files must be an array"))
        return issues

    if len(files) > MAX_FILES:
        issues.append(Issue("E_CAP_FILES", f"{len(files)} files exceeds cap of {MAX_FILES}"))

    seen_paths: set[str] = set()
    seen_lower: dict[str, str] = {}
    source_count = 0
    for entry in files:
        if not isinstance(entry, dict):
            issues.append(Issue("E_SCHEMA", "file entry must be an object"))
            continue
        path = entry.get("path")
        if not _safe_repo_path(path):
            issues.append(Issue("E_PATH", f"unsafe or invalid repo path: {path!r}"))
            continue
        if path in seen_paths:
            issues.append(Issue("E_PATH", f"duplicate file path {path}", path=path))
            continue
        lower = path.lower()
        if lower in seen_lower and seen_lower[lower] != path:
            issues.append(Issue("E_PATH", f"case-colliding path {path} vs {seen_lower[lower]}", path=path))
        seen_paths.add(path)
        seen_lower[lower] = path

        if entry.get("class") == "source":
            source_count += 1
        for req in ("class", "language", "size_bytes", "lines", "content_sha256", "blob_oid"):
            if req not in entry:
                issues.append(Issue("E_SCHEMA", f"missing file field {req}", path=path))
        size_bytes = entry.get("size_bytes", 0)
        lines = entry.get("lines", 0)
        if not isinstance(size_bytes, int) or size_bytes < 0:
            issues.append(Issue("E_SCHEMA", "size_bytes must be a non-negative integer", path=path))
        if not isinstance(lines, int) or lines < 0:
            issues.append(Issue("E_SCHEMA", "lines must be a non-negative integer", path=path))

        for sym in entry.get("symbols", []):
            sb, eb = sym.get("start_byte"), sym.get("end_byte")
            if not isinstance(sb, int) or not isinstance(eb, int) or sb < 0 or eb < sb or eb > size_bytes:
                issues.append(Issue("E_SCHEMA", f"invalid symbol byte range {sb}:{eb}", path=path))
                break

    if source_count > MAX_SOURCE_FILES:
        issues.append(Issue("E_CAP_SOURCE", f"{source_count} source files exceeds cap of {MAX_SOURCE_FILES}"))

    # Check resolved imports refer to paths present in the manifest.
    for entry in files:
        if not isinstance(entry, dict) or not _safe_repo_path(entry.get("path", "")):
            continue
        path = entry["path"]
        for imp in entry.get("imports", []):
            resolved = imp.get("resolved_path")
            if resolved is not None and resolved not in seen_paths:
                issues.append(Issue("E_PATH", f"resolved import {resolved} not in manifest", path=path))

    # Check authorable line cap.
    by_path = {e["path"]: e for e in files if isinstance(e, dict) and isinstance(e.get("path"), str)}
    authorable = infer_authorable_paths(manifest)
    authorable_lines = sum(by_path[p]["lines"] for p in authorable if p in by_path and isinstance(by_path[p].get("lines"), int))
    if authorable_lines > MAX_AUTHORABLE_LINES:
        issues.append(Issue("E_CAP_LINES", f"{authorable_lines} authorable lines exceeds cap of {MAX_AUTHORABLE_LINES}"))

    # Recompute canonical manifest_hash (reject floats and tampered hashes).
    try:
        recomputed = manifest_hash(manifest)
    except TypeError as exc:
        issues.append(Issue("E_SCHEMA", f"manifest canonicalisation failed: {exc}"))
    else:
        if recomputed != manifest.get("manifest_hash"):
            issues.append(Issue("E_HASH", "manifest_hash does not match canonical manifest core"))

    return issues


def _find_cycles(tasks: list[dict]) -> list[str]:
    by_id = {t["id"]: t for t in tasks}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        for dep in by_id[node]["depends_on"]:
            if dep in by_id and visit(dep):
                return True
        state[node] = 2
        return False

    return [node for node in by_id if visit(node)]


def validate_plan(
    plan: dict,
    manifest: dict,
    blobs: dict[str, bytes] | None = None,
    authorable_override: list[str] | None = None,
) -> list[Issue]:
    """Validate a plan on the server (blobs=None) or client (blobs provided)."""
    issues: list[Issue] = []
    files = {f["path"]: f for f in manifest.get("files", [])}
    tasks = plan.get("tasks", [])
    task_ids = [t.get("id") for t in tasks]
    include_docs = set(plan.get("scope", {}).get("include_docs") or []) or None
    authorable = set(
        authorable_override if authorable_override is not None
        else infer_authorable_paths(manifest, include_docs=include_docs)
    )

    for key in (
        "schema_version", "plan_id", "repo", "manifest_hash",
        "planner_version", "phases", "tasks", "provisioning", "stats",
    ):
        if key not in plan:
            issues.append(Issue("E_SCHEMA", f"missing plan field {key}"))
    if issues:
        return issues
    if not isinstance(plan.get("repo"), dict) or not all(
        isinstance(plan["repo"].get(k), str) and plan["repo"].get(k)
        for k in ("owner", "name", "head_sha")
    ):
        return [Issue("E_SCHEMA", "plan.repo must contain non-empty owner, name, and head_sha")]
    if plan.get("manifest_hash") != manifest.get("manifest_hash"):
        issues.append(Issue("E_HASH", "plan manifest_hash does not match the manifest"))
    if manifest_hash(manifest) != manifest.get("manifest_hash"):
        issues.append(Issue("E_HASH", "manifest_hash does not recompute from the manifest core"))

    repo_host = manifest.get("repo", {}).get("host", "github.com")
    subpath_suffix = f"/{plan['repo']['subpath']}" if plan.get("repo", {}).get("subpath") else ""
    repo_id = f"{repo_host}/{plan['repo']['owner']}/{plan['repo']['name']}{subpath_suffix}".lower()
    expected_plan_id = "sha256:" + sha256_hex(
        (repo_id + "\0" + plan["repo"]["head_sha"] + "\0" + plan["manifest_hash"] + "\0" + PLANNER_VERSION).encode("utf-8")
    )
    if plan.get("plan_id") != expected_plan_id:
        issues.append(Issue("E_HASH", "plan_id does not match the cache-key formula"))

    orders = [t.get("order") for t in tasks]
    if sorted(orders) != list(range(1, len(tasks) + 1)):
        issues.append(Issue("E_ORDER", "task order is not a permutation of 1..N"))
    by_id = {t["id"]: t for t in tasks}
    if len(set(task_ids)) != len(task_ids):
        issues.append(Issue("E_SCHEMA", "duplicate task id"))

    for task in tasks:
        pass_spec = task.get("pass") or {}
        if pass_spec.get("tier") not in {"task", "milestone"}:
            issues.append(Issue("E_SCHEMA", "pass.tier must be task or milestone", task_id=task["id"]))
        for check in pass_spec.get("checks", []):
            if check.get("type") == "ast_match" and check.get("mode", "ast") != "ast":
                issues.append(Issue("E_SCHEMA", "ast_match.mode must be 'ast' (AST-only MVP)", task_id=task["id"]))
        for dep in task.get("depends_on", []):
            if dep not in by_id:
                issues.append(Issue("E_GRAPH", f"unknown dependency {dep}", task_id=task["id"]))
            elif by_id[dep]["order"] >= task["order"]:
                issues.append(Issue("E_ORDER", f"dependency {dep} is not earlier than {task['id']}", task_id=task["id"]))
        for unlocked in task.get("unlocks", []):
            if unlocked not in by_id:
                issues.append(Issue("E_GRAPH", f"unknown unlock {unlocked}", task_id=task["id"]))
            elif task["id"] not in by_id[unlocked]["depends_on"]:
                issues.append(Issue("E_GRAPH", f"unlocks is not the inverse for {unlocked}", task_id=task["id"]))
    if _find_cycles(tasks):
        issues.append(Issue("E_CYCLE", "task dependency graph has a cycle"))

    phase_ids = {p["id"] for p in plan.get("phases", [])}
    phase_order = {p["id"]: p.get("order", 0) for p in plan.get("phases", [])}
    if [p.get("order") for p in plan.get("phases", [])] != list(range(1, len(phase_ids) + 1)):
        issues.append(Issue("E_PHASE", "phase order is not contiguous"))
    for task in tasks:
        tid = task["id"]
        pid = task.get("phase", {}).get("id")
        if pid not in phase_ids:
            issues.append(Issue("E_PHASE", f"unknown phase {pid}", task_id=tid))
        for dep in task.get("depends_on", []):
            if dep in by_id and phase_order.get(by_id[dep]["phase"]["id"], 0) > phase_order.get(pid, 0):
                issues.append(Issue("E_PHASE", "hard dependency crosses a phase backwards", task_id=tid))

    slices_by_path: dict[str, list[tuple[dict, dict]]] = {}
    for task in tasks:
        tid = task["id"]
        target_files = (task.get("target") or {}).get("files") or []
        if not target_files:
            issues.append(Issue("E_SCHEMA", "task has no target files", task_id=tid))
        for tf in target_files:
            path = tf.get("path")
            if path not in files:
                issues.append(Issue("E_PATH", f"target path {path} is not in the manifest", task_id=tid))
                continue
            slices_by_path.setdefault(path, []).append((task, tf))
            ref = tf.get("source_ref") or {}
            file_meta = files[path]
            size = file_meta["size_bytes"]
            start, end = ref.get("start_byte"), ref.get("end_byte")
            if not isinstance(start, int) or not isinstance(end, int) or start < 0 or end < start or end > size:
                issues.append(Issue("E_SCHEMA", f"bad source_ref bytes {start}:{end}", path, tid))
                continue
            if ref.get("commit") != manifest["repo"]["head_sha"]:
                issues.append(Issue("E_HASH", "source_ref.commit is not head", path, tid))
            if ref.get("blob_oid") != file_meta["blob_oid"]:
                issues.append(Issue("E_HASH", "blob_oid mismatch", path, tid))
            if tf.get("file_sha256") != file_meta["content_sha256"]:
                issues.append(Issue("E_HASH", "file_sha256 mismatch", path, tid))
            if blobs is not None and path in blobs:
                data = blobs[path]
                if ref.get("sha256") and sha256_hex(data[start:end]) != ref.get("sha256"):
                    issues.append(Issue("E_HASH", "slice sha256 mismatch", path, tid))
                if tf.get("expected_prefix_sha256") and sha256_hex(data[:end]) != tf.get("expected_prefix_sha256"):
                    issues.append(Issue("E_HASH", "expected_prefix_sha256 mismatch", path, tid))
                if start > 0:
                    cut_line = data[:start].count(b"\n") + 1
                    at_line_start = data[start - 1:start] == b"\n"
                    symbol_lines = {s["start_line"] for s in file_meta["symbols"]}
                    valid_cut = at_line_start if file_meta["language"] == parsers.HTML else (at_line_start and cut_line in symbol_lines)
                    if not valid_cut:
                        issues.append(Issue("E_CUT", f"cut at byte {start} is not a symbol line start", path, tid))
            mode = tf.get("mode")
            if start == 0 and mode != "create":
                issues.append(Issue("E_SCHEMA", "first slice must be mode create", path, tid))
            if start > 0 and mode not in {"append", "append_in"}:
                issues.append(Issue("E_SCHEMA", "later slice must be append or append_in", path, tid))

    for path in sorted(authorable):
        entries = slices_by_path.get(path)
        if not entries:
            issues.append(Issue("E_MISSING", "authorable file not covered by any task", path))
            continue
        entries.sort(key=lambda item: item[0]["order"])
        cursor = 0
        for index, (task, tf) in enumerate(entries):
            ref = tf["source_ref"]
            start, end = ref["start_byte"], ref["end_byte"]
            if start < cursor:
                issues.append(Issue("E_OVERLAP", f"slice starts at {start} before {cursor}", path, task["id"]))
            elif start > cursor:
                issues.append(Issue("E_GAP", f"gap between byte {cursor} and {start}", path, task["id"]))
            cursor = end
            if index > 0:
                prev_id = entries[index - 1][0]["id"]
                if prev_id not in task["depends_on"]:
                    issues.append(Issue("E_ORDER", f"slice does not depend on previous slice {prev_id}", path, task["id"]))
        expected_len = files[path]["size_bytes"]
        if cursor != expected_len:
            issues.append(Issue("E_GAP", f"slices end at {cursor}, file is {expected_len} bytes", path))

    # Provisioning must cover every non-authorable file without overlapping tasks.
    provisioned_paths: set[str] = set()
    for entry in plan.get("provisioning", []):
        path = entry.get("path")
        if path not in files:
            issues.append(Issue("E_PROVISION", f"provisioning path {path} not in manifest", path))
            continue
        if path in slices_by_path:
            issues.append(Issue("E_PROVISION", f"provisioning overlaps task target {path}", path))
        if path in provisioned_paths:
            issues.append(Issue("E_PROVISION", f"duplicate provisioning entry {path}", path))
        provisioned_paths.add(path)
        if entry.get("sha256") != files[path]["content_sha256"]:
            issues.append(Issue("E_PROVISION", "provisioning sha256 mismatch", path))
        if entry.get("blob_oid") != files[path]["blob_oid"]:
            issues.append(Issue("E_PROVISION", "provisioning blob_oid mismatch", path))
        if not entry.get("not_retyped"):
            issues.append(Issue("E_PROVISION", "provisioning must set not_retyped:true", path))
        after = entry.get("after_task_id")
        if after is not None and after not in by_id:
            issues.append(Issue("E_PROVISION", f"bad after_task_id {after}", path))

    for path in files:
        if path not in slices_by_path and path not in provisioned_paths:
            issues.append(Issue("E_PROVISION", "non-authorable HEAD file missing from provisioning", path))

    # Validate milestones.
    milestones = plan.get("milestones", [])
    milestone_by_id = {m.get("id"): m for m in milestones}
    non_doc_tasks = [t for t in tasks if files.get(t["target"]["files"][0]["path"], {}).get("class") != "doc"]
    last_non_doc_order = max((t["order"] for t in non_doc_tasks), default=0)
    for m in milestones:
        mid = m.get("id")
        after_id = m.get("after_task_id")
        if after_id not in by_id:
            issues.append(Issue("E_MILESTONE", f"milestone {mid} references missing task {after_id}"))
            continue
        anchor = by_id[after_id]
        if anchor["order"] < last_non_doc_order:
            issues.append(Issue("E_MILESTONE", f"milestone {mid} placed before last non-doc task", task_id=after_id))
        if anchor.get("pass", {}).get("tier") != "milestone":
            issues.append(Issue("E_MILESTONE", f"anchor task {after_id} does not have tier=milestone", task_id=after_id))
        if not any(c.get("type") == "exec" and c.get("milestone_id") == mid for c in anchor.get("pass", {}).get("checks", [])):
            issues.append(Issue("E_MILESTONE", f"anchor task {after_id} missing exec check for {mid}", task_id=after_id))
        if not (m.get("commands") or []):
            issues.append(Issue("E_MILESTONE", f"milestone {mid} has no commands", task_id=after_id))
    for task in tasks:
        tier = task.get("pass", {}).get("tier")
        exec_checks = [c for c in task.get("pass", {}).get("checks", []) if c.get("type") == "exec"]
        if tier == "milestone":
            mid = task.get("pass", {}).get("milestone_id")
            if mid not in milestone_by_id:
                issues.append(Issue("E_MILESTONE", f"task references unknown milestone {mid}", task_id=task["id"]))
        elif exec_checks:
            issues.append(Issue("E_MILESTONE", "exec check on non-milestone task", task_id=task["id"]))

    # Teaching bounds check (walkthrough ranges inside target slice).
    for task in tasks:
        target_ranges = {
            tf["path"]: (tf["source_ref"]["start_line"], tf["source_ref"]["end_line"])
            for tf in task["target"]["files"]
        }
        for item in task.get("teaching", {}).get("walkthrough", []):
            p = item.get("path")
            if p not in target_ranges:
                issues.append(Issue("E_TEACHING", f"walkthrough path {p} outside task target", p, task["id"]))
            else:
                lo, hi = target_ranges[p]
                if not (lo <= item.get("start_line", 0) <= item.get("end_line", 0) <= hi):
                    issues.append(Issue("E_TEACHING", "walkthrough range outside task slice", p, task["id"]))

    # Python forward-ref check when blobs are locally present.
    if blobs is not None:
        for path, entries in slices_by_path.items():
            if files[path]["language"] != parsers.PYTHON or len(entries) <= 1:
                continue
            entries.sort(key=lambda item: item[0]["order"])
            data = blobs.get(path, b"")
            for task, tf in entries[:-1]:
                prefix = data[: tf["source_ref"]["end_byte"]].decode("utf-8", "replace")
                try:
                    tree = ast.parse(prefix)
                except SyntaxError:
                    issues.append(Issue("E_DEFUSE", "Python prefix does not parse", path, task["id"]))
                    continue
                defined = set()
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        defined.add(node.name)
                    elif isinstance(node, (ast.Import, ast.ImportFrom)):
                        for alias in node.names:
                            defined.add(alias.asname or alias.name.split(".", 1)[0])
                    elif isinstance(node, ast.Assign):
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                defined.add(target.id)
                later = {s["name"] for s in files[path]["symbols"] if s["start_line"] > tf["source_ref"]["end_line"]}
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                            if sub.id in later and sub.id not in defined:
                                issues.append(Issue("E_DEFUSE", f"hard forward ref to {sub.id}", path, task["id"]))

    return issues


def _first_diff_line(actual: bytes, expected: bytes) -> str:
    a_norm = actual.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    e_norm = expected.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    a_lines = a_norm.decode("utf-8", "replace").splitlines()
    e_lines = e_norm.decode("utf-8", "replace").splitlines()
    for idx, (a, e) in enumerate(zip(a_lines, e_lines), start=1):
        if a != e:
            return f"first difference at line {idx}"
    if len(a_lines) != len(e_lines):
        return f"line count differs: actual {len(a_lines)} vs expected {len(e_lines)}"
    if a_norm.endswith(b"\n") != e_norm.endswith(b"\n"):
        return "trailing newline at EOF differs"
    return "content differs"


def _read_workspace_file(workspace: str, rel_path: str) -> bytes | None:
    if not _safe_repo_path(rel_path):
        return None
    root = os.path.normcase(os.path.realpath(workspace))
    full = os.path.realpath(os.path.join(workspace, *rel_path.split("/")))
    try:
        if os.path.commonpath([root, os.path.normcase(full)]) != root:
            return None
    except ValueError:
        return None
    if not os.path.isfile(full):
        return None
    with open(full, "rb") as handle:
        return handle.read()


def run_checks(
    task: dict,
    workspace: str,
    blobs: dict[str, bytes],
    manifest: dict,
    skip_exec: bool = True,
    allow_prefix_suffix: bool = False,
) -> list[dict]:
    """Run all non-exec (or deferred exec) checks for a task against the learner workspace."""
    lang_by_path = {f["path"]: f.get("language", "unknown") for f in manifest.get("files", [])}
    results: list[dict] = []
    for target_file in task["target"]["files"]:
        path = target_file["path"]
        data = _read_workspace_file(workspace, path)
        for check in task["pass"]["checks"]:
            if check.get("path") not in {None, path}:
                continue
            kind = check["type"]
            if kind == "exec" and skip_exec:
                continue
            ok = False
            detail = ""
            if kind == "file_exists":
                ok = data is not None
                detail = "file exists" if ok else "file missing"
            elif data is None:
                detail = "file missing"
            elif kind == "ast_match":
                if path not in blobs:
                    detail = "original content unavailable"
                else:
                    expected = blobs[path][: target_file["source_ref"]["end_byte"]]
                    language = lang_by_path.get(path, "unknown")
                    allow_closure = language in {
                        parsers.C, parsers.CPP,
                        parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx",
                    }
                    ok = parsers.compare_code(
                        language, data, expected,
                        mode="ast",
                        allow_container_closure=allow_closure,
                    )
                    if not ok and allow_prefix_suffix:
                        ok = parsers.ast_prefix_equal(
                            language, data, expected,
                            allow_container_closure=allow_closure,
                        )
                    if ok:
                        detail = "AST match"
                    elif language == parsers.PYTHON and parsers.python_ast_dump(expected) is None:
                        # A checked-in fragment can be impossible to parse even when copied correctly.
                        # Compare its source without discarding whitespace or comments inside a line.
                        actual_source, expected_source = (
                            content.replace(b"\r\n", b"\n").replace(b"\r", b"\n").rstrip(b"\n")
                            for content in (data, expected)
                        )
                        ok = actual_source == expected_source or (
                            allow_prefix_suffix and actual_source.startswith(expected_source + b"\n")
                        )
                        detail = (
                            "Python reference has no AST; source matches"
                            if ok else f"Python reference has no AST; source differs ({_first_diff_line(data, expected)})"
                        )
                    else:
                        ast_detail = parsers.ast_diff_detail(
                            language, data, expected, allow_container_closure=allow_closure,
                        )
                        detail = f"AST differs ({ast_detail or _first_diff_line(data, expected)})"
            elif kind == "directive_match":
                language = lang_by_path.get(path, "unknown")
                actual_sig = parsers.directive_signature(parsers.directives(language, data))
                expected_sig = parsers.directive_signature(check.get("expected") or [])
                ok = actual_sig == expected_sig or (
                    allow_prefix_suffix
                    and len(actual_sig) >= len(expected_sig)
                    and actual_sig[: len(expected_sig)] == expected_sig
                )
                detail = "directives match" if ok else "directive mismatch (required pragma/linter directive missing, altered, or moved)"
            elif kind == "text_match":
                if path not in blobs:
                    detail = "original content unavailable"
                else:
                    expected = blobs[path][: target_file["source_ref"]["end_byte"]]
                    ok = parsers.text_equal(data, expected) or (
                        allow_prefix_suffix and parsers.text_prefix_equal(data, expected)
                    )
                    detail = "text equal" if ok else f"text differs ({_first_diff_line(data, expected)})"
            elif kind == "file_sha256":
                ok = sha256_hex(data) == check.get("sha256")
                detail = "sha256 equal" if ok else "sha256 differs"
            elif kind == "exec":
                detail = "exec requires explicit consent via the milestone runner"
            else:
                detail = f"unsupported check {kind}"
            entry = {"type": kind, "path": path, "ok": ok, "detail": detail}
            if kind == "directive_match" and not ok:
                entry["code"] = "DIRECTIVE_MISMATCH"
            results.append(entry)
    return results
