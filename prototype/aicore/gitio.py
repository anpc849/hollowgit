"""Read-only access to a git clone.

Everything here uses ``git --no-optional-locks`` and reads objects from the
object database, never the working tree.  The prototype is allowed to inspect
``repo_reference/*`` for the purpose of replaying one of its commits, but it
never writes there.
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from typing import Iterable


class GitError(RuntimeError):
    pass


def _run(repo: str, *args: str) -> bytes:
    cmd = ["git", "-C", repo, "--no-optional-locks", *args]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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


def is_shallow(repo: str) -> bool:
    return text(repo, "rev-parse", "--is-shallow-repository").strip() == "true"


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str
    size: int
    path: str


def ls_tree(repo: str, commit: str = "HEAD") -> list[TreeEntry]:
    """Return every blob in ``commit`` sorted by path.

    ``git ls-tree`` sorts by raw bytes already, but sorting here makes the
    contract explicit and independent of git's locale.
    """
    entries: list[TreeEntry] = []
    for line in text(repo, "ls-tree", "-r", "-l", "-z", commit).split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        mode, kind, oid, size = meta.split()
        if kind != "blob":
            continue
        entries.append(TreeEntry(mode, kind, oid, int(size), path))
    entries.sort(key=lambda e: e.path.encode("utf-8"))
    return entries


def blob(repo: str, oid: str) -> bytes:
    return _run(repo, "cat-file", "blob", oid)


def blob_at(repo: str, commit: str, path: str) -> bytes:
    return _run(repo, "cat-file", "blob", f"{commit}:{path}")


def git_blob_oid(data: bytes, object_format: str = "sha1") -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    if object_format != "sha1":
        raise GitError(f"unsupported object format: {object_format}")
    return hashlib.sha1(header + data).hexdigest()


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
    """Split ``@@header`` blocks from name-status/numstat payloads."""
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
    """Map every currently-added-or-later-deleted path to its add event.

    The add index is per *add commit*, matching section 2.5: every file in the
    initial commit shares add_index 1.
    """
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
    # Default history simplification is what section 2.5 means by "commits
    # touching the current path"; --full-history is reserved for add/delete and
    # rename mining (2.7 pitfall 1).  The worked-example counts (nodes.py 20,
    # utils/call_llm.py 13, ...) use this form.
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
    """Run-length-encoded ``git blame --line-porcelain`` output."""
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
        sha, author_date, subject = header
        for line in payload:
            parts = line.split("\t")
            if parts[0].startswith("D") and len(parts) == 2:
                seen.setdefault(parts[1], {"path": parts[1], "commit": sha, "date": author_date})
    return sorted(seen.values(), key=lambda d: d["path"].encode("utf-8"))
