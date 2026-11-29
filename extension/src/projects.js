"use strict";

const fs = require("fs");
const path = require("path");
const { pathsEqual } = require("./pathUtils");

function sanitiseDirName(name) {
  const cleaned = String(name || "")
    .trim()
    .replace(/[^A-Za-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return cleaned || "hollowgit-project";
}

function deriveProjectFolderName(checkedSource) {
  if (!checkedSource) return "hollowgit-project";
  if (checkedSource.kind === "sample") {
    const variant = String(checkedSource.canonical || "").replace(/^sample:/, "");
    return sanitiseDirName(`sample-${variant || "good"}`);
  }
  if (checkedSource.kind === "github" && checkedSource.repo) {
    if (checkedSource.subpath) {
      const leaf = String(checkedSource.subpath).split("/").filter(Boolean).pop();
      if (leaf) return sanitiseDirName(leaf);
    }
    return sanitiseDirName(checkedSource.repo);
  }
  const raw = String(checkedSource.canonical || "").replace(/[\\/]+$/, "");
  return sanitiseDirName(path.basename(raw));
}

function hasHollowGitSession(dir) {
  if (!dir) return false;
  return fs.existsSync(path.join(dir, ".hollowgit", "session.json"));
}

/**
 * If the user is already inside a HollowGit project folder (contains .hollowgit/session.json),
 * treat its parent directory as the practice root so new repos are created as siblings, never nested.
 */
function resolvePracticeRoot(workspaceRoot) {
  if (!workspaceRoot) return null;
  const resolved = path.resolve(workspaceRoot);
  if (hasHollowGitSession(resolved)) {
    return path.dirname(resolved);
  }
  return resolved;
}

function resolveProjectTarget(practiceRoot, baseName) {
  const safeBase = sanitiseDirName(baseName);
  const direct = path.join(practiceRoot, safeBase);
  const exists = fs.existsSync(direct);
  const hasSession = exists && hasHollowGitSession(direct);

  let nextAvailable = direct;
  if (exists) {
    let suffix = 2;
    while (suffix < 1000 && fs.existsSync(path.join(practiceRoot, `${safeBase}-${suffix}`))) {
      suffix += 1;
    }
    nextAvailable = path.join(practiceRoot, `${safeBase}-${suffix}`);
  }
  return {
    directDir: direct,
    exists,
    hasSession,
    nextAvailableDir: nextAvailable,
  };
}

function readProjectSummary(dir, currentWorkspaceRoot) {
  const sessionPath = path.join(dir, ".hollowgit", "session.json");
  const planPath = path.join(dir, ".hollowgit", "plan.json");
  if (!fs.existsSync(sessionPath)) return null;
  try {
    const session = JSON.parse(fs.readFileSync(sessionPath, "utf8"));
    let total = 0;
    let repoLabel = path.basename(dir);
    if (fs.existsSync(planPath)) {
      const plan = JSON.parse(fs.readFileSync(planPath, "utf8"));
      total = Array.isArray(plan.tasks) ? plan.tasks.length : 0;
      if (plan.repo && plan.repo.owner && plan.repo.name) {
        repoLabel = `${plan.repo.owner}/${plan.repo.name}${plan.repo.subpath ? `/${plan.repo.subpath}` : ""}`;
      }
    }
    const passed = Array.isArray(session.completed_task_ids) ? session.completed_task_ids.length : 0;
    const absDir = path.resolve(dir);
    return {
      dir: absDir,
      folderName: path.basename(absDir),
      repoLabel,
      passed,
      total,
      isCurrent: Boolean(currentWorkspaceRoot && pathsEqual(currentWorkspaceRoot, absDir)),
    };
  } catch {
    return null;
  }
}

/**
 * Discover HollowGit project subfolders under the practice root.
 */
function discoverProjects(workspaceRoot) {
  const practiceRoot = resolvePracticeRoot(workspaceRoot);
  if (!practiceRoot || !fs.existsSync(practiceRoot)) return [];
  const projects = [];
  let entries = [];
  try {
    entries = fs.readdirSync(practiceRoot, { withFileTypes: true });
  } catch {
    return [];
  }
  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith(".")) continue;
    const candidate = path.join(practiceRoot, entry.name);
    const summary = readProjectSummary(candidate, workspaceRoot);
    if (summary) projects.push(summary);
  }
  projects.sort((a, b) => {
    if (a.isCurrent !== b.isCurrent) return a.isCurrent ? -1 : 1;
    return a.folderName.localeCompare(b.folderName);
  });
  return projects;
}

function validateProjectDeletion(workspaceRoot, targetDir) {
  if (!workspaceRoot || !targetDir) {
    return { ok: false, error: "Missing workspace or project folder path." };
  }
  const practiceRoot = resolvePracticeRoot(workspaceRoot);
  if (!practiceRoot || !fs.existsSync(practiceRoot)) {
    return { ok: false, error: "Practice root directory does not exist." };
  }
  const absTarget = path.resolve(targetDir);
  if (!fs.existsSync(absTarget)) {
    return { ok: false, error: "Project folder no longer exists." };
  }
  try {
    if (fs.lstatSync(absTarget).isSymbolicLink()) {
      return { ok: false, error: "Refusing to delete a symbolic link." };
    }
  } catch (err) {
    return { ok: false, error: `Could not inspect target folder: ${err.message || err}` };
  }
  const realRoot = fs.realpathSync(practiceRoot);
  const realTarget = fs.realpathSync(absTarget);
  if (pathsEqual(realTarget, realRoot) || !pathsEqual(path.dirname(realTarget), realRoot)) {
    return { ok: false, error: "Refusing to delete a folder outside the HollowGit practice directory." };
  }
  if (!hasHollowGitSession(realTarget)) {
    return { ok: false, error: "Refusing to delete a folder that is not a HollowGit practice session." };
  }
  const realWs = fs.existsSync(workspaceRoot) ? fs.realpathSync(workspaceRoot) : path.resolve(workspaceRoot);
  return {
    ok: true,
    practiceRoot: realRoot,
    targetDir: realTarget,
    folderName: path.basename(realTarget),
    wasCurrent: pathsEqual(realWs, realTarget),
  };
}

function deleteProjectDir(workspaceRoot, targetDir) {
  const check = validateProjectDeletion(workspaceRoot, targetDir);
  if (!check.ok) return check;
  fs.rmSync(check.targetDir, { recursive: true, force: true });
  return {
    ok: true,
    deletedDir: check.targetDir,
    folderName: check.folderName,
    practiceRoot: check.practiceRoot,
    wasCurrent: check.wasCurrent,
  };
}

module.exports = {
  sanitiseDirName,
  deriveProjectFolderName,
  hasHollowGitSession,
  resolvePracticeRoot,
  resolveProjectTarget,
  discoverProjects,
  validateProjectDeletion,
  deleteProjectDir,
};
