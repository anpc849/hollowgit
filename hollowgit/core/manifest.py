"""Manifest extraction, canonicalisation (hg-c14n-v1), and bounded teaching excerpts."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import unicodedata
from dataclasses import dataclass

from . import classify, gitio, parsers


SCHEMA_VERSION = "1.0.0"
PLANNER_VERSION = "planner-2026-11-21.5/ast-only/validator-1"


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


def _infer_repo_identity(repo: str, repo_meta: dict | None = None) -> dict:
    """Resolve repo identity from explicit metadata, git origin remote, or folder name."""
    host = "github.com"
    owner = "local"
    name = os.path.basename(os.path.abspath(repo)) or "repo"
    url = f"https://github.com/{owner}/{name}"
    is_public = False

    origin = gitio.origin_url(repo)
    if origin:
        match = re.match(r"^(?:https?://|git@)github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", origin)
        if match:
            owner, name = match.group(1), match.group(2)
            url = f"https://github.com/{owner}/{name}"
            is_public = True

    if repo_meta:
        host = repo_meta.get("host", host)
        owner = repo_meta.get("owner", owner)
        name = repo_meta.get("name", name)
        url = repo_meta.get("url", f"https://{host}/{owner}/{name}")
        is_public = bool(repo_meta.get("is_public", is_public))

    return {
        "host": host,
        "owner": owner,
        "name": name,
        "url": url,
        "is_public": is_public,
    }


def _detect_license_spdx(blobs: dict[str, bytes]) -> str:
    for candidate in ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE"):
        raw = blobs.get(candidate)
        if not raw:
            continue
        text = raw[:4096].decode("utf-8", "replace")
        if "MIT License" in text or "Permission is hereby granted, free of charge" in text:
            return "MIT"
        if "Apache License" in text and "2.0" in text:
            return "Apache-2.0"
        if "GNU GENERAL PUBLIC LICENSE" in text:
            return "GPL"
        if "BSD 3-Clause" in text:
            return "BSD-3-Clause"
        if "ISC License" in text:
            return "ISC"
    return "UNKNOWN"


ALLOWED_PACKAGE_MANAGERS = {"npm", "yarn", "pnpm", "bun"}
MAX_MANIFEST_FILES = 20_000
MAX_MANIFEST_FILE_BYTES = 2_000_000


def _tooling(manifest_files: dict[str, bytes], all_paths: set[str]) -> dict:
    """Detect test/build commands following spec 10.4 decision 1."""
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
        if isinstance(pm_field, str) and pm_field.strip():
            candidate_pm = pm_field.split("@", 1)[0].strip().lower()
            if candidate_pm in ALLOWED_PACKAGE_MANAGERS:
                package_managers.append(candidate_pm)
        # Fall back to lockfile detection per 10.4 decision 1.
        for lockfile, pm in (
            ("bun.lock", "bun"),
            ("bun.lockb", "bun"),
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("package-lock.json", "npm"),
        ):
            if lockfile in all_paths and pm not in package_managers:
                package_managers.append(pm)
        runner = package_managers[0] if package_managers else "npm"
        scripts = data.get("scripts") or {}
        test = scripts.get("test")
        if isinstance(test, str) and "watch" not in test and "dev" not in test:
            command = "npm test" if runner == "npm" else f"{runner} run test"
            test_commands.append({
                "cwd": ".",
                "command": command,
                "source": "package.json#scripts.test",
                "confidence_bp": 9500,
            })
        build = scripts.get("build")
        if isinstance(build, str):
            build_commands.append({
                "cwd": ".",
                "command": f"{runner} run build",
                "source": "package.json#scripts.build",
            })

    pyproject = manifest_files.get("pyproject.toml")
    has_pytest_config = bool(pyproject and b"[tool.pytest" in pyproject)
    has_pytest_file = "pytest.ini" in all_paths or "tox.ini" in all_paths
    test_files = [
        p for p in all_paths
        if p.startswith("tests/") and p.endswith(".py") and "/fixtures/" not in p
    ]
    if has_pytest_config or has_pytest_file:
        test_commands.append({
            "cwd": ".",
            "command": "python -m pytest",
            "source": "pytest-config",
            "confidence_bp": 8500,
        })
    elif test_files:
        test_commands.append({
            "cwd": ".",
            "command": "python -m unittest discover -s tests -v",
            "source": "tests/ (unittest discovery)",
            "confidence_bp": 8000,
        })

    cmake = manifest_files.get("CMakeLists.txt")
    if cmake:
        build_commands.append({
            "cwd": ".",
            "command": "cmake -B build",
            "source": "CMakeLists.txt",
        })
        build_commands.append({
            "cwd": ".",
            "command": "cmake --build build",
            "source": "CMakeLists.txt",
        })
        if re.search(rb"\b(?:enable_testing|add_test)\s*\(", cmake, re.I):
            test_commands.extend([
                {
                    "cwd": ".",
                    "kind": "build",
                    "command": "cmake -B build",
                    "source": "CMakeLists.txt",
                    "confidence_bp": 8500,
                },
                {
                    "cwd": ".",
                    "kind": "build",
                    "command": "cmake --build build",
                    "source": "CMakeLists.txt",
                    "confidence_bp": 8500,
                },
                {
                    "cwd": ".",
                    "kind": "test",
                    "command": "ctest --test-dir build --output-on-failure",
                    "source": "CMakeLists.txt",
                    "confidence_bp": 8500,
                },
            ])
    else:
        makefile = manifest_files.get("Makefile") or manifest_files.get("GNUmakefile")
        if makefile:
            build_commands.append({
                "cwd": ".",
                "command": "make",
                "source": "Makefile",
            })
            if re.search(rb"^test\s*:", makefile, re.M):
                test_commands.append({
                    "cwd": ".",
                    "kind": "test",
                    "command": "make test",
                    "source": "Makefile#test",
                    "confidence_bp": 8500,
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


def _extract_cut_points(lang: str, data: bytes, symbols: list[dict], total_lines: int) -> list[dict]:
    """Extract deterministic byte offsets & prefix hashes for >400-line split candidates."""
    if total_lines <= 400:
        return []
    offsets = line_offsets(data)
    candidates: dict[int, str | None] = {}
    if lang == parsers.HTML:
        candidates = parsers.html_cut_candidates(data)
    else:
        top_level = [s for s in symbols if s.get("parent") is None]
        for sym in top_level:
            if 1 < sym["start_line"] <= total_lines:
                candidates.setdefault(sym["start_line"], None)
            if sym.get("kind") in {"class", "component", "interface", "struct", "namespace"}:
                methods = [
                    s for s in symbols
                    if s.get("parent") == sym.get("name")
                    and sym["start_line"] < s["start_line"] <= sym["end_line"]
                ]
                span = sym["end_line"] - sym["start_line"] + 1
                if span > 400 and len(methods) >= 3:
                    for method in methods:
                        if sym["start_line"] < method["start_line"] <= total_lines:
                            candidates.setdefault(method["start_line"], sym["name"])
    points: list[dict] = []
    for line in sorted(candidates):
        if 1 < line <= len(offsets):
            start_byte = offsets[line - 1]
            points.append({
                "line": line,
                "start_byte": start_byte,
                "prefix_sha256": sha256_hex(data[:start_byte]),
                "container": candidates[line],
            })
    return points


def _detect_squashed_history(summaries_out: list[dict], authorable_count: int,
                             add_events_count: int) -> bool:
    """Heuristic from spec 10.1 / 10.4 #2 for squashed or imported repos."""
    if authorable_count < 8:
        return False
    if len(summaries_out) <= 2 and authorable_count >= 10:
        return True
    if add_events_count <= 1 and authorable_count >= 10:
        return True
    squash_count = sum(1 for s in summaries_out if s.get("is_squash"))
    if summaries_out and squash_count / len(summaries_out) >= 0.70 and len(summaries_out) >= 5:
        return True
    return False


def build_manifest(
    repo: str,
    include_docs: set[str] | None = None,
    repo_meta: dict | None = None,
    clone_info: dict | None = None,
    subpath: str | None = None,
    on_progress=None,
) -> Extraction:
    head = gitio.head_sha(repo)
    raw_subpath = subpath if subpath is not None else ((repo_meta or {}).get("subpath") or "")
    clean_subpath = "/".join(p for p in str(raw_subpath).strip("/").split("/") if p)
    if clean_subpath and any(part in {".", ".."} or "\\" in part for part in clean_subpath.split("/")):
        raise ValueError(f"Invalid repository subfolder path: {raw_subpath!r}")
    prefix = f"{clean_subpath}/" if clean_subpath else ""

    all_entries_raw = gitio.ls_tree_all(repo, head)
    if prefix:
        all_entries = [
            gitio.TreeEntry(e.mode, e.kind, e.oid, e.size, e.path[len(prefix):])
            for e in all_entries_raw
            if e.path.startswith(prefix) and len(e.path) > len(prefix)
        ]
        if not all_entries:
            raise ValueError(f"Subfolder '{clean_subpath}' was not found in repository at {head[:7]}")
    else:
        all_entries = all_entries_raw

    entries = [e for e in all_entries if e.kind == "blob"]
    submodules_present = any(e.mode == "160000" for e in all_entries) or any(
        e.path == ".gitmodules" for e in entries
    )
    paths = {e.path for e in entries}
    cpp_only_exts = {".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++", ".inl", ".ipp", ".tpp"}
    has_cpp_sources = any(classify.ext(p) in cpp_only_exts for p in paths)
    adds, add_events = gitio.add_events(repo)
    renames = gitio.rename_events(repo)
    summaries = gitio.commit_summaries(repo)
    by_sha = {s.sha: s for s in summaries}
    deleted_raw = gitio.deleted_paths(repo)
    if prefix:
        deleted = [
            {**d, "path": d["path"][len(prefix):]}
            for d in deleted_raw
            if d["path"].startswith(prefix) and len(d["path"]) > len(prefix)
        ]
    else:
        deleted = deleted_raw

    blobs: dict[str, bytes] = {}
    files: list[dict] = []
    authorable: list[str] = []
    warnings: list[dict] = []

    if submodules_present:
        warnings.append({
            "code": "submodules_excluded",
            "path": ".gitmodules",
            "message": "git submodules detected and excluded from authoring in MVP",
        })

    aliases: list[tuple[str, str]] = []
    for config_path in ("tsconfig.json", "jsconfig.json"):
        config_entry = next((e for e in entries if e.path == config_path), None)
        if config_entry is not None:
            config_data = gitio.blob(repo, config_entry.oid)
            aliases.extend(parsers.module_aliases("typescript", config_data))

    lfs_present = False
    gitattributes_entry = next((e for e in entries if e.path == ".gitattributes"), None)
    if gitattributes_entry is not None:
        ga_data = gitio.blob(repo, gitattributes_entry.oid)
        if b"filter=lfs" in ga_data:
            lfs_present = True
            warnings.append({
                "code": "lfs_detected",
                "path": ".gitattributes",
                "message": "Git LFS tracked files detected; LFS blobs are excluded in MVP",
            })

    truncated = False
    omitted_files: list[str] = []
    if len(entries) > MAX_MANIFEST_FILES:
        truncated = True
        omitted_files.extend(e.path for e in entries[MAX_MANIFEST_FILES : MAX_MANIFEST_FILES + 50])
        warnings.append({
            "code": "max_files_truncated",
            "path": "",
            "message": f"repository has {len(entries)} files; capped at {MAX_MANIFEST_FILES}",
        })
        entries = entries[:MAX_MANIFEST_FILES]

    total_entries = len(entries)
    progress_stride = max(1, min(25, (total_entries // 10) or 1))
    if on_progress is not None:
        try:
            on_progress({
                "stage": "manifest",
                "step": 2,
                "total_steps": 5,
                "percent": 22,
                "label": "Analyzing repository",
                "detail": f"Scanning {total_entries} files...",
                "meta": {"total_files": total_entries},
            })
        except Exception:
            pass

    for entry_idx, entry in enumerate(entries, start=1):
        if on_progress is not None and (entry_idx == total_entries or entry_idx % progress_stride == 0):
            try:
                pct = 22 + int(22 * entry_idx / max(1, total_entries))
                on_progress({
                    "stage": "manifest",
                    "step": 2,
                    "total_steps": 5,
                    "percent": min(44, pct),
                    "label": "Analyzing repository",
                    "detail": f"Analyzing files ({entry_idx}/{total_entries})...",
                    "meta": {"total_files": total_entries, "authorable": len(authorable)},
                })
            except Exception:
                pass
        if entry.size > MAX_MANIFEST_FILE_BYTES:
            # Avoid loading multi-megabyte blobs into RAM; record as excluded binary/oversized.
            truncated = True
            if len(omitted_files) < 100:
                omitted_files.append(entry.path)
            warnings.append({
                "code": "file_too_large",
                "path": entry.path,
                "message": f"file size ({entry.size} bytes) exceeds {MAX_MANIFEST_FILE_BYTES}-byte limit; excluded",
            })
            continue
        data = gitio.blob(repo, entry.oid)
        blobs[entry.path] = data
        if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
            lfs_present = True
            warnings.append({
                "code": "lfs_pointer",
                "path": entry.path,
                "message": "file is a Git LFS pointer and excluded from authoring",
            })
        cls = classify.classify(entry.path, data, mode=entry.mode)
        lang = classify.language(entry.path, data, cls)
        if (
            cls == "source"
            and lang == parsers.C
            and classify.ext(entry.path) == ".h"
            and has_cpp_sources
            and not parsers.parse_ok(data, parsers.C)[0]
            and parsers.parse_ok(data, parsers.CPP)[0]
        ):
            lang = parsers.CPP
        role_name = classify.role(entry.path, cls)
        binary = classify.is_binary(data, entry.path)
        lines = 0 if binary else line_count(data)
        excluded = classify.excluded_reason(cls, entry.path, data, mode=entry.mode)
        if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
            excluded = "lfs_pointer"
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
        file_directives: list[dict] = []
        if cls == "source" and lang in {
            parsers.C, parsers.CPP,
            parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT,
            parsers.TSX, "jsx", parsers.HTML, parsers.CSS,
        }:
            imports, parse_warnings = parsers.module_imports(lang, data, entry.path, paths, aliases)
            symbols = parsers.module_symbols(lang, data)
            parse_meta = parsers.parse_status(lang, data)
            parser_info = {
                "name": f"tree-sitter-{lang}",
                "version": "installed",
                "mode": "tree-sitter",
                "coverage": "parsed",
                "errors": 0 if parse_meta.get("ok") else 1,
            }
            for code in parse_warnings:
                warnings.append({"code": code, "path": entry.path, "message": "parser reported an error"})
            if lang in parsers.DIRECTIVE_LANGUAGES:
                file_directives = parsers.directives(lang, data)
        elif cls in {"config", "doc"}:
            parser_info = {
                "name": "text",
                "version": "1",
                "mode": "text",
                "coverage": "text",
                "errors": 0,
            }

        git_path = prefix + entry.path
        original, rename_chain = gitio.resolve_original_path(git_path, renames)
        add = adds.get(original) or adds.get(git_path)
        if add is None:
            fallback = _first_commit_for_path(repo, git_path)
            add_sha = fallback
            add_date = by_sha[fallback].author_date if fallback in by_sha else None
            add_index = 1
        else:
            add_sha = add.sha
            add_date = add.author_date
            add_index = add.index
        commit_count = gitio.commit_count_for_path(repo, git_path)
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
            "last_commit": _last_commit_for_path(repo, git_path),
            "growth": _growth(lines, birth_added, commit_count, cls),
            "rewritten": False,
            "renames": [
                {"commit": r.sha, "from": r.old, "to": r.new, "similarity": r.similarity}
                for r in rename_chain
            ],
            "history_confidence_bp": 9000 if add is not None and lines else (7000 if add is not None else 3000),
        }
        if is_authorable and not binary and lines and lines <= 5000 and lang not in {"json", "yaml", "toml"}:
            try:
                origins = gitio.blame_origins(repo, git_path, lines)
            except gitio.GitError:
                origins = None
                warnings.append({
                    "code": "blame_skipped",
                    "path": entry.path,
                    "message": "git blame line count mismatch or timeout; skipped per-line blame",
                })
            if origins:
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

        symbol_dicts = [s.as_dict() for s in symbols]
        cut_points = _extract_cut_points(lang, data, symbol_dicts, lines) if is_authorable else []

        file_entry: dict = {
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
            "symbols": symbol_dicts,
            "history": history,
        }
        if parser_info is not None:
            file_entry["parser"] = parser_info
        if excluded is not None:
            file_entry["excluded_reason"] = excluded
        if cut_points:
            file_entry["cut_points"] = cut_points
        if file_directives:
            file_entry["directives"] = file_directives
        files.append(file_entry)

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

    shallow = gitio.is_shallow(repo)
    squashed = _detect_squashed_history(summaries_out, len(authorable), len(add_events))
    if shallow:
        warnings.append({
            "code": "shallow_clone",
            "path": "",
            "message": "shallow clone detected; history ordering degraded to AST/dependency order",
        })
    if squashed:
        warnings.append({
            "code": "squashed_history",
            "path": "",
            "message": "squashed or bulk-imported history detected; ordering relies on dependencies and AST",
        })

    identity = _infer_repo_identity(repo, repo_meta)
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
        "history_complete": not shallow and not squashed and not lfs_present,
        "history_degraded": shallow or squashed,
        "history_algo_version": "full-history+follow+blame-v1",
    }

    clone_block = {
        "mode": (clone_info or {}).get("mode", "full"),
        "filter": (clone_info or {}).get("filter_used"),
        "history": "shallow" if shallow else "full",
        "is_shallow": shallow,
        "submodules": submodules_present,
        "lfs": lfs_present,
        "checkout": False,
        "autocrlf": False,
    }

    repo_obj = {
        "host": identity["host"],
        "owner": identity["owner"],
        "name": identity["name"],
        "url": identity["url"],
        "default_branch": gitio.default_branch(repo),
        "head_sha": head,
        "head_committed_at": by_sha[head].commit_date if head in by_sha else None,
        "license_spdx": _detect_license_spdx(blobs),
        "is_public": identity["is_public"],
    }
    if clean_subpath:
        repo_obj["subpath"] = clean_subpath

    manifest: dict = {
        "schema_version": SCHEMA_VERSION,
        "repo": repo_obj,
        "client": {
            "name": "hollowgit-mvp",
            "version": "0.1.0",
            "platform": platform.system().lower(),
            "git_version": _git_version(),
            "parser_versions": parsers.parser_versions(),
            "timezone": "UTC",
        },
        "clone": clone_block,
        "git": git_obj,
        "files": files,
        "commit_summaries": summaries_out[:2000],
        "tooling": _tooling(
            {
                p: blobs[p]
                for p in paths
                if p in {"package.json", "pyproject.toml", "pytest.ini", "tox.ini", "CMakeLists.txt", "Makefile", "GNUmakefile"}
            },
            paths,
        ),
        "limits": {
            "max_files": MAX_MANIFEST_FILES,
            "max_source_files": 5000,
            "max_file_bytes": MAX_MANIFEST_FILE_BYTES,
            "max_symbols_per_file": 5000,
            "max_manifest_bytes": 67108864,
            "truncated": truncated,
            "omitted_files": omitted_files,
        },
        "warnings": sorted(warnings, key=lambda w: (w["code"], w["path"], w["message"])),
    }
    manifest["manifest_hash"] = manifest_hash(manifest)
    return Extraction(manifest=manifest, authorable=sorted(authorable), blobs=blobs)


_README_PRIORITY = ("readme.md", "readme.markdown", "readme.rst", "readme.txt", "readme")


def find_readme_path(paths) -> str | None:
    """Locate the root-level README file (case-insensitive) if present."""
    root_candidates: dict[str, str] = {}
    for p in paths:
        if not isinstance(p, str) or "/" in p:
            continue
        low = p.lower()
        if low in _README_PRIORITY or low.startswith("readme."):
            root_candidates.setdefault(low, p)
    for name in _README_PRIORITY:
        if name in root_candidates:
            return root_candidates[name]
    for low in sorted(root_candidates):
        return root_candidates[low]
    return None


def build_teaching_excerpts(
    extraction: Extraction,
    max_total_bytes: int = 240_000,
    max_per_file_bytes: int = 32_000,
    max_readme_bytes: int = 12_000,
) -> dict[str, str]:
    """Build bounded client-uploaded excerpts for server-side LLM teaching (10.3 #6).

    Always includes the root README (if present) first so the server LLM can extract
    structured project context and runtime prerequisites for every repository.
    """
    excerpts: dict[str, str] = {}
    used = 0

    readme_path = find_readme_path(extraction.blobs.keys())
    if readme_path:
        raw_readme = extraction.blobs.get(readme_path)
        if raw_readme:
            snippet = raw_readme[:max_readme_bytes]
            excerpts[readme_path] = snippet.decode("utf-8", "replace")
            used += len(snippet)

    for path in extraction.authorable:
        if path in excerpts:
            continue
        blob = extraction.blobs.get(path)
        if not blob:
            continue
        snippet = blob[:max_per_file_bytes]
        if used + len(snippet) > max_total_bytes:
            remaining = max_total_bytes - used
            if remaining < 256:
                break
            snippet = snippet[:remaining]
        excerpts[path] = snippet.decode("utf-8", "replace")
        used += len(snippet)
    return excerpts
