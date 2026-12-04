"use strict";

const { execFile } = require("child_process");
const path = require("path");
const { CLI_PROVIDER_SPECS, probeCliProvider } = require("./cliProviders");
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

function formatOptionalCliCheck(providerId, probeRes) {
  const spec = CLI_PROVIDER_SPECS[providerId];
  const label = spec ? spec.label : providerId;
  if (probeRes && probeRes.ok) {
    return {
      id: providerId,
      label,
      required: false,
      ok: true,
      status: "ok",
      detail: probeRes.detail || "ready",
    };
  }
  if (probeRes && probeRes.installed && probeRes.authOk === false) {
    return {
      id: providerId,
      label,
      required: false,
      ok: false,
      status: "warning",
      detail: probeRes.detail || `installed, sign in required (${spec ? spec.loginHint : ""})`,
    };
  }
  return {
    id: providerId,
    label,
    required: false,
    ok: false,
    status: "optional",
    detail: `optional (install '${spec ? spec.binary : providerId}' for ${label} LLM teaching)`,
  };
}

/**
 * Run core pre-flight checks required for ALL HollowGit repositories.
 * Per-language toolchains (Python venv, C/C++ compilers/build tools, Node.js/npm)
 * are detected on demand based on the opened repository's languages.
 */
async function runPreflightChecks({
  pythonPath = defaultPythonBinary(),
  projectRoot = "",
  serverUrl = "local",
  cliPaths = {},
  probeCliFn = probeCliProvider,
} = {}) {
  const pyEnv = { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" };
  if (projectRoot) {
    pyEnv.PYTHONPATH = pyEnv.PYTHONPATH
      ? `${projectRoot}${path.delimiter}${pyEnv.PYTHONPATH}`
      : projectRoot;
  }

  const [gitRes, ghRes, dockerRes, pyRes, tsRes, srvRes, agyRes, codexRes, ocRes] = await Promise.all([
    probeCommand("git", ["--version"], process.env),
    probeCommand("gh", ["--version"], process.env),
    probeCommand("docker", ["--version"], process.env),
    probeCommand(pythonPath, ["--version"], pyEnv),
    probeCommand(
      pythonPath,
      ["-c", "import tree_sitter, tree_sitter_c, tree_sitter_cpp, hollowgit; print('tree-sitter + hollowgit ok')"],
      pyEnv,
    ),
    probeServer(serverUrl),
    probeCliFn("antigravity", { cliPath: (cliPaths && cliPaths.antigravity) || "" }),
    probeCliFn("codex", { cliPath: (cliPaths && cliPaths.codex) || "" }),
    probeCliFn("opencode", { cliPath: (cliPaths && cliPaths.opencode) || "" }),
  ]);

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
      label: "HollowGit Python runtime",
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
      id: "docker",
      label: "Docker",
      required: false,
      ok: dockerRes.ok,
      detail: dockerRes.ok ? dockerRes.detail : "optional (for devcontainers and containerized builds)",
    },
    formatOptionalCliCheck("antigravity", agyRes),
    formatOptionalCliCheck("codex", codexRes),
    formatOptionalCliCheck("opencode", ocRes),
  ];

  const missingRequired = checks.filter((c) => c.required && !c.ok);
  return {
    ready: missingRequired.length === 0,
    missingCount: missingRequired.length,
    checks,
  };
}

module.exports = { isLocalServerUrl, probeServer, runPreflightChecks };
