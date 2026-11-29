"use strict";

// Disallow leading '-' to block git argument/option injection on owner/repo/ref.
const SEGMENT_RE = /^[A-Za-z0-9._][A-Za-z0-9._-]*$/;

function validateHttpEndpointUrl(raw, { allowEmpty = true, allowLocalKeyword = false } = {}) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) {
    return allowEmpty
      ? { ok: true, normalized: "" }
      : { ok: false, error: "URL must be a non-empty http:// or https:// URL" };
  }
  if (allowLocalKeyword && ["local", "direct", "in-process"].includes(trimmed.toLowerCase())) {
    return { ok: true, normalized: "local" };
  }
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: "Invalid URL syntax (expected http:// or https://)" };
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { ok: false, error: "Only http:// and https:// URLs are allowed" };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, error: "Embedded credentials in URL are forbidden; use SecretStorage for API keys" };
  }
  return { ok: true, normalized: trimmed };
}

/**
 * Validate a public GitHub repository URL (supports root repo, /tree/<branch>, and /tree/<branch>/<subpath>).
 * Disallows credentials, .git suffix, non-github hosts, query strings, fragments, and path traversal.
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
  if (parts.length < 2) {
    return { ok: false, error: "URL must have shape https://github.com/<owner>/<repo>[/tree/<branch>[/<subpath>]]" };
  }
  const [owner, repo] = parts;
  if (repo.endsWith(".git")) {
    return { ok: false, error: "Remove the .git suffix from the repository URL" };
  }
  if (!SEGMENT_RE.test(owner) || !SEGMENT_RE.test(repo) || owner === "." || owner === ".." || repo === "." || repo === "..") {
    return { ok: false, error: "Invalid owner or repository name" };
  }

  let ref = null;
  let subpath = null;
  if (parts.length > 2) {
    if (parts[2] !== "tree" || parts.length < 4) {
      return { ok: false, error: "URL must have shape https://github.com/<owner>/<repo>[/tree/<branch>[/<subpath>]]" };
    }
    try {
      ref = decodeURIComponent(parts[3]);
    } catch {
      return { ok: false, error: "Invalid branch or ref encoding in GitHub URL" };
    }
    if (!SEGMENT_RE.test(ref) || ref === "." || ref === "..") {
      return { ok: false, error: "Invalid branch or ref name in GitHub URL" };
    }
    if (parts.length > 4) {
      const subParts = [];
      for (const seg of parts.slice(4)) {
        let decoded;
        try {
          decoded = decodeURIComponent(seg);
        } catch {
          return { ok: false, error: "Invalid subfolder encoding in GitHub URL" };
        }
        if (!decoded || decoded === "." || decoded === ".." || decoded.includes("/") || decoded.includes("\\") || decoded.includes("\0")) {
          return { ok: false, error: "Invalid subfolder path in GitHub URL" };
        }
        subParts.push(decoded);
      }
      subpath = subParts.join("/");
    }
  }

  const repoUrl = `https://github.com/${owner}/${repo}`;
  const encodedSubpath = subpath ? subpath.split("/").map(encodeURIComponent).join("/") : null;
  const canonical = ref
    ? (encodedSubpath ? `${repoUrl}/tree/${encodeURIComponent(ref)}/${encodedSubpath}` : `${repoUrl}/tree/${encodeURIComponent(ref)}`)
    : repoUrl;
  return { ok: true, owner, repo, ref, subpath, repoUrl, canonical };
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

module.exports = { validateGitHubUrl, validateHttpEndpointUrl, validateSourceInput };
