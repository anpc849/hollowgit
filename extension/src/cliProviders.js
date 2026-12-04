"use strict";

const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const CLI_PROVIDER_SPECS = {
  antigravity: {
    id: "antigravity",
    label: "Antigravity CLI (agy)",
    binary: "agy",
    modelPlaceholder: "e.g. gemini-2.5-pro, gemini-2.5-flash (blank = agy default)",
    loginHint: "Run 'agy' in a terminal to sign in with your Google account.",
    installHints: {
      win32: "irm https://antigravity.google/cli/install.ps1 | iex",
      darwin: "curl -fsSL https://antigravity.google/cli/install.sh | bash",
      linux: "curl -fsSL https://antigravity.google/cli/install.sh | bash",
    },
    policyNote: "Runs your unmodified local agy CLI in single-user mode (no OAuth token extraction). Subject to your Antigravity plan limits.",
  },
  codex: {
    id: "codex",
    label: "OpenAI Codex CLI (codex)",
    binary: "codex",
    modelPlaceholder: "e.g. gpt-5.3-codex, gpt-5 (blank = codex default)",
    loginHint: "Run 'codex login' in a terminal (or configure OPENAI_API_KEY).",
    installHints: {
      win32: "npm install -g @openai/codex",
      darwin: "npm install -g @openai/codex",
      linux: "npm install -g @openai/codex",
    },
    policyNote: "Runs your local codex exec CLI in single-user mode (no credential extraction). Shares your ChatGPT/Codex usage pool unless OPENAI_API_KEY is set.",
  },
  opencode: {
    id: "opencode",
    label: "OpenCode CLI (opencode)",
    binary: "opencode",
    modelPlaceholder: "e.g. openai/gpt-4o, anthropic/claude-sonnet-4-5 (blank = opencode default)",
    loginHint: "Configure a provider/API key in OpenCode (e.g. 'opencode auth login').",
    installHints: {
      win32: "npm install -g opencode-ai",
      darwin: "curl -fsSL https://opencode.ai/install | bash",
      linux: "curl -fsSL https://opencode.ai/install | bash",
    },
    policyNote: "Runs your local opencode CLI with tools disabled using your configured OpenCode providers/API keys (avoid unofficial third-party OAuth plugins).",
  },
};

const CLI_PROVIDER_IDS = Object.keys(CLI_PROVIDER_SPECS);

function normalizeCliProvider(provider) {
  const raw = String(provider || "").trim().toLowerCase();
  if (raw === "agy") return "antigravity";
  return raw;
}

function isCliProvider(provider) {
  return Object.prototype.hasOwnProperty.call(CLI_PROVIDER_SPECS, normalizeCliProvider(provider));
}

function getCliProviderSpec(provider) {
  return CLI_PROVIDER_SPECS[normalizeCliProvider(provider)] || null;
}

function getInstallHint(provider, platform = process.platform) {
  const spec = getCliProviderSpec(provider);
  if (!spec) return "";
  return spec.installHints[platform] || spec.installHints.linux || "";
}

function isFileSafe(fsModule, filePath) {
  try {
    return fsModule.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

function expandHome(inputPath, homeDir) {
  const trimmed = String(inputPath || "").trim();
  if (!trimmed) return "";
  if (trimmed === "~") return homeDir;
  if (trimmed.startsWith("~/") || trimmed.startsWith("~\\")) {
    return path.join(homeDir, trimmed.slice(2));
  }
  return trimmed;
}

function findInPath(binary, { env = process.env, platform = process.platform, fsModule = fs } = {}) {
  const pathStr = env.PATH || env.Path || "";
  if (!pathStr) return null;
  const dirs = pathStr.split(platform === "win32" ? ";" : ":").filter(Boolean);
  const exts = platform === "win32"
    ? String(env.PATHEXT || ".EXE;.CMD;.BAT;.COM").split(";").filter(Boolean).map((e) => e.toLowerCase())
    : [""];
  const hasExt = platform === "win32" && /\.[a-z0-9]+$/i.test(binary);

  for (const dir of dirs) {
    if (hasExt || platform !== "win32") {
      const full = path.join(dir, binary);
      if (isFileSafe(fsModule, full)) return path.resolve(full);
    } else {
      for (const ext of exts) {
        const full = path.join(dir, `${binary}${ext}`);
        if (isFileSafe(fsModule, full)) return path.resolve(full);
      }
    }
  }
  return null;
}

function wellKnownCandidates(binary, { env = process.env, platform = process.platform, homeDir = os.homedir(), fsModule = fs } = {}) {
  const out = [];
  if (platform === "win32") {
    const appData = env.APPDATA || path.join(homeDir, "AppData", "Roaming");
    const localAppData = env.LOCALAPPDATA || path.join(homeDir, "AppData", "Local");
    const npmDir = path.join(appData, "npm");
    if (binary === "agy") {
      out.push(
        path.join(localAppData, "agy", "bin", "agy.exe"),
        path.join(localAppData, "agy", "bin", "agy.cmd"),
        path.join(npmDir, "agy.cmd"),
        path.join(npmDir, "agy.exe"),
      );
    } else if (binary === "codex") {
      out.push(
        path.join(npmDir, "codex.cmd"),
        path.join(npmDir, "codex.exe"),
        path.join(localAppData, "Programs", "codex", "codex.exe"),
      );
    } else if (binary === "opencode") {
      out.push(
        path.join(homeDir, ".opencode", "bin", "opencode.exe"),
        path.join(npmDir, "opencode.cmd"),
        path.join(npmDir, "opencode.exe"),
      );
    }
  } else {
    out.push(
      path.join(homeDir, ".local", "bin", binary),
      path.join(homeDir, ".opencode", "bin", binary),
      path.join("/usr/local/bin", binary),
      path.join("/opt/homebrew/bin", binary),
    );
    const nvmRoot = path.join(homeDir, ".nvm", "versions", "node");
    try {
      const entries = fsModule.readdirSync(nvmRoot).sort().reverse();
      for (const ver of entries) {
        out.push(path.join(nvmRoot, ver, "bin", binary));
      }
    } catch {
      // nvm not installed.
    }
  }
  return out;
}

function resolveCliBinary(provider, { cliPath = "", env = process.env, platform = process.platform, homeDir = os.homedir(), fsModule = fs } = {}) {
  const spec = getCliProviderSpec(provider);
  if (!spec) return null;
  const override = expandHome(cliPath, homeDir);
  if (override) {
    if (isFileSafe(fsModule, override)) return path.resolve(override);
    return findInPath(override, { env, platform, fsModule });
  }
  const fromPath = findInPath(spec.binary, { env, platform, fsModule });
  if (fromPath) return fromPath;

  for (const cand of wellKnownCandidates(spec.binary, { env, platform, homeDir, fsModule })) {
    if (isFileSafe(fsModule, cand)) return path.resolve(cand);
  }
  return null;
}

function runQuickCli(binPath, args, { timeoutMs = 4500, env = process.env, platform = process.platform, execFileFn = execFile } = {}) {
  const isWinBatch = platform === "win32" && /\.(cmd|bat)$/i.test(binPath);
  const childEnv = { ...env, NO_COLOR: "1", CI: "1" };
  return new Promise((resolve) => {
    execFileFn(
      binPath,
      args,
      { timeout: timeoutMs, env: childEnv, shell: isWinBatch, windowsHide: true },
      (err, stdout, stderr) => {
        const out = String(stdout || "");
        const errText = String(stderr || "");
        if (err) {
          resolve({ ok: false, stdout: out, stderr: errText || err.message || "failed", code: err.code });
          return;
        }
        resolve({ ok: true, stdout: out, stderr: errText, code: 0 });
      },
    );
  });
}

function parseModelListOutput(stdout) {
  const models = [];
  const seen = new Set();
  for (const rawLine of String(stdout || "").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#") || /^[-=─]+$/.test(line)) continue;
    // Skip table headers like "MODEL  DESCRIPTION" or "Available models:"
    if (/^(available\s+models|models?\b.*description|id\s+name)/i.test(line)) continue;
    const token = line.replace(/^[*•\-]\s+/, "").split(/\s+/)[0].replace(/[,:;]+$/, "");
    if (!token || token.length > 120 || !/^[a-z0-9][a-z0-9._:/#-]*$/i.test(token)) continue;
    if (!seen.has(token)) {
      seen.add(token);
      models.push(token);
    }
    if (models.length >= 60) break;
  }
  return models;
}

const AUTH_FAIL_RE = /not\s+logged\s+in|login\s+required|please\s+(?:log\s*in|sign\s*in)|unauthenticated|unauthorized|authentication\s+(?:failed|required)|401\b/i;

function parseOpenCodeAuthCount(stdout) {
  const trimmed = String(stdout || "").trim();
  if (!trimmed) return 0;
  try {
    const parsed = JSON.parse(trimmed);
    if (Array.isArray(parsed)) return parsed.length;
    if (parsed && typeof parsed === "object") {
      if (Array.isArray(parsed.credentials)) return parsed.credentials.length;
      if (Array.isArray(parsed.integrations)) return parsed.integrations.length;
      if (Array.isArray(parsed.providers)) return parsed.providers.length;
      return Object.keys(parsed).length;
    }
  } catch {
    // Plain-text fallback below.
  }
  if (/no\s+(?:stored\s+|configured\s+)?(?:credentials|integrations|accounts|auth)|^\s*0\s+credentials\b/i.test(trimmed)) {
    return 0;
  }
  const lines = trimmed
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !/^[-=─]+$/.test(l) && !/^(provider|integration|credentials|stored)\b/i.test(l));
  return lines.length;
}

function hasAnyOpenCodeEnvKey(env) {
  const keys = [
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "DEEPSEEK_API_KEY",
    "XAI_API_KEY",
    "MISTRAL_API_KEY",
  ];
  return keys.some((k) => Boolean(env && env[k]));
}

async function probeCliProvider(provider, options = {}) {
  const spec = getCliProviderSpec(provider);
  const platform = options.platform || process.platform;
  const env = options.env || process.env;
  if (!spec) {
    return {
      ok: false,
      installed: false,
      authOk: null,
      provider: String(provider || ""),
      binary: "",
      path: "",
      version: "",
      detail: `Unknown CLI provider: ${provider}`,
      installHint: "",
      policyNote: "",
    };
  }

  const installHint = getInstallHint(spec.id, platform);
  const binPath = resolveCliBinary(spec.id, options);
  if (!binPath) {
    return {
      ok: false,
      installed: false,
      authOk: null,
      provider: spec.id,
      binary: spec.binary,
      path: "",
      version: "",
      detail: `${spec.label} ('${spec.binary}') not found on PATH. Install it or set CLI Path.`,
      installHint,
      policyNote: spec.policyNote,
    };
  }

  const verRes = await runQuickCli(binPath, ["--version"], { ...options, platform, env });
  const versionLine = (verRes.stdout || verRes.stderr || "").trim().split(/\r?\n/)[0] || "";
  if (!verRes.ok && !versionLine) {
    return {
      ok: false,
      installed: false,
      authOk: null,
      provider: spec.id,
      binary: spec.binary,
      path: binPath,
      version: "",
      detail: `Found ${binPath}, but '--version' failed: ${verRes.stderr || "unknown error"}`,
      installHint,
      policyNote: spec.policyNote,
    };
  }

  let authOk = null;
  let detail = versionLine ? `${versionLine} · ${binPath}` : binPath;

  if (spec.id === "codex") {
    if (env.OPENAI_API_KEY) {
      authOk = true;
      detail = `${versionLine || "codex"} · OPENAI_API_KEY configured`;
    } else {
      const loginRes = await runQuickCli(binPath, ["login", "status"], { ...options, platform, env });
      const combined = `${loginRes.stdout}\n${loginRes.stderr}`.trim();
      const firstLine = combined.split(/\r?\n/).map((l) => l.trim()).find(Boolean) || "";
      if (loginRes.ok && !AUTH_FAIL_RE.test(combined)) {
        authOk = true;
        detail = [versionLine, firstLine || "signed in"].filter(Boolean).join(" · ");
      } else if (AUTH_FAIL_RE.test(combined)) {
        authOk = false;
        detail = `${versionLine ? `${versionLine} · ` : ""}Not signed in to Codex CLI. ${spec.loginHint}`;
      }
    }
  } else if (spec.id === "antigravity") {
    const modelsRes = await runQuickCli(binPath, ["models"], { ...options, platform, env });
    const combined = `${modelsRes.stdout}\n${modelsRes.stderr}`.trim();
    if (modelsRes.ok) {
      const models = parseModelListOutput(modelsRes.stdout);
      authOk = true;
      detail = models.length > 0
        ? `${versionLine || "agy"} · signed in (${models.length} model(s))`
        : `${versionLine || "agy"} · signed in`;
    } else if (AUTH_FAIL_RE.test(combined)) {
      authOk = false;
      detail = `${versionLine ? `${versionLine} · ` : ""}Not signed in to Antigravity CLI. ${spec.loginHint}`;
    } else if (env.GEMINI_API_KEY) {
      authOk = true;
      detail = `${versionLine || "agy"} · GEMINI_API_KEY configured`;
    }
  } else if (spec.id === "opencode") {
    let authRes = await runQuickCli(binPath, ["auth", "list", "--format", "json"], { ...options, platform, env });
    if (!authRes.ok && /unknown\s+flag|unrecognized|invalid\s+option/i.test(`${authRes.stdout}\n${authRes.stderr}`)) {
      authRes = await runQuickCli(binPath, ["auth", "list"], { ...options, platform, env });
    }
    if (authRes.ok) {
      const count = parseOpenCodeAuthCount(authRes.stdout);
      if (count > 0) {
        authOk = true;
        detail = `${versionLine || "opencode"} · signed in (${count} provider(s))`;
      } else if (hasAnyOpenCodeEnvKey(env)) {
        authOk = true;
        detail = `${versionLine || "opencode"} · API key env configured`;
      } else {
        authOk = false;
        detail = `${versionLine ? `${versionLine} · ` : ""}No providers signed in. ${spec.loginHint}`;
      }
    } else if (AUTH_FAIL_RE.test(`${authRes.stdout}\n${authRes.stderr}`)) {
      authOk = false;
      detail = `${versionLine ? `${versionLine} · ` : ""}Not signed in to OpenCode. ${spec.loginHint}`;
    } else if (hasAnyOpenCodeEnvKey(env)) {
      authOk = true;
      detail = `${versionLine || "opencode"} · API key env configured`;
    }
  }

  return {
    ok: authOk !== false,
    installed: true,
    authOk,
    provider: spec.id,
    binary: spec.binary,
    path: binPath,
    version: versionLine,
    detail,
    installHint,
    policyNote: spec.policyNote,
  };
}

const CODEX_FALLBACK_MODELS = [
  "gpt-5.4",
  "gpt-5.3-codex",
  "gpt-5.2-codex",
  "gpt-5.1-codex-mini",
  "codex-mini-latest",
];

function readCodexModelsCache({ env = process.env, homeDir = os.homedir(), fsModule = fs } = {}) {
  const codexHome = (env && env.CODEX_HOME) ? expandHome(env.CODEX_HOME, homeDir) : path.join(homeDir, ".codex");
  const models = [];
  const seen = new Set();

  // Optional: read non-secret top-level `model = "..."` from ~/.codex/config.toml (never auth.json).
  try {
    const configPath = path.join(codexHome, "config.toml");
    if (isFileSafe(fsModule, configPath)) {
      const rawCfg = fsModule.readFileSync(configPath, "utf8");
      const m = rawCfg.match(/^\s*model\s*=\s*["']([^"'\r\n]+)["']/m);
      if (m && m[1] && m[1].trim()) {
        const cfgModel = m[1].trim();
        seen.add(cfgModel);
        models.push(cfgModel);
      }
    }
  } catch {
    // Ignore unreadable config.toml.
  }

  // Read Codex CLI's non-secret model catalog cache (~/.codex/models_cache.json).
  try {
    const cachePath = path.join(codexHome, "models_cache.json");
    if (isFileSafe(fsModule, cachePath)) {
      const parsed = JSON.parse(fsModule.readFileSync(cachePath, "utf8"));
      const rawList = Array.isArray(parsed)
        ? parsed
        : (parsed && Array.isArray(parsed.models) ? parsed.models : []);
      const visible = rawList
        .filter((entry) => {
          if (!entry || typeof entry !== "object") return false;
          const vis = String(entry.visibility || "list").trim().toLowerCase();
          return vis !== "hide" && vis !== "none" && vis !== "hidden";
        })
        .map((entry, idx) => ({
          slug: String(entry.slug || entry.id || "").trim(),
          priority: typeof entry.priority === "number" ? entry.priority : idx + 1000,
          idx,
        }))
        .filter((item) => Boolean(item.slug))
        .sort((a, b) => a.priority - b.priority || a.idx - b.idx);

      for (const item of visible) {
        if (!seen.has(item.slug)) {
          seen.add(item.slug);
          models.push(item.slug);
        }
        if (models.length >= 60) break;
      }
    }
  } catch {
    // Ignore missing or invalid models_cache.json.
  }

  return models.length > 0 ? models : CODEX_FALLBACK_MODELS.slice();
}

async function listCliModels(provider, options = {}) {
  const spec = getCliProviderSpec(provider);
  if (!spec) {
    return [];
  }
  if (spec.id === "codex") {
    return readCodexModelsCache(options);
  }
  if (spec.id !== "antigravity" && spec.id !== "opencode") {
    return [];
  }
  const binPath = resolveCliBinary(spec.id, options);
  if (!binPath) return [];
  const res = await runQuickCli(binPath, ["models"], { timeoutMs: 6000, ...options });
  if (!res.ok) return [];
  return parseModelListOutput(res.stdout);
}

module.exports = {
  CLI_PROVIDER_IDS,
  CLI_PROVIDER_SPECS,
  normalizeCliProvider,
  isCliProvider,
  getCliProviderSpec,
  getInstallHint,
  resolveCliBinary,
  parseModelListOutput,
  parseOpenCodeAuthCount,
  readCodexModelsCache,
  probeCliProvider,
  listCliModels,
};
