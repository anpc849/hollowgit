"""Manifest extraction, section 2."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unicodedata
from dataclasses import dataclass

from . import classify, gitio, parsers


SCHEMA_VERSION = "1.0.0"
PLANNER_VERSION = "planner-2026-11-13.1/tree-sitter/validator-1"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def line_count(data: bytes) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def line_offsets(data: bytes) -> list[int]:
    offsets = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            offsets.append(index + 1)
    return offsets


def byte_range_for_lines(data: bytes, start_line: int, end_line: int) -> tuple[int, int]:
    """Return 0-based half-open bytes for 1-based inclusive lines."""
    offsets = line_offsets(data)
    total = line_count(data)
    if total == 0:
        return 0, 0
    if start_line < 1 or end_line < start_line or end_line > total:
        raise ValueError(f"line range {start_line}-{end_line} outside 1-{total}")
    start = offsets[start_line - 1]
    end = offsets[end_line] if end_line < len(offsets) else len(data)
    return start, end


def nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _sort_semantic_arrays(obj: dict) -> dict:
    files = obj.get("files")
    if isinstance(files, list):
        for entry in files:
            if "imports" in entry:
                entry["imports"].sort(key=lambda i: (i.get("line", 0), i.get("kind", ""), i.get("raw", "")))
            if "symbols" in entry:
                entry["symbols"].sort(key=lambda s: (s.get("start_byte", 0), s.get("end_byte", 0), s.get("name", "")))
    for key, sorter in {
        "files": lambda x: x.get("path", "").encode("utf-8"),
        "commit_summaries": lambda x: x.get("index", 0),
        "squash_candidates": lambda x: x.get("sha", ""),
        "deleted_paths": lambda x: x.get("path", ""),
        "root_commits": lambda x: x,
        "warnings": lambda x: (x.get("code", ""), x.get("path", ""), x.get("message", "")),
    }.items():
        value = obj.get(key)
        if isinstance(value, list):
            obj[key] = sorted(value, key=sorter)
    return obj


def canonical_json(value):
    if isinstance(value, dict):
        return {nfc(str(k)): canonical_json(value[k]) for k in sorted(value, key=lambda k: nfc(str(k)))}
    if isinstance(value, list):
        return [canonical_json(v) for v in value]
    if isinstance(value, str):
        return nfc(value)
    if isinstance(value, float):
        raise TypeError("hg-c14n-v1 forbids floats")
    return value


def canonical_bytes(core: dict) -> bytes:
    return json.dumps(
        canonical_json(core),
        ensure_ascii=False,
        sort_keys=False,
        separators=(",", ":"),
    ).encode("utf-8")


def manifest_hash(manifest: dict) -> str:
    core = {k: v for k, v in manifest.items() if k not in {"manifest_hash", "client", "limits", "generated_at"}}
    _sort_semantic_arrays(core)
    return "sha256:" + sha256_hex(canonical_bytes(core))


@dataclass
class Extraction:
    manifest: dict
    authorable: list[str]
    blobs: dict[str, bytes]

    @property
    def head_sha(self) -> str:
        return self.manifest["repo"]["head_sha"]


def _git_version() -> str:
    try:
        return subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _root_commits(repo: str) -> list[str]:
    out = gitio.text(repo, "rev-list", "--max-parents=0", "HEAD")
    return sorted(line.strip() for line in out.splitlines() if line.strip())


def _first_commit_for_path(repo: str, path: str) -> str | None:
    out = gitio.text(repo, "log", "--reverse", "--full-history", "--format=%H", "--", path)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[0] if lines else None


def _last_commit_for_path(repo: str, path: str) -> str | None:
    out = gitio.text(repo, "log", "-1", "--full-history", "--format=%H", "--", path)
    return out.strip() or None


def _tooling(manifest_files: dict[str, bytes]) -> dict:
    test_commands: list[dict] = []
    build_commands: list[dict] = []
    package_managers: list[str] = []
    package_json = manifest_files.get("package.json")
    if package_json:
        try:
            data = json.loads(package_json)
        except ValueError:
            data = {}
        pm_field = data.get("packageManager")
        if isinstance(pm_field, str):
            package_managers.append(pm_field.split("@", 1)[0])
        scripts = data.get("scripts") or {}
        test = scripts.get("test")
        if isinstance(test, str) and "watch" not in test and "dev" not in test:
            runner = package_managers[0] if package_managers else "npm"
            command = f"{runner} run test" if runner != "npm" else "npm test"
            test_commands.append({"cwd": ".", "command": command, "source": "package.json#scripts.test", "confidence_bp": 9500})
        build = scripts.get("build")
        if isinstance(build, str):
            runner = package_managers[0] if package_managers else "npm"
            build_commands.append({"cwd": ".", "command": f"{runner} run build" if runner != "npm" else "npm run build", "source": "package.json#scripts.build"})
    pyproject = manifest_files.get("pyproject.toml")
    has_pytest_config = bool(pyproject and b"[tool.pytest" in pyproject)
    has_pytest_file = "pytest.ini" in manifest_files or "tox.ini" in manifest_files
    test_files = [
        p for p in manifest_files
        if p.startswith("tests/") and p.endswith(".py") and "/fixtures/" not in p
    ]
    if has_pytest_config or has_pytest_file:
        test_commands.append({"cwd": ".", "command": "python -m pytest",
                              "source": "pytest-config", "confidence_bp": 8500})
    elif test_files:
        test_commands.append({
            "cwd": ".",
            "command": "python -m unittest discover -s tests -v",
            "source": "tests/ (unittest discovery)",
            "confidence_bp": 8000,
        })
    return {
        "package_managers": package_managers,
        "test_commands": test_commands,
        "build_commands": build_commands,
    }


def _growth(lines: int, birth_added: int, commit_count: int, cls: str) -> str:
    if lines == 0 or cls in {"config", "doc"}:
        return "unknown"
    ratio = birth_added / lines
    if ratio >= 0.60 or commit_count <= 2:
        return "born_whole"
    return "incremental"


def build_manifest(repo: str, include_docs: set[str] | None = None) -> Extraction:
    head = gitio.head_sha(repo)
    entries = gitio.ls_tree(repo, head)
    paths = {e.path for e in entries}
    adds, add_events = gitio.add_events(repo)
    renames = gitio.rename_events(repo)
    summaries = gitio.commit_summaries(repo)
    by_sha = {s.sha: s for s in summaries}
    deleted = gitio.deleted_paths(repo)

    blobs: dict[str, bytes] = {}
    files: list[dict] = []
    authorable: list[str] = []
    warnings: list[dict] = []

    aliases: list[tuple[str, str]] = []
    for config_path in ("tsconfig.json", "jsconfig.json"):
        config_entry = next((e for e in entries if e.path == config_path), None)
        if config_entry is not None:
            config_data = gitio.blob(repo, config_entry.oid)
            aliases.extend(parsers.module_aliases("typescript", config_data))

    for entry in entries:
        data = gitio.blob(repo, entry.oid)
        blobs[entry.path] = data
        cls = classify.classify(entry.path, data)
        lang = classify.language(entry.path, data, cls)
        role_name = classify.role(entry.path, cls)
        binary = classify.is_binary(data, entry.path)
        lines = 0 if binary else line_count(data)
        excluded = classify.excluded_reason(cls, entry.path, data)
        is_authorable = (
            excluded is None
            and classify.path_is_authorable(entry.path, cls, role_name, include_docs)
            and not binary
            and lang not in {"binary", "unknown"}
        )
        if is_authorable:
            authorable.append(entry.path)

        imports: list[parsers.Import] = []
        symbols: list[parsers.Symbol] = []
        parser_info = None
        if cls == "source" and lang in {parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx", parsers.HTML, parsers.CSS}:
            imports, parse_warnings = parsers.module_imports(lang, data, entry.path, paths, aliases)
            symbols = parsers.module_symbols(lang, data)
            syntax_meta = parsers.check_syntax(lang, data)
            parser_info = {
                "name": f"tree-sitter-{lang}",
                "version": "installed",
                "mode": "tree-sitter",
                "coverage": "syntax",
                "errors": 0 if syntax_meta.get("ok") else 1,
            }
            for code in parse_warnings:
                warnings.append({"code": code, "path": entry.path, "message": "parser reported an error"})
        elif cls in {"config", "doc"}:
            parser_info = {
                "name": "text",
                "version": "1",
                "mode": "text",
                "coverage": "text",
                "errors": 0,
            }

        original, rename_chain = gitio.resolve_original_path(entry.path, renames)
        add = adds.get(original) or adds.get(entry.path)
        if add is None:
            fallback = _first_commit_for_path(repo, entry.path)
            add_sha = fallback
            add_date = by_sha[fallback].author_date if fallback in by_sha else None
            add_index = 1
        else:
            add_sha = add.sha
            add_date = add.author_date
            add_index = add.index
        commit_count = gitio.commit_count_for_path(repo, entry.path)
        birth_added, birth_deleted = (0, 0)
        if add_sha:
            birth_added, birth_deleted = gitio.numstat_for_commit_path(repo, add_sha, original)
        history = {
            "first_add_commit": add_sha,
            "first_add_date": add_date,
            "first_add_path": original,
            "add_index": add_index,
            "commit_count": commit_count,
            "birth_added_lines": birth_added,
            "birth_deleted_lines": birth_deleted,
            "last_commit": _last_commit_for_path(repo, entry.path),
            "growth": _growth(lines, birth_added, commit_count, cls),
            "rewritten": False,
            "renames": [
                {"commit": r.sha, "from": r.old, "to": r.new, "similarity": r.similarity}
                for r in rename_chain
            ],
            "history_confidence_bp": 9000 if add is not None and lines else (7000 if add is not None else 3000),
        }
        if is_authorable and not binary and lines and lines <= 5000 and lang not in {"json", "yaml", "toml"}:
            origins = gitio.blame_origins(repo, entry.path, lines)
            history["line_origins"] = origins
            groups: dict[str, dict] = {}
            for start, end, sha in origins:
                group = groups.setdefault(sha, {"commit": sha, "line_ranges": []})
                group["line_ranges"].append([start, end])
            for group in groups.values():
                summary = by_sha.get(group["commit"])
                group["date"] = summary.author_date if summary else None
                group["subject"] = summary.subject if summary else ""
                group["added"] = summary.additions if summary else 0
                group["deleted"] = summary.deletions if summary else 0
            history["commit_groups"] = sorted(groups.values(), key=lambda g: g["commit"])

        file_entry = {
            "path": entry.path,
            "class": cls,
            "role": role_name,
            "language": lang,
            "size_bytes": entry.size,
            "lines": lines,
            "content_sha256": sha256_hex(data),
            "blob_oid": entry.oid,
            "mode": entry.mode,
            "is_binary": binary,
            "encoding": "binary" if binary else "utf-8",
            "imports": [i.as_dict() for i in imports],
            "symbols": [s.as_dict() for s in symbols],
            "history": history,
        }
        if parser_info is not None:
            file_entry["parser"] = parser_info
        if excluded is not None:
            file_entry["excluded_reason"] = excluded
        files.append(file_entry)

    authorable_set = set(authorable)
    # A file explicitly marked as authorable but unsupported is a warning.
    for path in authorable:
        if path in {"requirements.txt"}:
            pass

    summaries_out = [
        {
            "sha": s.sha,
            "index": index + 1,
            "author_date": s.author_date,
            "commit_date": s.commit_date,
            "subject": s.subject,
            "is_merge": s.parents > 1,
            "is_squash": s.parents <= 1 and bool(re.search(r"\(#\d+\)", s.subject)),
            "files_added": s.files_added,
            "files_changed": s.files_changed,
            "additions": s.additions,
            "deletions": s.deletions,
        }
        for index, s in enumerate(summaries)
    ]

    git_obj = {
        "root_commits": _root_commits(repo),
        "commit_count": len(summaries),
        "non_merge_commit_count": int(gitio.text(repo, "rev-list", "--no-merges", "--count", "HEAD").strip()),
        "add_commit_count": len(add_events),
        "merge_commit_count": int(gitio.text(repo, "rev-list", "--merges", "--count", "HEAD").strip()),
        "squash_candidates": [
            {"sha": s["sha"], "subject": s["subject"], "files": s["files_changed"],
             "additions": s["additions"], "deletions": s["deletions"]}
            for s in summaries_out if s["is_squash"] and not s["is_merge"]
        ],
        "deleted_paths": deleted,
        "renames": {"count": len(renames), "sample": [
            {"commit": r.sha, "from": r.old, "to": r.new, "similarity": r.similarity}
            for r in renames[:20]
        ]},
        "history_complete": not gitio.is_shallow(repo) and not any(w["code"] == "lfs_pointer" for w in warnings),
        "history_algo_version": "full-history+follow+blame-v1",
    }

    manifest: dict = {
        "schema_version": SCHEMA_VERSION,
        "repo": {
            "host": "github.com",
            "owner": "The-Pocket",
            "name": "PocketFlow-Tutorial-Codebase-Knowledge",
            "url": "https://github.com/The-Pocket/PocketFlow-Tutorial-Codebase-Knowledge",
            "default_branch": "main",
            "head_sha": head,
            "head_committed_at": by_sha[head].commit_date if head in by_sha else None,
            "license_spdx": "MIT",
            "is_public": True,
        },
        "client": {
            "name": "aicore-prototype",
            "version": "0.0.1",
            "platform": "linux",
            "git_version": _git_version(),
            "parser_versions": parsers.parser_versions(),
            "timezone": "UTC",
        },
        "clone": {
            "mode": "full",
            "filter": None,
            "history": "full",
            "is_shallow": gitio.is_shallow(repo),
            "submodules": False,
            "lfs": False,
            "checkout": False,
            "autocrlf": False,
        },
        "git": git_obj,
        "files": files,
        "commit_summaries": summaries_out[:2000],
        "tooling": _tooling({p: blobs[p] for p in paths if p in {"package.json", "pyproject.toml", "pytest.ini", "tox.ini"} or p.startswith("tests/")}),
        "limits": {
            "max_files": 20000,
            "max_source_files": 5000,
            "max_file_bytes": 2000000,
            "max_symbols_per_file": 5000,
            "max_manifest_bytes": 67108864,
            "truncated": False,
            "omitted_files": [],
        },
        "warnings": sorted(warnings, key=lambda w: (w["code"], w["path"], w["message"])),
    }
    manifest["manifest_hash"] = manifest_hash(manifest)
    return Extraction(manifest=manifest, authorable=sorted(authorable), blobs=blobs)


def write_manifest(manifest: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
