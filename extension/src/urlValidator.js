"use strict";

const SEGMENT_RE = /^[A-Za-z0-9._-]+$/;

/**
 * Validate a public GitHub repository URL per spec 1.3 #1.
 * Allows only https://github.com/<owner>/<repo> (no credentials, no .git, no extra path).
 */
function validateGitHubUrl(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { ok: false, error: "URL must be a non-empty string" };
  }
  const trimmed = raw.trim();
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: "Invalid URL syntax" };
  }
  if (parsed.protocol !== "https:") {
    return { ok: false, error: "Only https:// GitHub URLs are supported in MVP" };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, error: "Credentials in URL are forbidden; public repositories only" };
  }
  if (parsed.hostname !== "github.com" || parsed.port) {
    return { ok: false, error: "Only github.com repositories are supported in MVP" };
  }
  if (parsed.search || parsed.hash) {
    return { ok: false, error: "URL must not contain query parameters or fragments" };
  }
  const parts = parsed.pathname.replace(/\/+$/, "").split("/").filter(Boolean);
  if (parts.length !== 2) {
    return { ok: false, error: "URL must have exact shape https://github.com/<owner>/<repo>" };
  }
  const [owner, repo] = parts;
  if (repo.endsWith(".git")) {
    return { ok: false, error: "Remove the .git suffix from the repository URL" };
  }
  if (!SEGMENT_RE.test(owner) || !SEGMENT_RE.test(repo) || owner === "." || owner === ".." || repo === "." || repo === "..") {
    return { ok: false, error: "Invalid owner or repository name" };
  }
  return { ok: true, owner, repo, canonical: `https://github.com/${owner}/${repo}` };
}

function validateSourceInput(raw) {
  if (typeof raw !== "string" || !raw.trim()) {
    return { ok: false, error: "Enter a public GitHub URL, sample:good, or a local git path" };
  }
  const trimmed = raw.trim();
  if (trimmed.startsWith("sample:")) {
    const variant = trimmed.slice("sample:".length).trim();
    if (["good", "notests", "failing", "hanging"].includes(variant)) {
      return { ok: true, kind: "sample", canonical: `sample:${variant}` };
    }
    return { ok: false, error: "Sample variant must be good, notests, failing, or hanging" };
  }
  if (/^(https?:|ssh:|git@)/i.test(trimmed)) {
    const gh = validateGitHubUrl(trimmed);
    return gh.ok ? { ok: true, kind: "github", ...gh } : gh;
  }
  return { ok: true, kind: "local", canonical: trimmed };
}

module.exports = { validateGitHubUrl, validateSourceInput };
