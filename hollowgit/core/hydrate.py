"""Client-safe local plan hydration and blob verification against a local git clone.

Separated from ``hollowgit/core/plan.py`` so local clients and editor bridges
can verify and hydrate plans without importing the planning engine.
"""

from __future__ import annotations

from . import gitio, parsers
from .manifest import sha256_hex


def hydrate_plan_from_clone(plan: dict, repo_dir: str, manifest: dict) -> dict[str, bytes]:
    """Verify target blobs from local git clone and fill exact slice/prefix hashes & directives.

    Reads raw bytes via ``cat-file blob <blob_oid>``, verifies
    ``sha256(blob) == file_sha256`` and ``git_blob_oid(blob) == blob_oid``,
    and never reads the learner workspace.
    """
    obj_fmt = gitio.object_format(repo_dir)
    by_path = {entry["path"]: entry for entry in manifest.get("files", [])}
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
