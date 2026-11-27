"""Layer 3 GitHub REST verification of manifest tree & blob OIDs (spec 2.9)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass


MAX_GITHUB_CALLS = 60


@dataclass
class VerifyResult:
    status: str  # "verified" | "unverified" | "mismatch"
    reason: str
    verified_paths: int = 0
    mismatches: list[str] | None = None

    def as_dict(self) -> dict:
        out: dict = {
            "status": self.status,
            "reason": self.reason,
            "verified_paths": self.verified_paths,
        }
        if self.mismatches:
            out["mismatches"] = self.mismatches
        return out


class GitHubVerifier:
    """Verify manifest paths and blob OIDs against GitHub's recursive git tree API."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        timeout_s: float = 10.0,
    ):
        self.enabled = enabled
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout_s = timeout_s
        self._etag_cache: dict[str, tuple[str, dict]] = {}
        self._calls = 0

    def verify_manifest(self, manifest: dict) -> VerifyResult:
        if not self.enabled:
            return VerifyResult("unverified", "GitHub verification disabled on server")

        repo = manifest.get("repo") or {}
        if not repo.get("is_public"):
            return VerifyResult("unverified", "non-public or local repository; skipped GitHub check")
        if repo.get("host", "github.com") != "github.com":
            return VerifyResult("unverified", f"unsupported host {repo.get('host')}")
        owner, name, sha = repo.get("owner", ""), repo.get("name", ""), repo.get("head_sha", "")
        if not owner or not name or not sha:
            return VerifyResult("unverified", "incomplete repo identity")

        if self._calls >= MAX_GITHUB_CALLS:
            return VerifyResult("unverified", "server GitHub verification call budget reached")

        url = f"{self.api_base}/repos/{owner}/{name}/git/trees/{sha}?recursive=1"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "hollowgit-aicore-mvp/0.1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        cached = self._etag_cache.get(url)
        if cached:
            headers["If-None-Match"] = cached[0]

        req = urllib.request.Request(url, headers=headers, method="GET")
        self._calls += 1
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
                etag = resp.headers.get("ETag")
                if etag:
                    self._etag_cache[url] = (etag, body)
        except urllib.error.HTTPError as err:
            if err.code == 304 and cached:
                body = cached[1]
            elif err.code in {404, 422}:
                return VerifyResult("mismatch", f"commit or repo not found on GitHub (HTTP {err.code})")
            else:
                return VerifyResult("unverified", f"GitHub API HTTP {err.code}; degraded to unverified")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as err:
            return VerifyResult("unverified", f"GitHub API unreachable ({err}); degraded to unverified")

        tree_entries = body.get("tree")
        if not isinstance(tree_entries, list):
            return VerifyResult("unverified", "unexpected GitHub tree response")
        remote_blobs = {
            item["path"]: item["sha"]
            for item in tree_entries
            if item.get("type") == "blob" and "path" in item and "sha" in item
        }
        truncated = bool(body.get("truncated"))

        subpath = str(repo.get("subpath") or "").strip("/")
        sub_prefix = f"{subpath}/" if subpath else ""
        mismatches: list[str] = []
        verified = 0
        for entry in manifest.get("files", []):
            path = entry.get("path", "")
            remote_path = sub_prefix + path
            oid = entry.get("blob_oid", "")
            if remote_path in remote_blobs:
                if remote_blobs[remote_path] != oid:
                    mismatches.append(f"{remote_path}: blob_oid mismatch")
                else:
                    verified += 1
            elif not truncated:
                mismatches.append(f"{remote_path}: missing from GitHub tree at {sha[:7]}")

        if mismatches:
            return VerifyResult(
                "mismatch",
                f"{len(mismatches)} manifest file(s) disagree with GitHub tree",
                verified_paths=verified,
                mismatches=mismatches[:20],
            )
        return VerifyResult("verified", "manifest paths and blob OIDs verified against GitHub", verified_paths=verified)
