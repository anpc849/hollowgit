"""Read-only git object/history access and safe --no-checkout cloning."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from typing import Iterable

DEFAULT_GIT_TIMEOUT_S = 60.0
CLONE_TIMEOUT_S = 300.0


class GitError(RuntimeError):
    pass


def rmtree_force(path: str) -> None:
    """Remove a directory tree cleanly on both POSIX and Windows (handles read-only .git pack files)."""
    if not os.path.exists(path):
        return

    def _on_error(func, target_path, _exc_info=None):
        try:
            os.chmod(target_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target_path)

    try:
        shutil.rmtree(path, onexc=_on_error)
    except TypeError:
        shutil.rmtree(path, onerror=_on_error)


def _safe_git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    return env


def _safe_git_config_args() -> list[str]:
    return [
        "-c", "protocol.ext.allow=never",
        "-c", "core.fsmonitor=false",
        "-c", f"core.hooksPath={os.devnull}",
    ]


def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _run_popen(cmd: list[str], *, env: dict[str, str], timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        stdout_b, stderr_b = proc.communicate(timeout=timeout_s)
    except BaseException:
        _terminate_proc(proc)
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout_b, stderr_b)


def _run(repo: str, *args: str, timeout_s: float = DEFAULT_GIT_TIMEOUT_S) -> bytes:
    cmd = ["git", *_safe_git_config_args(), "-C", repo, "--no-optional-locks", *args]
    try:
        proc = _run_popen(cmd, env=_safe_git_env(), timeout_s=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git command timed out after {timeout_s}s: {' '.join(args[:3])}") from exc
    if proc.returncode != 0:
        raise GitError(
            f"{' '.join(cmd)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout


def text(repo: str, *args: str) -> str:
    return _run(repo, *args).decode("utf-8", "replace")


def head_sha(repo: str) -> str:
    return text(repo, "rev-parse", "HEAD").strip()


def default_branch(repo: str) -> str:
    try:
        ref = text(repo, "symbolic-ref", "--short", "HEAD").strip()
        if ref:
            return ref
    except GitError:
        pass
    try:
        ref = text(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        if ref.startswith("origin/"):
            return ref[len("origin/"):]
        if ref:
            return ref
    except GitError:
        pass
    return "main"


def origin_url(repo: str) -> str | None:
    try:
        url = text(repo, "remote", "get-url", "origin").strip()
    except GitError:
        return None
    if not url:
        return None
    # Strip any embedded credentials if present.
    url = re.sub(r"^(https?://)[^/@]+@", r"\1", url)
    return url


def is_shallow(repo: str) -> bool:
    return text(repo, "rev-parse", "--is-shallow-repository").strip() == "true"


def partial_clone_filter(repo: str) -> str | None:
    try:
        value = text(repo, "config", "--get", "remote.origin.partialclonefilter").strip()
        return value or None
    except GitError:
        return None


@dataclass(frozen=True)
class CloneResult:
    path: str
    head_sha: str
    mode: str
    filter_used: str | None
    warnings: list[dict]


def clone_no_checkout(
    source_url: str,
    dest_dir: str,
    try_partial_filter: bool = True,
    branch: str | None = None,
    timeout_s: float = CLONE_TIMEOUT_S,
) -> CloneResult:
    """Clone into ``dest_dir`` with --no-checkout, core.autocrlf=false, no submodules/LFS."""
    if not isinstance(source_url, str) or not source_url.strip():
        raise GitError("clone source_url must be non-empty")
    if branch is not None and (not isinstance(branch, str) or branch.startswith("-") or "\0" in branch):
        raise GitError(f"unsafe git ref/branch: {branch!r}")

    os.makedirs(os.path.dirname(os.path.abspath(dest_dir)), exist_ok=True)
    if os.path.exists(dest_dir):
        rmtree_force(dest_dir)

    warnings: list[dict] = []
    env = _safe_git_env()

    def _run_clone(extra_args: list[str], target_branch: str | None) -> subprocess.CompletedProcess:
        cmd = [
            "git",
            *_safe_git_config_args(),
            "clone", "--no-checkout",
            "-c", "core.autocrlf=false",
            "-c", "submodule.recurse=false",
        ]
        if target_branch:
            cmd.extend(["--branch", target_branch])
        cmd.extend(extra_args)
        cmd.extend(["--", source_url, dest_dir])
        try:
            return _run_popen(cmd, env=env, timeout_s=timeout_s)
        except subprocess.TimeoutExpired as exc:
            rmtree_force(dest_dir)
            raise GitError(f"git clone timed out after {timeout_s}s") from exc
        except BaseException:
            rmtree_force(dest_dir)
            raise

    used_filter: str | None = None
    if try_partial_filter and source_url.startswith("https://"):
        proc = _run_clone(["--filter=blob:limit=1m"], branch)
        if proc.returncode != 0 and branch:
            # Ref might be a commit SHA rather than a branch/tag name; clone default branch and resolve.
            rmtree_force(dest_dir)
            proc_sha = _run_clone(["--filter=blob:limit=1m"], None)
            if proc_sha.returncode == 0:
                try:
                    resolved = text(dest_dir, "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}").strip()
                    _run(dest_dir, "update-ref", "--no-deref", "HEAD", resolved)
                    proc = proc_sha
                except GitError:
                    rmtree_force(dest_dir)
        if proc.returncode != 0:
            rmtree_force(dest_dir)
            warnings.append({
                "code": "filter_ignored",
                "path": "",
                "message": "partial clone filter rejected; fell back to full clone",
            })
            proc = _run_clone([], branch)
            if proc.returncode != 0:
                rmtree_force(dest_dir)
                raise GitError(proc.stderr.decode("utf-8", "replace").strip())
        else:
            used_filter = partial_clone_filter(dest_dir)
            if not used_filter:
                warnings.append({
                    "code": "filter_ignored",
                    "path": "",
                    "message": "server ignored partial clone filter; using full clone",
                })
    else:
        proc = _run_clone([], branch)
        if proc.returncode != 0 and branch:
            rmtree_force(dest_dir)
            proc_sha = _run_clone([], None)
            if proc_sha.returncode == 0:
                try:
                    resolved = text(dest_dir, "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}").strip()
                    _run(dest_dir, "update-ref", "--no-deref", "HEAD", resolved)
                    proc = proc_sha
                except GitError:
                    rmtree_force(dest_dir)
        if proc.returncode != 0:
            rmtree_force(dest_dir)
            raise GitError(proc.stderr.decode("utf-8", "replace").strip())

    return CloneResult(
        path=dest_dir,
        head_sha=head_sha(dest_dir),
        mode="partial" if used_filter else "full",
        filter_used=used_filter,
        warnings=warnings,
    )


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str
    size: int
    path: str


def ls_tree_all(repo: str, commit: str = "HEAD") -> list[TreeEntry]:
    """Return all entries (including submodules/commits) in ``commit`` sorted by path."""
    entries: list[TreeEntry] = []
    for line in text(repo, "ls-tree", "-r", "-l", "-z", commit).split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, kind, oid, size_str = meta.split()
        size = 0 if size_str == "-" else int(size_str)
        entries.append(TreeEntry(mode, kind, oid, size, path))
    entries.sort(key=lambda e: e.path.encode("utf-8"))
    return entries


def ls_tree(repo: str, commit: str = "HEAD") -> list[TreeEntry]:
    """Return every blob in ``commit`` sorted by path."""
    return [e for e in ls_tree_all(repo, commit) if e.kind == "blob"]


def blob(repo: str, oid: str) -> bytes:
    return _run(repo, "cat-file", "blob", oid)


def blob_at(repo: str, commit: str, path: str) -> bytes:
    return _run(repo, "cat-file", "blob", f"{commit}:{path}")


def git_blob_oid(data: bytes, object_format: str = "sha1") -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    if object_format == "sha1":
        return hashlib.sha1(header + data).hexdigest()
    if object_format == "sha256":
        return hashlib.sha256(header + data).hexdigest()
    raise GitError(f"unsupported object format: {object_format}")


def object_format(repo: str) -> str:
    return text(repo, "rev-parse", "--show-object-format").strip()


@dataclass(frozen=True)
class AddEvent:
    sha: str
    author_date: str
    commit_date: str
    subject: str
    index: int


@dataclass(frozen=True)
class RenameEvent:
    sha: str
    author_date: str
    old: str
    new: str
    similarity: int


def _parse_headers(raw: str) -> Iterable[tuple[list[str], list[str]]]:
    header: list[str] | None = None
    payload: list[str] = []
    for line in raw.splitlines():
        if line.startswith("@@"):
            if header is not None:
                yield header, payload
            header = line[2:].split("|", 3)
            payload = []
        elif line.strip() and header is not None:
            payload.append(line)
    if header is not None:
        yield header, payload


def add_events(repo: str) -> tuple[dict[str, AddEvent], list[AddEvent]]:
    raw = text(
        repo,
        "log",
        "--reverse",
        "--no-merges",
        "--full-history",
        "--diff-filter=A",
        "--name-status",
        "--format=@@%H|%aI|%cI|%s",
    )
    by_path: dict[str, AddEvent] = {}
    events: list[AddEvent] = []
    for header, payload in _parse_headers(raw):
        sha, author_date, commit_date, subject = header
        added = []
        for line in payload:
            parts = line.split("\t")
            if parts[0].startswith("A") and len(parts) == 2:
                added.append(parts[1])
        if not added:
            continue
        event = AddEvent(sha, author_date, commit_date, subject, len(events) + 1)
        events.append(event)
        for path in added:
            by_path.setdefault(path, event)
    return by_path, events


def rename_events(repo: str) -> list[RenameEvent]:
    raw = text(
        repo,
        "log",
        "--reverse",
        "--no-merges",
        "--full-history",
        "-M",
        "--diff-filter=R",
        "--name-status",
        "--format=@@%H|%aI|%cI|%s",
    )
    out: list[RenameEvent] = []
    for header, payload in _parse_headers(raw):
        sha, author_date, _commit_date, _subject = header
        for line in payload:
            parts = line.split("\t")
            if len(parts) == 3 and parts[0].startswith("R"):
                score = int("".join(ch for ch in parts[0] if ch.isdigit()) or "0")
                out.append(RenameEvent(sha, author_date, parts[1], parts[2], score))
    return out


def resolve_original_path(path: str, renames: list[RenameEvent]) -> tuple[str, list[RenameEvent]]:
    chain: list[RenameEvent] = []
    current = path
    seen = set()
    while current not in seen:
        seen.add(current)
        match = next((r for r in reversed(renames) if r.new == current), None)
        if match is None:
            break
        chain.append(match)
        current = match.old
    chain.reverse()
    return current, chain


def commit_count_for_path(repo: str, path: str) -> int:
    out = text(repo, "log", "--format=%H", "--", path)
    return len([line for line in out.splitlines() if line.strip()])


def numstat_for_commit_path(repo: str, sha: str, path: str) -> tuple[int, int]:
    out = text(repo, "show", "--numstat", "--format=", sha, "--", path)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[2] == path:
            added = 0 if parts[0] == "-" else int(parts[0])
            deleted = 0 if parts[1] == "-" else int(parts[1])
            return added, deleted
    return 0, 0


def blame_origins(repo: str, path: str, lines: int) -> list[list[object]]:
    raw = text(repo, "blame", "--line-porcelain", "HEAD", "--", path)
    origins: list[str] = []
    for line in raw.splitlines():
        if len(line) >= 40 and all(c in "0123456789abcdef" for c in line[:40]):
            origins.append(line[:40])
    if len(origins) != lines:
        raise GitError(f"blame returned {len(origins)} lines for {path}, expected {lines}")
    runs: list[list[object]] = []
    start = 1
    current = origins[0]
    for index, sha in enumerate(origins[1:], start=2):
        if sha != current:
            runs.append([start, index - 1, current])
            start, current = index, sha
    runs.append([start, len(origins), current])
    return runs


@dataclass(frozen=True)
class CommitSummary:
    sha: str
    author_date: str
    commit_date: str
    subject: str
    parents: int
    files_added: int
    files_changed: int
    additions: int
    deletions: int


def commit_summaries(repo: str) -> list[CommitSummary]:
    raw = text(
        repo,
        "log",
        "--reverse",
        "--format=@@%H|%aI|%cI|%P|%s",
        "--numstat",
    )
    out: list[CommitSummary] = []
    for header, payload in _parse_headers(raw):
        sha, author_date, commit_date, rest = header
        parents_s, subject = rest.split("|", 1) if "|" in rest else ("", rest)
        parents = len(parents_s.split()) if parents_s.strip() else 0
        added = changed = additions = deletions = 0
        for line in payload:
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            changed += 1
            if parts[0] == "0" and parts[1] == "0":
                added += 1
            elif parts[0] != "-":
                additions += int(parts[0])
                deletions += int(parts[1])
        out.append(
            CommitSummary(
                sha=sha,
                author_date=author_date,
                commit_date=commit_date,
                subject=subject,
                parents=parents,
                files_added=added,
                files_changed=changed,
                additions=additions,
                deletions=deletions,
            )
        )
    return out


def deleted_paths(repo: str) -> list[dict[str, str]]:
    raw = text(
        repo,
        "log",
        "--full-history",
        "--diff-filter=D",
        "--name-status",
        "--format=@@%H|%aI|%s",
    )
    seen: dict[str, dict[str, str]] = {}
    for header, payload in _parse_headers(raw):
        sha, author_date, _subject = header
        for line in payload:
            parts = line.split("\t")
            if parts[0].startswith("D") and len(parts) == 2:
                seen.setdefault(parts[1], {"path": parts[1], "commit": sha, "date": author_date})
    return sorted(seen.values(), key=lambda d: d["path"].encode("utf-8"))
