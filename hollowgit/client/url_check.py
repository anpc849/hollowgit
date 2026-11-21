"""Strict public GitHub URL validation (spec 1.3 #1) plus explicit local/sample sources."""

from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass

GITHUB_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class SourceSpec:
    kind: str  # "github" | "local" | "sample"
    raw: str
    clone_url: str
    owner: str
    name: str
    host: str = "github.com"
    is_public: bool = True
    sample_variant: str | None = None

    def repo_meta(self) -> dict:
        return {
            "host": self.host,
            "owner": self.owner,
            "name": self.name,
            "url": f"https://{self.host}/{self.owner}/{self.name}",
            "is_public": self.is_public,
        }


def validate_github_url(url: str) -> SourceSpec:
    """Accept only canonical ``https://github.com/<owner>/<repo>`` URLs (no creds, no .git)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    raw = url.strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https":
        raise ValueError("Only https:// GitHub URLs are supported in MVP")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError("Credentials in URL are forbidden; public repositories only")
    if parsed.hostname != "github.com" or parsed.port is not None:
        raise ValueError("Only github.com repositories are supported in MVP")
    if parsed.query or parsed.fragment:
        raise ValueError("URL must not contain query parameters or fragments")

    path = parsed.path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2:
        raise ValueError("URL must have exact shape https://github.com/<owner>/<repo>")
    owner, repo = parts
    if repo.endswith(".git"):
        raise ValueError("Remove the .git suffix from the repository URL")
    if not GITHUB_SEGMENT.match(owner) or not GITHUB_SEGMENT.match(repo):
        raise ValueError("Invalid characters in GitHub owner or repository name")
    if owner in {".", ".."} or repo in {".", ".."}:
        raise ValueError("Invalid owner or repository name")

    canonical = f"https://github.com/{owner}/{repo}"
    return SourceSpec(
        kind="github",
        raw=canonical,
        clone_url=canonical + ".git",
        owner=owner,
        name=repo,
        host="github.com",
        is_public=True,
    )


def resolve_source(source: str, *, allow_local: bool = True) -> SourceSpec:
    """Resolve a public GitHub URL, built-in ``sample:<variant>``, or local git repo path."""
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Source must be a GitHub URL, sample:<variant>, or local git repo path")
    trimmed = source.strip()

    if trimmed.startswith("sample:"):
        variant = trimmed[len("sample:"):].strip()
        if variant not in {"good", "notests", "failing", "hanging"}:
            raise ValueError(f"Unknown sample variant {variant!r}; choose good, notests, failing, or hanging")
        return SourceSpec(
            kind="sample",
            raw=trimmed,
            clone_url="",
            owner="hollowgit-sample",
            name=f"sample-{variant}",
            host="github.com",
            is_public=False,
            sample_variant=variant,
        )

    if trimmed.startswith(("http://", "https://", "ssh://", "git@")):
        return validate_github_url(trimmed)

    if allow_local:
        abs_path = os.path.abspath(trimmed)
        if os.path.isdir(abs_path) and (
            os.path.exists(os.path.join(abs_path, ".git"))
            or os.path.exists(os.path.join(abs_path, "HEAD"))
        ):
            owner = "local"
            name = os.path.basename(abs_path) or "repo"
            from hollowgit.core import gitio
            origin = gitio.origin_url(abs_path)
            if origin:
                match = re.match(r"^(?:https?://|git@)github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", origin)
                if match:
                    owner, name = match.group(1), match.group(2)
            return SourceSpec(
                kind="local",
                raw=abs_path,
                clone_url=abs_path,
                owner=owner,
                name=name,
                host="github.com",
                is_public=False,
            )
    raise ValueError(f"Invalid repository source: {trimmed!r}")
