"use strict";

const fs = require("fs");
const path = require("path");

function resolveVenvPython(workspaceDir, repoEnv) {
  if (repoEnv && repoEnv.python_bin) {
    return repoEnv.python_bin;
  }
  const candidates = [
    path.join(workspaceDir, ".hollowgit", "venv", "bin", "python"),
    path.join(workspaceDir, ".hollowgit", "venv", "Scripts", "python.exe"),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return null;
}

/**
 * Ensure workspace-local `.vscode/settings.json` points Python's Run button to
 * `.hollowgit/venv` and disables GitHub Copilot inline autocompletions inside
 * this HollowGit practice folder (never touches global User settings).
 */
function ensureWorkspaceVscodeSettings(workspaceDir, repoEnv = null, { graduated = false } = {}) {
  if (!workspaceDir || !fs.existsSync(workspaceDir)) {
    return { updated: false, pythonBin: null, settingsPath: null };
  }
  const settingsDir = path.join(workspaceDir, ".vscode");
  const settingsPath = path.join(settingsDir, "settings.json");

  let existing = {};
  if (fs.existsSync(settingsPath)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(settingsPath, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        existing = parsed;
      } else {
        return { updated: false, pythonBin: resolveVenvPython(workspaceDir, repoEnv), settingsPath };
      }
    } catch {
      return { updated: false, pythonBin: resolveVenvPython(workspaceDir, repoEnv), settingsPath };
    }
  }

  const next = { ...existing };
  const pythonBin = resolveVenvPython(workspaceDir, repoEnv);
  if (pythonBin) {
    const isWinLayout = pythonBin.replace(/\\/g, "/").endsWith("/Scripts/python.exe");
    const relPy = isWinLayout ? ".hollowgit/venv/Scripts/python.exe" : ".hollowgit/venv/bin/python";
    next["python.defaultInterpreterPath"] = `\${workspaceFolder}/${relPy}`;
    next["python.terminal.activateEnvironment"] = true;
    const prevSearch = Array.isArray(next["python-envs.workspaceSearchPaths"])
      ? [...next["python-envs.workspaceSearchPaths"]]
      : [".venv", "*/.venv"];
    if (!prevSearch.includes(".hollowgit/venv")) {
      prevSearch.unshift(".hollowgit/venv");
    }
    next["python-envs.workspaceSearchPaths"] = prevSearch;
  }

  if (graduated) {
    delete next["github.copilot.enable"];
    delete next["github.copilot.editor.enableAutoCompletions"];
    delete next["github.copilot.nextEditSuggestions.enabled"];
  } else {
    next["github.copilot.enable"] = { "*": false };
    next["github.copilot.editor.enableAutoCompletions"] = false;
    next["github.copilot.nextEditSuggestions.enabled"] = false;
  }

  const beforeJson = JSON.stringify(existing, null, 2);
  const afterJson = JSON.stringify(next, null, 2);
  if (beforeJson === afterJson && fs.existsSync(settingsPath)) {
    return { updated: false, pythonBin, settingsPath };
  }

  fs.mkdirSync(settingsDir, { recursive: true });
  fs.writeFileSync(settingsPath, afterJson + "\n", "utf8");
  return { updated: true, pythonBin, settingsPath };
}

module.exports = { ensureWorkspaceVscodeSettings, resolveVenvPython };
