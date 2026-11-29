"use strict";

const fs = require("fs");
const path = require("path");

function normalizePathForCompare(p, platform = process.platform) {
  if (!p) return "";
  const resolved = path.resolve(String(p));
  return platform === "win32" ? resolved.toLowerCase() : resolved;
}

function pathsEqual(a, b, platform = process.platform) {
  if (!a || !b) return false;
  return normalizePathForCompare(a, platform) === normalizePathForCompare(b, platform);
}

function isPathInside(root, target, platform = process.platform) {
  if (!root || !target) return false;
  const normRoot = normalizePathForCompare(root, platform);
  const normTarget = normalizePathForCompare(target, platform);
  const rel = path.relative(normRoot, normTarget);
  if (!rel) return true;
  if (rel === ".." || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
    return false;
  }
  return true;
}

function relativePosixIfInside(root, fsPath, platform = process.platform) {
  if (!root || !fsPath) return null;
  const absRoot = path.resolve(String(root));
  const absTarget = path.resolve(String(fsPath));
  const normRoot = platform === "win32" ? absRoot.toLowerCase() : absRoot;
  const normTarget = platform === "win32" ? absTarget.toLowerCase() : absTarget;
  const rel = path.relative(normRoot, normTarget);
  if (!rel || rel === ".." || rel.startsWith(`..${path.sep}`) || path.isAbsolute(rel)) {
    return null;
  }
  const prefixLen = absRoot.endsWith(path.sep) ? absRoot.length : absRoot.length + path.sep.length;
  const rawRel = absTarget.slice(prefixLen);
  if (!rawRel) return null;
  return rawRel.split(path.sep).join("/");
}

/**
 * Safely resolve a repo-relative POSIX path strictly inside `root`, rejecting
 * null bytes, backslashes, absolute paths, `..` segments, and symlink escapes.
 */
function safeResolveUnder(root, relPath, platform = process.platform) {
  if (!root || typeof relPath !== "string" || !relPath.trim()) {
    return { ok: false, error: "Empty workspace or relative path." };
  }
  if (relPath.includes("\0") || relPath.includes("\\") || relPath.startsWith("/")) {
    return { ok: false, error: `Unsafe relative path: ${relPath}` };
  }
  const segments = relPath.split("/").filter((s) => s.length > 0);
  if (!segments.length || segments.some((s) => s === "." || s === "..")) {
    return { ok: false, error: `Path traversal rejected: ${relPath}` };
  }
  const absRoot = path.resolve(root);
  const candidate = path.resolve(absRoot, ...segments);
  if (!isPathInside(absRoot, candidate, platform)) {
    return { ok: false, error: `Path escapes workspace: ${relPath}` };
  }

  // Symlink escape check on the nearest existing ancestor (and target if it exists).
  try {
    const realRoot = fs.existsSync(absRoot) ? fs.realpathSync(absRoot) : absRoot;
    let probe = candidate;
    while (!fs.existsSync(probe)) {
      const parent = path.dirname(probe);
      if (parent === probe) break;
      probe = parent;
    }
    if (fs.existsSync(probe)) {
      const realProbe = fs.realpathSync(probe);
      if (!isPathInside(realRoot, realProbe, platform)) {
        return { ok: false, error: `Symlink escapes workspace: ${relPath}` };
      }
    }
  } catch (err) {
    return { ok: false, error: `Failed to verify workspace path: ${err.message || err}` };
  }

  return { ok: true, fullPath: candidate };
}

function defaultPythonBinary(platform = process.platform) {
  return platform === "win32" ? "python" : "python3";
}

function markdownFenceFor(code) {
  const text = String(code || "");
  let maxRun = 2;
  const matches = text.match(/`+/g) || [];
  for (const m of matches) {
    if (m.length > maxRun) maxRun = m.length;
  }
  return "`".repeat(maxRun + 1);
}

module.exports = {
  defaultPythonBinary,
  isPathInside,
  markdownFenceFor,
  normalizePathForCompare,
  pathsEqual,
  relativePosixIfInside,
  safeResolveUnder,
};
