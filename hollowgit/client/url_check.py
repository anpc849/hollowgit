"""Strict public GitHub URL validation (spec 1.3 #1) plus explicit local/sample sources."""

from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass

# Disallow leading '-' to prevent git option/argument injection on owner/repo/ref.
GITHUB_SEGMENT = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*$")


def validate_http_url(url: str, *, label: str = "URL") -> str:
    """Validate that a remote HTTP(S) endpoint uses only http:// or https:// (blocks file:// SSRF)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{label} must be a non-empty http:// or https:// URL")
    trimmed = url.strip()
    parsed = urllib.parse.urlparse(trimmed)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{label} must use http:// or https:// scheme: {trimmed!r}")
    return trimmed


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
    ref: str | None = None
    subpath: str | None = None

    def repo_meta(self) -> dict:
        meta = {
            "host": self.host,
            "owner": self.owner,
            "name": self.name,
            "url": self.raw if self.kind == "github" else f"https://{self.host}/{self.owner}/{self.name}",
            "is_public": self.is_public,
        }
        if self.ref:
            meta["ref"] = self.ref
        if self.subpath:
            meta["subpath"] = self.subpath
        return meta


def validate_github_url(url: str) -> SourceSpec:
    """Accept ``https://github.com/<owner>/<repo>`` and optional ``/tree/<branch>[/<subpath>]``."""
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
    if len(parts) < 2:
        raise ValueError("URL must have shape https://github.com/<owner>/<repo>[/tree/<branch>[/<subpath>]]")
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        raise ValueError("Remove the .git suffix from the repository URL")
    if not GITHUB_SEGMENT.match(owner) or not GITHUB_SEGMENT.match(repo):
        raise ValueError("Invalid characters in GitHub owner or repository name")
    if owner in {".", ".."} or repo in {".", ".."}:
        raise ValueError("Invalid owner or repository name")

    ref: str | None = None
    subpath: str | None = None
    if len(parts) > 2:
        if parts[2] != "tree" or len(parts) < 4:
            raise ValueError("URL must have shape https://github.com/<owner>/<repo>[/tree/<branch>[/<subpath>]]")
        ref = urllib.parse.unquote(parts[3])
        if not GITHUB_SEGMENT.match(ref) or ref in {".", ".."}:
            raise ValueError("Invalid branch or ref name in GitHub URL")
        if len(parts) > 4:
            sub_parts: list[str] = []
            for seg in parts[4:]:
                decoded = urllib.parse.unquote(seg)
                if not decoded or decoded in {".", ".."} or "/" in decoded or "\\" in decoded or "\0" in decoded:
                    raise ValueError("Invalid subfolder path in GitHub URL")
                sub_parts.append(decoded)
            subpath = "/".join(sub_parts)

    repo_url = f"https://github.com/{owner}/{repo}"
    if ref and subpath:
        encoded_sub = "/".join(urllib.parse.quote(s, safe="") for s in subpath.split("/"))
        canonical = f"{repo_url}/tree/{urllib.parse.quote(ref, safe='')}/{encoded_sub}"
    elif ref:
        canonical = f"{repo_url}/tree/{urllib.parse.quote(ref, safe='')}"
    else:
        canonical = repo_url
    return SourceSpec(
        kind="github",
        raw=canonical,
        clone_url=repo_url + ".git",
        owner=owner,
        name=repo,
        host="github.com",
        is_public=True,
        ref=ref,
        subpath=subpath,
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
