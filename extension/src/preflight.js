"use strict";

const { execFile } = require("child_process");
const path = require("path");
const { defaultPythonBinary } = require("./pathUtils");
const { validateHttpEndpointUrl } = require("./urlValidator");

function isLocalServerUrl(serverUrl) {
  if (serverUrl === undefined || serverUrl === null) return true;
  const cleaned = String(serverUrl).trim().toLowerCase();
  return cleaned === "" || cleaned === "local" || cleaned === "direct" || cleaned === "in-process";
}

function probeCommand(bin, args, env) {
  return new Promise((resolve) => {
    execFile(bin, args, { timeout: 5000, env }, (err, stdout, stderr) => {
      if (err) {
        resolve({ ok: false, detail: (stderr || err.message || "not found").trim().split("\n")[0] });
        return;
      }
      const first = (stdout || stderr || "ok").trim().split("\n")[0];
      resolve({ ok: true, detail: first || "ok" });
    });
  });
}

async function probeServer(serverUrl) {
  if (isLocalServerUrl(serverUrl)) {
    return { ok: true, detail: "Local-First (built-in, no background server needed)" };
  }
  const checked = validateHttpEndpointUrl(serverUrl, { allowEmpty: false, allowLocalKeyword: true });
  if (!checked.ok) {
    return { ok: false, detail: checked.error };
  }
  const url = `${checked.normalized.replace(/\/+$/, "")}/health`;
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 3000);
    const resp = await fetch(url, { signal: controller.signal });
    clearTimeout(timer);
    if (!resp.ok) {
      return { ok: false, detail: `HTTP ${resp.status} from ${url}` };
    }
    const data = await resp.json();
    const mode = data.llm_enabled ? `LLM enabled (${data.llm_provider || "remote"})` : "deterministic";
    return { ok: Boolean(data.ok), detail: `reachable (${mode}, ${data.compare_mode || "ast"})` };
  } catch (err) {
    return { ok: false, detail: `unreachable at ${url} (${err.message || err})` };
  }
}

/**
 * Run local pre-flight checks for Git, Python, tree-sitter, venv/uv, GitHub CLI, Node, and planning engine.
 */
async function runPreflightChecks({ pythonPath = defaultPythonBinary(), projectRoot = "", serverUrl = "local" } = {}) {
  const pyEnv = { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" };
  if (projectRoot) {
    pyEnv.PYTHONPATH = pyEnv.PYTHONPATH
      ? `${projectRoot}${path.delimiter}${pyEnv.PYTHONPATH}`
      : projectRoot;
  }

  const [gitRes, ghRes, pyRes, tsRes, venvRes, uvRes, nodeRes, npmRes, srvRes] = await Promise.all([
    probeCommand("git", ["--version"], process.env),
    probeCommand("gh", ["--version"], process.env),
    probeCommand(pythonPath, ["--version"], pyEnv),
    probeCommand(pythonPath, ["-c", "import tree_sitter, hollowgit; print('tree-sitter + hollowgit ok')"], pyEnv),
    probeCommand(pythonPath, ["-m", "venv", "--help"], pyEnv),
    probeCommand("uv", ["--version"], process.env),
    probeCommand("node", ["--version"], process.env),
    probeCommand("npm", ["--version"], process.env),
    probeServer(serverUrl),
  ]);

  const hasVenvOrUv = uvRes.ok || venvRes.ok;
  const checks = [
    {
      id: "git",
      label: "Git",
      required: true,
      ok: gitRes.ok,
      detail: gitRes.ok ? gitRes.detail : "git not found — install Git to clone repositories",
    },
    {
      id: "python",
      label: "Python runtime",
      required: true,
      ok: pyRes.ok,
      detail: pyRes.ok ? `${pyRes.detail} (${pythonPath})` : `not found at ${pythonPath} — set hollowgit.pythonPath`,
    },
    {
      id: "tree_sitter",
      label: "tree-sitter & hollowgit",
      required: true,
      ok: tsRes.ok,
      detail: tsRes.ok ? tsRes.detail : "missing in hollowgit.pythonPath — point to project venv",
    },
    {
      id: "venv",
      label: "Isolated env (uv / venv)",
      required: true,
      ok: hasVenvOrUv,
      detail: uvRes.ok
        ? `uv (${uvRes.detail}) — fast isolated repo envs`
        : (venvRes.ok ? "python -m venv available" : "install uv or python3-venv for isolated repo envs"),
    },
    {
      id: "server",
      label: isLocalServerUrl(serverUrl) ? "Planning engine" : "HollowGit aicore server",
      required: true,
      ok: srvRes.ok,
      detail: srvRes.detail,
    },
    {
      id: "gh",
      label: "GitHub CLI (gh)",
      required: false,
      ok: ghRes.ok,
      detail: ghRes.ok ? ghRes.detail : "optional (public HTTPS git clone works without gh)",
    },
    {
      id: "node",
      label: "Node.js / npm",
      required: false,
      ok: nodeRes.ok && npmRes.ok,
      detail: nodeRes.ok && npmRes.ok
        ? `node ${nodeRes.detail}, npm ${npmRes.detail}`
        : "optional (needed for JS/TS milestones)",
    },
  ];

  const missingRequired = checks.filter((c) => c.required && !c.ok);
  return {
    ready: missingRequired.length === 0,
    missingCount: missingRequired.length,
    checks,
  };
}

module.exports = { isLocalServerUrl, probeServer, runPreflightChecks };
