"""Plan validators, section 6, plus the per-task pass-check runner."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass

from . import parsers
from .manifest import Extraction, manifest_hash, sha256_hex
from .plan import PLANNER_VERSION


@dataclass
class Issue:
    code: str
    message: str
    path: str | None = None
    task_id: str | None = None

    def as_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.path is not None:
            out["path"] = self.path
        if self.task_id is not None:
            out["task_id"] = self.task_id
        return out


def _by_path(manifest: dict) -> dict[str, dict]:
    return {f["path"]: f for f in manifest["files"]}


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


def validate_plan(plan: dict, extraction: Extraction) -> list[Issue]:
    issues: list[Issue] = []
    manifest = extraction.manifest
    files = _by_path(manifest)
    tasks = plan.get("tasks", [])
    task_ids = [t.get("id") for t in tasks]
    authorable = set(extraction.authorable)

    # Envelope and hash/identity.
    for key in ("schema_version", "plan_id", "repo", "manifest_hash", "planner_version", "phases", "tasks", "provisioning", "stats"):
        if key not in plan:
            issues.append(Issue("E_SCHEMA", f"missing plan field {key}"))
    if plan.get("manifest_hash") != manifest.get("manifest_hash"):
        issues.append(Issue("E_HASH", "plan manifest_hash does not match the manifest"))
    recomputed = manifest_hash(manifest)
    if recomputed != manifest.get("manifest_hash"):
        issues.append(Issue("E_HASH", "manifest_hash does not recompute from the manifest core"))
    repo_id = f"github.com/{plan['repo']['owner']}/{plan['repo']['name']}".lower()
    expected_plan_id = "sha256:" + sha256_hex(
        (repo_id + "\0" + plan["repo"]["head_sha"] + "\0" + plan["manifest_hash"] + "\0" + PLANNER_VERSION).encode("utf-8")
    )
    if plan.get("plan_id") != expected_plan_id:
        issues.append(Issue("E_HASH", "plan_id does not match the cache-key formula"))

    # Order is a permutation and dependencies are earlier.
    orders = [t.get("order") for t in tasks]
    if sorted(orders) != list(range(1, len(tasks) + 1)):
        issues.append(Issue("E_ORDER", "task order is not a permutation of 1..N"))
    by_id = {t["id"]: t for t in tasks}
    if len(set(task_ids)) != len(task_ids):
        issues.append(Issue("E_SCHEMA", "duplicate task id"))
    for task in tasks:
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

    # Phases exist and are monotonic with dependencies.
    phase_ids = {p["id"] for p in plan.get("phases", [])}
    if [p.get("order") for p in plan.get("phases", [])] != list(range(1, len(phase_ids) + 1)):
        issues.append(Issue("E_PHASE", "phase order is not contiguous"))
    for task in tasks:
        if task.get("phase", {}).get("id") not in phase_ids:
            issues.append(Issue("E_PHASE", f"unknown phase {task.get('phase', {}).get('id')}", task_id=task["id"]))
        for dep in task.get("depends_on", []):
            if dep in by_id and by_id[dep]["phase"]["id"] > task["phase"]["id"]:
                issues.append(Issue("E_PHASE", "hard dependency crosses a phase backwards", task_id=task["id"]))

    # File coverage, concatenation and source_ref hashes.
    slices_by_path: dict[str, list[tuple[dict, dict]]] = {}
    for task in tasks:
        target = task.get("target") or {}
        target_files = target.get("files") or []
        if not target_files:
            issues.append(Issue("E_SCHEMA", "task has no target files", task_id=task["id"]))
        for target_file in target_files:
            path = target_file.get("path")
            if path not in files:
                issues.append(Issue("E_PATH", f"target path {path} is not in the manifest", task_id=task["id"]))
                continue
            slices_by_path.setdefault(path, []).append((task, target_file))
            ref = target_file.get("source_ref") or {}
            data = extraction.blobs.get(path, b"")
            start, end = ref.get("start_byte"), ref.get("end_byte")
            if not isinstance(start, int) or not isinstance(end, int) or start < 0 or end < start or end > len(data):
                issues.append(Issue("E_SCHEMA", f"bad source_ref bytes {start}:{end}", path, task["id"]))
                continue
            if sha256_hex(data[start:end]) != ref.get("sha256"):
                issues.append(Issue("E_HASH", "slice sha256 mismatch", path, task["id"]))
            if sha256_hex(data) != target_file.get("file_sha256"):
                issues.append(Issue("E_HASH", "file_sha256 mismatch", path, task["id"]))
            if sha256_hex(data[:end]) != target_file.get("expected_prefix_sha256"):
                issues.append(Issue("E_HASH", "expected_prefix_sha256 mismatch", path, task["id"]))
            if ref.get("commit") != manifest["repo"]["head_sha"]:
                issues.append(Issue("E_HASH", "source_ref.commit is not head", path, task["id"]))
            if ref.get("blob_oid") != files[path]["blob_oid"]:
                issues.append(Issue("E_HASH", "blob_oid mismatch", path, task["id"]))
            # Cut validity: cuts are made at line starts whose line begins a
            # symbol.  The symbol node may start after a modifier such as
            # `export`, `default` or `async`, so compare the line, not the byte.
            if start > 0:
                cut_line = data[:start].count(b"\n") + 1
                at_line_start = data[start - 1:start] == b"\n"
                symbol_lines = {s["start_line"] for s in files[path]["symbols"]}
                if files[path]["language"] == parsers.HTML:
                    # Inline script/style has no single symbol table; the prefix
                    # syntax check below is the boundary check for HTML cuts.
                    valid_cut = at_line_start
                else:
                    valid_cut = at_line_start and cut_line in symbol_lines
                if not valid_cut:
                    issues.append(Issue("E_CUT", f"cut at byte {start} is not a symbol line start", path, task["id"]))
            mode = target_file.get("mode")
            if start == 0 and mode != "create":
                issues.append(Issue("E_SCHEMA", "first slice must be mode create", path, task["id"]))
            if start > 0 and mode not in {"append", "append_in"}:
                issues.append(Issue("E_SCHEMA", "later slice must append", path, task["id"]))
            # Prefix parse check.
            if files[path]["class"] == "source" and data:
                ok, _ = parsers.syntax_ok(
                    data[:end], files[path]["language"],
                    allow_container_closure=(mode == "append_in" or files[path]["language"] in {
                        parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx", parsers.HTML,
                    }),
                )
                if not ok:
                    issues.append(Issue("E_PREFIX", f"prefix 1-{end} does not parse", path, task["id"]))

    for path in sorted(authorable):
        entries = slices_by_path.get(path, [])
        if not entries:
            issues.append(Issue("E_GAP", "authorable file has no task", path))
            continue
        entries.sort(key=lambda item: item[0]["order"])
        data = extraction.blobs[path]
        cursor = 0
        for index, (task, target_file) in enumerate(entries):
            ref = target_file["source_ref"]
            if ref["start_byte"] != cursor:
                issues.append(Issue("E_GAP" if ref["start_byte"] > cursor else "E_OVERLAP",
                                    f"slice starts at {ref['start_byte']}, expected {cursor}", path, task["id"]))
            expected_mode = "create" if index == 0 else "append"
            if index == 0 and target_file.get("mode") != "create":
                issues.append(Issue("E_SCHEMA", "first slice is not create", path, task["id"]))
            if index > 0 and target_file.get("mode") not in {"append", "append_in"}:
                issues.append(Issue("E_SCHEMA", "non-first slice is not append", path, task["id"]))
            cursor = ref["end_byte"]
        if cursor != len(data):
            issues.append(Issue("E_GAP", f"slices end at {cursor}, file is {len(data)} bytes", path))
        # Byte concatenation must reproduce the blob.
        joined = b"".join(extraction.blobs[path][tf["source_ref"]["start_byte"]:tf["source_ref"]["end_byte"]]
                          for _, tf in entries)
        if joined != data:
            issues.append(Issue("E_HASH", "concatenated slices differ from the original blob", path))

    for path in slices_by_path:
        if path not in authorable:
            issues.append(Issue("E_OVERLAP", "non-authorable file appears as a task", path))

    # Provisioning.
    for entry in plan.get("provisioning", []):
        path = entry.get("path")
        if path not in files:
            issues.append(Issue("E_PROVISION", f"provisioning path {path} is not at HEAD", path))
            continue
        if path in slices_by_path:
            issues.append(Issue("E_PROVISION", "provisioning path also has typing tasks", path))
        ref = entry.get("source_ref") or {}
        data = extraction.blobs[path]
        if ref.get("sha256") != files[path]["content_sha256"] or sha256_hex(data) != ref.get("sha256"):
            issues.append(Issue("E_PROVISION", "provisioning sha256 mismatch", path))
        if ref.get("blob_oid") != files[path]["blob_oid"]:
            issues.append(Issue("E_PROVISION", "provisioning blob_oid mismatch", path))
        if entry.get("not_retyped") is not True or entry.get("action") != "materialize":
            issues.append(Issue("E_PROVISION", "provisioning entry must be materialize/not_retyped", path))
        after = entry.get("after_task_id")
        if after is not None and after not in by_id:
            issues.append(Issue("E_PROVISION", "after_task_id is not a task", path))
        if entry.get("phase", {}).get("id") not in phase_ids:
            issues.append(Issue("E_PROVISION", "provisioning phase is unknown", path))
    provisioned = {entry.get("path") for entry in plan.get("provisioning", [])}
    missing = sorted(set(files) - authorable - provisioned)
    if missing:
        issues.append(Issue("E_PROVISION", f"{len(missing)} HEAD files are neither typed nor provisioned"))

    # Milestone structure and placement.
    milestones = plan.get("milestones", [])
    milestone_ids = {m.get("id") for m in milestones}
    for milestone in milestones:
        mid = milestone.get("id")
        after = milestone.get("after_task_id")
        if after not in by_id:
            issues.append(Issue("E_MILESTONE", f"milestone {mid} after_task_id is unknown"))
            continue
        task = by_id[after]
        if task["pass"].get("tier") != "milestone" or task["pass"].get("milestone_id") != mid:
            issues.append(Issue("E_MILESTONE", f"milestone {mid} is not attached to its task", task_id=after))
        commands = milestone.get("commands") or []
        if not commands or not any(c.get("kind") == "test" for c in commands):
            issues.append(Issue("E_MILESTONE", f"milestone {mid} has no test command", task_id=after))
        if not any(c.get("type") == "exec" and c.get("milestone_id") == mid
                   for c in task["pass"].get("checks", [])):
            issues.append(Issue("E_MILESTONE", f"milestone {mid} has no exec check", task_id=after))
        non_doc_after = [
            t for t in tasks
            if t["order"] > task["order"]
            and next(f for f in files.values() if f["path"] == t["target"]["files"][0]["path"])["class"] != "doc"
        ]
        if non_doc_after:
            issues.append(Issue("E_MILESTONE", f"milestone {mid} is before non-doc tasks", task_id=after))
    for task in tasks:
        exec_checks = [c for c in task["pass"].get("checks", []) if c.get("type") == "exec"]
        if exec_checks and task["pass"].get("tier") != "milestone":
            issues.append(Issue("E_MILESTONE", "exec check on a non-milestone task", task_id=task["id"]))
        if task["pass"].get("milestone_id") and task["pass"]["milestone_id"] not in milestone_ids:
            issues.append(Issue("E_MILESTONE", "task references a missing milestone", task_id=task["id"]))

    # Teaching ranges and lengths.
    for task in tasks:
        teaching = task.get("teaching") or {}
        for item in teaching.get("walkthrough", []):
            path = item.get("path")
            if path not in files:
                issues.append(Issue("E_TEACH", f"teaching path {path} is unknown", task_id=task["id"]))
                continue
            max_line = files[path]["lines"]
            if not (1 <= item.get("start_line", 0) <= item.get("end_line", 0) <= max_line):
                issues.append(Issue("E_TEACH", "teaching range outside file", path, task["id"]))
        for key in ("goal", "why_here", "history_note"):
            if len(str(teaching.get(key, ""))) > 4096:
                issues.append(Issue("E_TEACH", f"{key} is too long", task_id=task["id"]))

    # Definitions before uses: flag only hard module-level forward references.
    for path in authorable:
        for issue in _definition_before_use(path, extraction.blobs[path]):
            issues.append(issue)

    return issues


def _definition_before_use(path: str, data: bytes) -> list[Issue]:
    if not path.endswith(".py") or not data:
        return []
    try:
        module = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    defined_at: dict[str, int] = {}
    for index, node in enumerate(module.body):
        targets = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            targets.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    targets.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets.append(node.target.id)
        for target in targets:
            defined_at.setdefault(target, index)
    issues: list[Issue] = []
    for index, node in enumerate(module.body):
        hard_names: set[str] = set()
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                hard_names.update(n.id for n in ast.walk(base) if isinstance(n, ast.Name))
            for decorator in node.decorator_list:
                hard_names.update(n.id for n in ast.walk(decorator) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                hard_names.update(n.id for n in ast.walk(decorator) if isinstance(n, ast.Name))
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                hard_names.update(n.id for n in ast.walk(default) if isinstance(n, ast.Name))
        elif isinstance(node, ast.Assign):
            hard_names.update(n.id for n in ast.walk(node.value) if isinstance(n, ast.Name))
        for name in sorted(hard_names):
            if name in defined_at and defined_at[name] > index:
                issues.append(Issue("E_DEF_USE", f"module-level use of {name} before its definition", path))
    return issues


# --------------------------------------------------------------------------
# Pass checks


def _read(workspace: str, path: str) -> bytes | None:
    try:
        with open(f"{workspace}/{path}", "rb") as handle:
            return handle.read()
    except OSError:
        return None


def run_checks(task: dict, workspace: str, extraction: Extraction, skip_exec: bool = False) -> list[dict]:
    results: list[dict] = []
    for target_file in task["target"]["files"]:
        path = target_file["path"]
        data = _read(workspace, path)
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
            elif data is None:
                detail = "file missing"
            elif kind == "syntax":
                language = _file_language(path, extraction)
                result = parsers.check_syntax(
                    language, data,
                    allow_container_closure=(target_file.get("mode") == "append_in" or language in {
                        parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx", parsers.HTML,
                    }),
                )
                ok = result.get("ok", False)
                detail = json.dumps(result)
            elif kind == "ast_match":
                expected = extraction.blobs[path][: target_file["source_ref"]["end_byte"]]
                language = _file_language(path, extraction)
                ok = parsers.ast_equal(
                    language, data, expected,
                    allow_container_closure=(language in {
                        parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx",
                    }),
                )
                detail = "AST equal" if ok else "AST differs"
            elif kind == "text_match":
                expected = extraction.blobs[path][: target_file["source_ref"]["end_byte"]]
                ok = parsers.text_equal(data, expected)
                detail = "text equal" if ok else "text differs"
            elif kind == "file_sha256":
                ok = sha256_hex(data) == check.get("sha256")
                detail = "sha256 equal" if ok else "sha256 differs"
            elif kind == "exec":
                detail = "exec requires the milestone executor"
            else:
                detail = f"unsupported check {kind}"
            results.append({"type": kind, "path": path, "ok": ok, "detail": detail})
    return results


def _file_language(path: str, extraction: Extraction) -> str:
    for entry in extraction.manifest["files"]:
        if entry["path"] == path:
            return entry["language"]
    return "unknown"
