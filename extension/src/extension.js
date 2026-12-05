"use strict";

const fs = require("fs");
const path = require("path");
const { BlockTeachingController } = require("./blockTeaching");
const { ClientBridge } = require("./bridge");
const {
  CLI_PROVIDER_IDS,
  getCliProviderSpec,
  isCliProvider,
  listCliModels,
  probeCliProvider,
} = require("./cliProviders");
const { FileCompletionReveal } = require("./fileCompletionReveal");
const { playFileCompletionSound } = require("./fileCompletionSound");
const { HollowGitCodeLensProvider, HollowGitDiagnostics } = require("./editorUX");
const { GhostTextController } = require("./ghostText");
const { runPreflightChecks } = require("./preflight");
const {
  deriveProjectFolderName,
  discoverProjects,
  resolvePracticeRoot,
  resolveProjectTarget,
  validateProjectDeletion,
  deleteProjectDir,
} = require("./projects");
const { customEffortProvider, effortOptions, normalizeEffort, providerEffortLevels, vscodeEffortLevels } = require("./llmEffort");
const { HollowGitSidebarProvider } = require("./sidebarView");
const {
  defaultPythonBinary,
  pathsEqual,
  relativePosixIfInside,
  safeResolveUnder,
} = require("./pathUtils");
const { validateHttpEndpointUrl, validateSourceInput } = require("./urlValidator");
const { VscodeLmProxy, pickBestModel } = require("./vscodeLmBridge");
const { ensureWorkspaceVscodeSettings } = require("./workspaceSettings");

const SECRET_API_KEY = "hollowgit.llmApiKey";
const PROVIDER_PREFS_STATE_KEY = "hollowgit.llmProviderPrefs";
const PREFETCH_THRESHOLD = 4;
const DEFAULT_PREFETCH_BACKOFF_MS = [30_000, 120_000, 600_000];
const MAX_PREFETCH_FAILURES = 3;

const OPEN_REPO_STAGES = [
  { id: "clone", label: "Clone" },
  { id: "manifest", label: "Analyze" },
  { id: "plan", label: "Roadmap" },
  { id: "teaching", label: "Mentor Guide" },
  { id: "workspace", label: "Workspace" },
];

function buildStageStates(stageDefs, activeStageId) {
  if (!Array.isArray(stageDefs) || stageDefs.length === 0) return null;
  if (activeStageId === "ready") {
    return stageDefs.map((s) => ({ id: s.id, label: s.label, status: "done" }));
  }
  const activeIdx = stageDefs.findIndex((s) => s.id === activeStageId);
  return stageDefs.map((s, idx) => ({
    id: s.id,
    label: s.label,
    status: activeIdx < 0
      ? (idx === 0 ? "active" : "pending")
      : (idx < activeIdx ? "done" : (idx === activeIdx ? "active" : "pending")),
  }));
}

function createCancelToken() {
  const listeners = new Set();
  const token = {
    aborted: false,
    cancel() {
      if (token.aborted) return;
      token.aborted = true;
      for (const fn of Array.from(listeners)) {
        try {
          fn();
        } catch {
          // Ignore listener errors during cancellation.
        }
      }
      listeners.clear();
    },
    onCancel(fn) {
      if (typeof fn !== "function") return;
      if (token.aborted) {
        try {
          fn();
        } catch {
          // Ignore listener errors during cancellation.
        }
        return;
      }
      listeners.add(fn);
    },
    offCancel(fn) {
      listeners.delete(fn);
    },
  };
  return token;
}

function getTrustedConfig(conf, key, fallback) {
  if (conf && typeof conf.inspect === "function") {
    const info = conf.inspect(key);
    if (info && typeof info === "object") {
      if (info.globalValue !== undefined) return info.globalValue;
      if (info.defaultValue !== undefined) return info.defaultValue;
      return fallback;
    }
  }
  return conf && typeof conf.get === "function" ? conf.get(key, fallback) : fallback;
}

function createController(vscode, context, overrides = {}) {
  const storageDir = context && context.globalStorageUri ? context.globalStorageUri.fsPath : "";
  const nowFn = typeof overrides.now === "function" ? overrides.now : () => Date.now();
  const prefetchBackoffMs = Array.isArray(overrides.prefetchBackoffMs)
    ? overrides.prefetchBackoffMs
    : DEFAULT_PREFETCH_BACKOFF_MS;

  function resolveBridgeRuntimeConfig() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const rawPy = String(getTrustedConfig(conf, "pythonPath", defaultPythonBinary()) || "").trim();
    const pythonPath = rawPy || defaultPythonBinary();
    const rawRoot = String(getTrustedConfig(conf, "projectRoot", "") || "").trim();
    const projectRoot = rawRoot || path.resolve(__dirname, "..", "..");
    return { pythonPath, projectRoot };
  }

  const initialRuntime = resolveBridgeRuntimeConfig();

  const memorySecrets = new Map();
  const secrets = (context && context.secrets) || {
    get: async (k) => (memorySecrets.has(k) ? memorySecrets.get(k) : undefined),
    store: async (k, v) => { memorySecrets.set(k, v); },
    delete: async (k) => { memorySecrets.delete(k); },
  };

  const outputChannel = vscode.window.createOutputChannel
    ? vscode.window.createOutputChannel("HollowGit")
    : { appendLine() {}, show() {}, dispose() {} };
  const lmProxy = overrides.lmProxy || new VscodeLmProxy(vscode, outputChannel);

  let hasApiKey = false;
  let vscodeLmModels = [];
  let lmWarnedMissing = false;
  let prefetchInFlight = null;
  let fileCompletion = null;
  let prefetchCancelToken = null;
  let prefetchFailureCount = 0;
  let prefetchCooldownUntil = 0;
  let prefetchTripped = false;
  const actionLocks = new Set();
  const saveInFlightByPath = new Map();
  const savePendingByPath = new Map();

  function resetPrefetchCircuit() {
    prefetchFailureCount = 0;
    prefetchCooldownUntil = 0;
    prefetchTripped = false;
  }

  async function runExclusive(lockKey, fn) {
    if (actionLocks.has(lockKey)) {
      return null;
    }
    actionLocks.add(lockKey);
    try {
      return await fn();
    } finally {
      actionLocks.delete(lockKey);
    }
  }

  const cliProber = overrides.probeCliProvider || probeCliProvider;
  const cliModelLister = overrides.listCliModels || listCliModels;
  const cliStatusByProvider = {};
  const fallbackProviderPrefs = {};

  function getProviderPrefsMap() {
    const stored = context && context.globalState && typeof context.globalState.get === "function"
      ? context.globalState.get(PROVIDER_PREFS_STATE_KEY)
      : null;
    if (stored && typeof stored === "object" && !Array.isArray(stored)) {
      return { ...fallbackProviderPrefs, ...stored };
    }
    return { ...fallbackProviderPrefs };
  }

  async function saveProviderPrefs(providerId, patch) {
    if (!providerId) return;
    const all = getProviderPrefsMap();
    const prev = (all[providerId] && typeof all[providerId] === "object") ? all[providerId] : {};
    const nextEntry = {
      model: typeof patch.model === "string" ? patch.model : String(prev.model || ""),
      cliPath: typeof patch.cliPath === "string" ? patch.cliPath : String(prev.cliPath || ""),
      effort: normalizeEffort(patch.effort ?? prev.effort),
    };
    fallbackProviderPrefs[providerId] = nextEntry;
    const updated = { ...all, [providerId]: nextEntry };
    if (context && context.globalState && typeof context.globalState.update === "function") {
      try {
        await context.globalState.update(PROVIDER_PREFS_STATE_KEY, updated);
      } catch {
        // Non-fatal state persistence error.
      }
    }
  }

  async function refreshVscodeLmModels() {
    const models = await lmProxy.listModels();
    vscodeLmModels = models.map((m) => ({
      id: m.id || "",
      name: m.name || m.id || "",
      vendor: m.vendor || "",
      family: m.family || "",
      effortLevels: vscodeEffortLevels(m),
    }));
    return vscodeLmModels;
  }

  const ALLOWED_LLM_PROVIDERS = new Set(["vscode-lm", ...CLI_PROVIDER_IDS, "custom"]);

  function currentLlmProvider() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const raw = String(getTrustedConfig(conf, "llmProvider", "vscode-lm") || "vscode-lm").trim().toLowerCase();
    if (raw === "agy") return "antigravity";
    return ALLOWED_LLM_PROVIDERS.has(raw) ? raw : "vscode-lm";
  }

  function currentLlmCliPath() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    return String(getTrustedConfig(conf, "llmCliPath", "") || "").trim();
  }

  let localEffortState = { key: "", levels: [] };

  function currentEffortConfig() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    return {
      model: String(getTrustedConfig(conf, "llmModel", "") || "").trim(),
      baseUrl: String(getTrustedConfig(conf, "llmBaseUrl", "") || process.env.HOLLOWGIT_LLM_BASE_URL || "").trim(),
      customFormat: getTrustedConfig(conf, "llmCustomReasoningFormat", "auto"),
      effort: normalizeEffort(getTrustedConfig(conf, "llmReasoningEffort", "medium")),
    };
  }

  function localEffortKey(provider, { model, baseUrl, customFormat }) {
    return provider === "custom" && ["ollama", "lmstudio"].includes(customEffortProvider(baseUrl, customFormat))
      ? JSON.stringify([baseUrl, model, customFormat])
      : "";
  }

  async function refreshLocalEffortOptions() {
    const key = localEffortKey(currentLlmProvider(), currentEffortConfig());
    const pending = { key, levels: [] };
    localEffortState = pending;
    if (key && currentServerUrl().toLowerCase() === "local" && typeof bridge.localEffortOptions === "function") {
      try {
        const result = await bridge.localEffortOptions();
        if (localEffortState === pending && Array.isArray(result.options)) {
          localEffortState = { key, levels: result.options };
        }
      } catch {
        // Old or unavailable local servers can continue with their default settings.
      }
    }
    syncSidebar();
  }

  async function refreshCliProviderStatus(provider = currentLlmProvider()) {
    if (!isCliProvider(provider)) return null;
    const status = await cliProber(provider, { cliPath: currentLlmCliPath() });
    cliStatusByProvider[provider] = status;
    return status;
  }

  function currentServerUrl() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    return String(getTrustedConfig(conf, "serverUrl", "local") || "local").trim() || "local";
  }

  function canShareExcerpts() {
    return getTrustedConfig(vscode.workspace.getConfiguration("hollowgit"), "uploadExcerpts", true) === true;
  }

  async function checkLlmReady() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const provider = currentLlmProvider();
    const baseUrl = String(getTrustedConfig(conf, "llmBaseUrl", "") || "").trim();
    const apiKey = (await secrets.get(SECRET_API_KEY)) || "";
    hasApiKey = Boolean(apiKey);

    if (/^https?:/i.test(currentServerUrl())) return { ok: true, provider: "server" };
    if (provider === "vscode-lm") {
      const models = await refreshVscodeLmModels();
      if (!models.length) {
        return {
          ok: false,
          provider,
          reason: "No VS Code Built-in AI model detected. Sign in to GitHub Copilot (Free or Pro) or switch to a CLI or Custom provider in Settings -> Mentor Guide.",
        };
      }
      return { ok: true, provider, models };
    }

    if (isCliProvider(provider)) {
      const status = await refreshCliProviderStatus(provider);
      if (!status || !status.ok) {
        return {
          ok: false,
          provider,
          status,
          reason: (status && status.detail) || `CLI provider '${provider}' is not ready. Check Settings -> Mentor Guide.`,
        };
      }
      return { ok: true, provider, status };
    }

    const effectiveBase = baseUrl || process.env.HOLLOWGIT_LLM_BASE_URL || "";
    if (!effectiveBase) {
      return {
        ok: false,
        provider,
        reason: "Custom LLM provider requires a Base URL in Settings -> Mentor Guide.",
      };
    }
    const checkedUrl = validateHttpEndpointUrl(effectiveBase, { allowEmpty: false });
    if (!checkedUrl.ok) {
      return { ok: false, provider, reason: `Invalid Custom Base URL: ${checkedUrl.error}` };
    }
    return { ok: true, provider };
  }

  async function buildLlmEnv() {
    const { model, baseUrl, effort, customFormat } = currentEffortConfig();
    const env = { HOLLOWGIT_LLM_REASONING_EFFORT: effort };
    const provider = currentLlmProvider();
    const cliPath = currentLlmCliPath();
    const apiKey = (await secrets.get(SECRET_API_KEY)) || "";
    hasApiKey = Boolean(apiKey);

    if (provider === "vscode-lm") {
      const lmRes = await lmProxy.getBridgeEnv(model);
      if (lmRes.ok) {
        lmWarnedMissing = false;
        outputChannel.appendLine(`[HollowGit LLM] provider=vscode-lm model=${(lmRes.env && lmRes.env.HOLLOWGIT_LLM_MODEL) || model || "auto"}`);
        return {
          ...lmRes.env,
          HOLLOWGIT_LLM_REASONING_EFFORT: vscodeEffortLevels(lmRes.model).includes(effort) ? effort : "default",
        };
      }
      outputChannel.appendLine(`[HollowGit vscode.lm] ${lmRes.reason}`);
      if (!lmWarnedMissing) {
        lmWarnedMissing = true;
        pushNotice({
          level: "error",
          title: "Mentor Guide requires a model",
          detail: `${lmRes.reason} Sign in to Copilot or choose another LLM provider in Settings.`,
        });
      }
      throw new Error(`Mentor Guide requires a model: ${lmRes.reason}`);
    }

    if (isCliProvider(provider)) {
      const status = await refreshCliProviderStatus(provider);
      if (!status || !status.ok) {
        const reason = (status && status.detail) || `CLI provider '${provider}' is not ready.`;
        outputChannel.appendLine(`[HollowGit ${provider}] ${reason}`);
        throw new Error(`Mentor Guide requires a model: ${reason}`);
      }
      env.HOLLOWGIT_LLM_PROVIDER = provider;
      if (model) env.HOLLOWGIT_LLM_MODEL = model;
      if (cliPath) env.HOLLOWGIT_LLM_CLI_PATH = cliPath;
      outputChannel.appendLine(`[HollowGit LLM] provider=${provider} model=${model || "(CLI default)"} bin=${status.path || cliPath || provider}`);
      return env;
    }

    if (baseUrl) {
      const checkedUrl = validateHttpEndpointUrl(baseUrl, { allowEmpty: false });
      if (!checkedUrl.ok) {
        throw new Error(`Invalid LLM Base URL: ${checkedUrl.error}`);
      }
      env.HOLLOWGIT_LLM_BASE_URL = checkedUrl.normalized;
    }
    env.HOLLOWGIT_LLM_PROVIDER = provider;
    if (model) env.HOLLOWGIT_LLM_MODEL = model;
    if (apiKey) env.HOLLOWGIT_LLM_API_KEY = apiKey;
    env.HOLLOWGIT_LLM_CUSTOM_REASONING_FORMAT = customFormat;
    outputChannel.appendLine(`[HollowGit LLM] provider=${provider} model=${model || "(default)"} baseUrl=${env.HOLLOWGIT_LLM_BASE_URL || "(default)"}`);
    return env;
  }

  const bridge = overrides.bridge || new ClientBridge({
    pythonPath: initialRuntime.pythonPath,
    projectRoot: initialRuntime.projectRoot,
    storageDir,
    getExtraEnv: buildLlmEnv,
    getConfig: resolveBridgeRuntimeConfig,
    onLog: (line) => outputChannel.appendLine(line),
  });
  const preflightRunner = overrides.preflightRunner || runPreflightChecks;

  function workspaceRoot() {
    const folders = vscode.workspace.workspaceFolders;
    if (!folders || !folders.length) return null;
    return folders[0].uri.fsPath;
  }

  let currentTaskId = null;
  let lastRoadmap = null;
  let activeDetail = null;
  let activeBlockIndex = 0;
  let lastPreflight = null;
  let cachedProjects = [];
  let projectsCacheWs = null;
  let settingsOpen = false;
  let settingsTab = "ai";
  let autoTerminalOpened = false;
  let activeActivity = null;
  let notices = [];
  let noticeSeq = 0;
  const noticeTimers = new Map();

  function refreshProjectsCache(ws = workspaceRoot()) {
    projectsCacheWs = ws || null;
    cachedProjects = ws ? discoverProjects(ws) : [];
    return cachedProjects;
  }

  function clearNoticeTimers() {
    for (const timer of noticeTimers.values()) {
      clearTimeout(timer);
    }
    noticeTimers.clear();
  }

  function dismissNotice(id) {
    const timer = noticeTimers.get(id);
    if (timer) {
      clearTimeout(timer);
      noticeTimers.delete(id);
    }
    const next = notices.filter((n) => n.id !== id);
    if (next.length !== notices.length) {
      notices = next;
      syncSidebar();
    }
  }

  function pushNotice({ level = "info", title, detail = "", action = null, autoHideMs = null } = {}) {
    const cleanTitle = String(title || "").trim();
    const cleanDetail = String(detail || "").trim();
    if (!cleanTitle) return null;
    outputChannel.appendLine(`[HollowGit ${String(level).toUpperCase()}] ${cleanTitle}${cleanDetail ? ` — ${cleanDetail}` : ""}`);
    const id = ++noticeSeq;
    // Deduplicate identical titles so repeated actions update cleanly instead of stacking.
    for (const existing of notices) {
      if (existing.title === cleanTitle && existing.detail === cleanDetail) {
        const oldTimer = noticeTimers.get(existing.id);
        if (oldTimer) {
          clearTimeout(oldTimer);
          noticeTimers.delete(existing.id);
        }
      }
    }
    const deduped = notices.filter((n) => !(n.title === cleanTitle && n.detail === cleanDetail));
    const entry = {
      id,
      level,
      title: cleanTitle,
      detail: cleanDetail,
      ...(action ? { action } : {}),
    };
    notices = [entry, ...deduped].slice(0, 3);
    const timeoutMs = autoHideMs !== null
      ? autoHideMs
      : (level === "info" || level === "success" ? 6500 : 0);
    if (timeoutMs > 0) {
      const timer = setTimeout(() => {
        noticeTimers.delete(id);
        notices = notices.filter((n) => n.id !== id);
        syncSidebar();
      }, timeoutMs);
      if (typeof timer.unref === "function") timer.unref();
      noticeTimers.set(id, timer);
    }
    syncSidebar();
    return entry;
  }

  let activeActivityCancel = null;

  function cancelActiveActivity() {
    if (typeof activeActivityCancel === "function") {
      const fn = activeActivityCancel;
      activeActivityCancel = null;
      if (activeActivity) {
        activeActivity = {
          ...activeActivity,
          detail: "Cancelling...",
          cancellable: false,
        };
        syncSidebar();
      }
      try {
        fn();
      } catch {
        // Ignore cancel handler errors.
      }
    }
  }

  async function withSidebarActivity(title, detail, fn, options = {}) {
    const id = ++noticeSeq;
    const stageDefs = Array.isArray(options.stages) ? options.stages : null;
    const initialPercent = typeof options.percent === "number" ? options.percent : null;
    activeActivity = {
      id,
      title: String(title || "Working..."),
      detail: String(detail || ""),
      startedAt: Date.now(),
      percent: initialPercent,
      step: stageDefs ? 1 : null,
      totalSteps: stageDefs ? stageDefs.length : null,
      stage: stageDefs && stageDefs[0] ? stageDefs[0].id : null,
      stages: stageDefs ? buildStageStates(stageDefs, stageDefs[0].id) : null,
      meta: null,
      cancellable: Boolean(options.cancellable && typeof options.onCancel === "function"),
    };
    activeActivityCancel = activeActivity.cancellable ? options.onCancel : null;
    syncSidebar();

    const updateProgress = (ev) => {
      if (!activeActivity || activeActivity.id !== id || !ev || typeof ev !== "object") return;
      const prevPct = typeof activeActivity.percent === "number" ? activeActivity.percent : 0;
      const nextPct = typeof ev.percent === "number"
        ? Math.max(prevPct, Math.min(100, Math.round(ev.percent)))
        : activeActivity.percent;
      const nextStage = ev.stage || activeActivity.stage;
      const nextMeta = ev.meta && typeof ev.meta === "object"
        ? { ...(activeActivity.meta || {}), ...ev.meta }
        : activeActivity.meta;
      const nextDetail = typeof ev.detail === "string" && ev.detail
        ? ev.detail
        : (typeof ev.label === "string" && ev.label ? ev.label : activeActivity.detail);
      activeActivity = {
        ...activeActivity,
        detail: nextDetail,
        label: typeof ev.label === "string" && ev.label ? ev.label : activeActivity.label,
        percent: nextPct,
        step: typeof ev.step === "number" ? ev.step : activeActivity.step,
        totalSteps: typeof ev.total_steps === "number" ? ev.total_steps : activeActivity.totalSteps,
        stage: nextStage,
        stages: stageDefs ? buildStageStates(stageDefs, nextStage) : activeActivity.stages,
        meta: nextMeta,
      };
      syncSidebar();
    };

    try {
      return await fn(updateProgress);
    } finally {
      if (activeActivity && activeActivity.id === id) {
        activeActivity = null;
        activeActivityCancel = null;
        syncSidebar();
      }
    }
  }

  const ghostController = new GhostTextController(vscode, workspaceRoot);
  const blockTeachingController = new BlockTeachingController(vscode, workspaceRoot, (blockIdx) => {
    activeBlockIndex = blockIdx;
    syncSidebar();
  });
  const fileCompletionReveal = new FileCompletionReveal(vscode);
  const playCompletionSound = overrides.playFileCompletionSound || playFileCompletionSound;
  const diagnostics = new HollowGitDiagnostics(vscode);
  const codeLensProvider = new HollowGitCodeLensProvider(vscode, () => ({
    workspaceRoot: workspaceRoot(),
    activeDetail,
    roadmap: lastRoadmap,
    ghostMode: ghostController.getMode(),
  }));

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  statusBar.command = "hollowgit.focusPanel";
  statusBar.text = "HollowGit: Ready";
  statusBar.show();

  const ghostStatusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 99);
  ghostStatusBar.command = "hollowgit.toggleGhostText";
  ghostStatusBar.text = "$(sparkle) Ghost: inline";
  ghostStatusBar.show();

  const sidebarProvider = new HollowGitSidebarProvider(async (msg) => {
    if (!msg) return;
    try {
      if (msg.type === "openRepo") await openRepo();
      else if (msg.type === "selectTask") await selectTask(msg.taskId, false);
      else if (msg.type === "openTaskFile") await openTaskFile(msg.taskId);
      else if (msg.type === "toggleGhostText") await toggleGhostText();
      else if (msg.type === "checkCurrentTask") await checkCurrentTask();
      else if (msg.type === "runMilestone") await runMilestone(msg.taskId);
      else if (msg.type === "checkEnvironment") await checkEnvironment(true);
      else if (msg.type === "openIsolatedTerminal") await openIsolatedTerminal();
      else if (msg.type === "installRepoDeps") await installRepoDeps(msg.target || null);
      else if (msg.type === "copyText" && msg.text) await copyTextToClipboard(msg.text);
      else if (msg.type === "refreshRepoEnv") await refreshRepoEnv();
      else if (msg.type === "changePythonVersion") await changePythonVersion();
      else if (msg.type === "switchProjectDir") await switchProjectDir(msg.dir);
      else if (msg.type === "deleteProjectDir") await deleteProject(msg.dir);
      else if (msg.type === "toggleSettings") await toggleSettings();
      else if (msg.type === "openSettings") await toggleSettings(true, msg.tab);
      else if (msg.type === "closeSettings") await toggleSettings(false);
      else if (msg.type === "setSettingsTab") setSettingsTab(msg.value);
      else if (msg.type === "setFileCompletionSound" && typeof msg.value === "boolean") {
        await vscode.workspace.getConfiguration("hollowgit").update("fileCompletionSound", msg.value, true);
        syncSidebar();
      }
      else if (msg.type === "setLanguageLlm") await setLanguageLlm(msg.value);
      else if (msg.type === "setLlmProvider") await setLlmProvider(msg.value);
      else if (msg.type === "setLlmReasoningEffort") await setLlmReasoningEffort(msg.value);
      else if (msg.type === "setLlmApiKey") await setLlmApiKey();
      else if (msg.type === "clearLlmApiKey") await clearLlmApiKey();
      else if (msg.type === "editLlmModel") await editLlmModel();
      else if (msg.type === "editLlmBaseUrl") await editLlmBaseUrl();
      else if (msg.type === "editLlmCliPath") await editLlmCliPath();
      else if (msg.type === "checkCliProvider") await checkCliProvider();
      else if (msg.type === "editServerUrl") await editServerUrl();
      else if (msg.type === "jumpToBlock") await jumpToBlock(msg);
      else if (msg.type === "dismissNotice") dismissNotice(msg.id);
      else if (msg.type === "cancelActivity") cancelActiveActivity();
      else if (msg.type === "cancelPrefetch") {
        prefetchTripped = true;
        prefetchCancelToken?.cancel();
      }
      else if (msg.type === "openRelativeFile") await openRelativeFileInEditor(msg.path);
      else if (msg.type === "exploreCompletedFile") await exploreCompletedFile();
      else if (msg.type === "continueAfterFile") await continueAfterFile();
      else if (msg.type === "applyLanguageToRepo") await applyLanguageToRepo();
      else if (msg.type === "retryMissingTeaching") await retryMissingTeaching();
      else if (msg.type === "resumeStrictMode") await setSessionMode("strict");
      else if (msg.type === "resetRepoProgress") await resetRepoProgress();
    } catch (err) {
      pushNotice({
        level: "error",
        title: "HollowGit error",
        detail: err && err.message ? err.message : String(err),
      });
    }
  }, {
    extensionUri: context && context.extensionUri ? context.extensionUri : null,
    vscode,
  });

  function currentLanguageLlm() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    return conf.get("languageLlm", "en") || "en";
  }

  function isGraduated() {
    return Boolean(lastRoadmap && lastRoadmap.progress && lastRoadmap.progress.graduated);
  }

  function updateStatusBars() {
    const mode = ghostController.getMode();
    ghostStatusBar.text = isGraduated() ? "$(sparkle) Ghost: paused" : `$(sparkle) Ghost: ${mode}`;
    if (!lastRoadmap || !lastRoadmap.progress) {
      statusBar.text = lastPreflight && !lastPreflight.ready ? "HollowGit: Setup Needed" : "HollowGit: Ready";
      return;
    }
    const p = lastRoadmap.progress;
    statusBar.text = p.graduated
      ? `HollowGit: ✓ ${p.passed}/${p.total} (Free-Edit)`
      : `HollowGit: ${p.passed}/${p.total} (${p.percent}%)`;
  }

  function syncCustomTabContext(editor) {
    if (!vscode.commands || typeof vscode.commands.executeCommand !== "function") return;
    const ed = editor !== undefined ? editor : (vscode.window && vscode.window.activeTextEditor);
    const active = !isGraduated() && ghostController.isCustomTabActiveForEditor(ed);
    Promise.resolve(
      vscode.commands.executeCommand("setContext", "hollowgit.customTabActive", active),
    ).catch(() => {});
  }

  function syncSidebar(extra = {}) {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const ws = workspaceRoot();
    if (ws !== projectsCacheWs) {
      refreshProjectsCache(ws);
    }
    const activeProvider = currentLlmProvider();
    const effortConfig = currentEffortConfig();
    const localKey = localEffortKey(activeProvider, effortConfig);
    const localLevels = localEffortState.key === localKey ? localEffortState.levels : [];
    const vscodeModel = pickBestModel(vscodeLmModels, effortConfig.model);
    const serverManaged = currentServerUrl().toLowerCase() !== "local";
    const levels = serverManaged ? [] : providerEffortLevels(activeProvider, { ...effortConfig, localLevels, vscodeModel });
    const llmEffortOptions = effortOptions(levels);
    const selectedEffort = llmEffortOptions.some((option) => option.value === effortConfig.effort)
      ? effortConfig.effort : "default";
    sidebarProvider.update({
      roadmap: lastRoadmap,
      detail: activeDetail,
      activeBlockIndex,
      preflight: lastPreflight,
      projects: cachedProjects,
      languageLlm: currentLanguageLlm(),
      llmProvider: activeProvider,
      llmModel: String(getTrustedConfig(conf, "llmModel", "") || ""),
      llmBaseUrl: String(getTrustedConfig(conf, "llmBaseUrl", "") || ""),
      llmCliPath: currentLlmCliPath(),
      llmReasoningEffort: selectedEffort,
      llmEffortOptions,
      llmEffortDetail: serverManaged
        ? "Thinking effort is configured on your HollowGit server."
        : levels.length === 0 && activeProvider === "opencode"
          ? "Choose an OpenCode model to set its thinking variant."
          : levels.length === 0 && activeProvider === "vscode-lm"
            ? "This VS Code language model uses its own thinking setting."
            : levels.length === 0 ? "No thinking levels are available for this model or endpoint." : "",
      cliProviderStatus: isCliProvider(activeProvider) ? (cliStatusByProvider[activeProvider] || null) : null,
      hasApiKey,
      vscodeLmModels,
      serverUrl: currentServerUrl(),
      prefetching: Boolean(prefetchInFlight),
      activity: activeActivity,
      notices: notices.slice(),
      settingsOpen,
      settingsTab,
      fileCompletionSound: getTrustedConfig(conf, "fileCompletionSound", true) === true,
      fileCompletion: fileCompletion && fileCompletion.workspace === ws ? {
        path: fileCompletion.path,
        practicePath: fileCompletion.practicePath,
        generating: Boolean(fileCompletion.cancelToken),
        error: fileCompletion.error,
        finished: Boolean(lastRoadmap?.progress?.complete || lastRoadmap?.progress?.graduated),
      } : null,
      ...extra,
    });
    updateStatusBars();
    codeLensProvider.refresh();
    syncCustomTabContext();
  }

  function setSettingsTab(tab) {
    const allowed = new Set(["ai", "projects", "system"]);
    settingsTab = allowed.has(tab) ? tab : "ai";
    if (settingsTab === "projects") {
      refreshProjectsCache();
    }
    syncSidebar();
    return settingsTab;
  }

  async function toggleSettings(forceState, tab = null) {
    settingsOpen = typeof forceState === "boolean" ? forceState : !settingsOpen;
    if (tab && ["ai", "projects", "system"].includes(tab)) {
      settingsTab = tab;
    }
    hasApiKey = Boolean(await secrets.get(SECRET_API_KEY));
    if (settingsOpen) {
      refreshProjectsCache();
      await refreshVscodeLmModels();
      if (isCliProvider(currentLlmProvider())) {
        await refreshCliProviderStatus(currentLlmProvider());
      }
    }
    if (settingsOpen) await refreshLocalEffortOptions();
    if (settingsOpen && !lastPreflight) {
      await checkEnvironment(false);
    }
    syncSidebar();
    return settingsOpen;
  }

  async function setLlmProvider(provider) {
    const prev = currentLlmProvider();
    const next = ALLOWED_LLM_PROVIDERS.has(provider) ? provider : "vscode-lm";
    const conf = vscode.workspace.getConfiguration("hollowgit");
    if (prev !== next) {
      const prevModel = String(getTrustedConfig(conf, "llmModel", "") || "").trim();
      const prevCliPath = currentLlmCliPath();
      await saveProviderPrefs(prev, { model: prevModel, cliPath: prevCliPath, effort: currentEffortConfig().effort });
      const allPrefs = getProviderPrefsMap();
      const nextPrefs = (allPrefs[next] && typeof allPrefs[next] === "object")
        ? allPrefs[next]
        : { model: "", cliPath: "" };
      if (typeof conf.update === "function") {
        await conf.update("llmProvider", next, true);
        await conf.update("llmModel", String(nextPrefs.model || ""), true);
        await conf.update("llmCliPath", String(nextPrefs.cliPath || ""), true);
        await conf.update("llmReasoningEffort", normalizeEffort(nextPrefs.effort), true);
      }
    } else if (typeof conf.update === "function") {
      await conf.update("llmProvider", next, true);
    }
    resetPrefetchCircuit();
    if (next === "vscode-lm") {
      lmWarnedMissing = false;
      await refreshVscodeLmModels();
    } else if (isCliProvider(next)) {
      await refreshCliProviderStatus(next);
    }
    await refreshLocalEffortOptions();
    return next;
  }

  async function setLlmReasoningEffort(value) {
    const options = sidebarProvider.state.llmEffortOptions || [];
    if (!options.some((option) => option.value === value) || currentServerUrl().toLowerCase() !== "local") return null;
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const provider = currentLlmProvider();
    if (typeof conf.update === "function") await conf.update("llmReasoningEffort", value, true);
    await saveProviderPrefs(provider, { effort: value });
    resetPrefetchCircuit();
    syncSidebar();
    return value;
  }

  async function checkCliProvider() {
    const provider = currentLlmProvider();
    if (!isCliProvider(provider)) return null;
    const status = await refreshCliProviderStatus(provider);
    syncSidebar();
    return status;
  }

  async function editLlmCliPath() {
    if (!vscode.window.showInputBox) return null;
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const provider = currentLlmProvider();
    const spec = getCliProviderSpec(provider);
    const current = currentLlmCliPath();
    const entered = await vscode.window.showInputBox({
      prompt: `Custom executable path for ${spec ? spec.label : "CLI provider"} (leave blank to auto-detect on PATH)`,
      value: current,
      placeHolder: spec ? `e.g. ~/.local/bin/${spec.binary}` : "",
    });
    if (entered === undefined) return null;
    const next = entered.trim();
    if (typeof conf.update === "function") {
      await conf.update("llmCliPath", next, true);
    }
    await saveProviderPrefs(provider, { cliPath: next });
    if (isCliProvider(provider)) {
      await refreshCliProviderStatus(provider);
    }
    resetPrefetchCircuit();
    syncSidebar();
    return next;
  }

  async function setLlmApiKey() {
    if (!vscode.window.showInputBox) return false;
    const entered = await vscode.window.showInputBox({
      prompt: "Enter your LLM API key (stored securely in VS Code SecretStorage, never in workspace files)",
      placeHolder: "sk-or-v1-... or sk-...",
      password: true,
    });
    if (entered === undefined) return false;
    const trimmed = entered.trim();
    if (!trimmed) {
      await clearLlmApiKey();
      return false;
    }
    await secrets.store(SECRET_API_KEY, trimmed);
    hasApiKey = true;
    resetPrefetchCircuit();
    pushNotice({ level: "success", title: "API key saved", detail: "Stored securely in VS Code SecretStorage." });
    await refreshLocalEffortOptions();
    return true;
  }

  async function clearLlmApiKey() {
    await secrets.delete(SECRET_API_KEY);
    hasApiKey = false;
    pushNotice({ level: "info", title: "API key cleared", detail: "Removed stored key from SecretStorage." });
    await refreshLocalEffortOptions();
    return true;
  }

  async function editLlmModel() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const provider = currentLlmProvider();
    const current = String(getTrustedConfig(conf, "llmModel", "") || "");

    if (provider === "vscode-lm" && vscode.window.showQuickPick) {
      const models = await refreshVscodeLmModels();
      if (!models.length) {
        pushNotice({
          level: "warning",
          title: "No VS Code language models detected",
          detail: "Install and sign in to GitHub Copilot (Free or Pro) or another VS Code LM extension.",
        });
        return null;
      }
      const picks = [
        {
          label: "Auto (best available VS Code model)",
          description: current === "" ? "current" : "",
          value: "",
        },
        ...models.map((m) => ({
          label: m.name || m.id,
          description: [m.vendor, m.family].filter(Boolean).join(" · "),
          detail: m.id,
          value: m.id,
        })),
      ];
      const picked = await vscode.window.showQuickPick(picks, {
        placeHolder: "Select a VS Code built-in AI model for HollowGit teaching walkthroughs",
      });
      if (!picked) return null;
      if (typeof conf.update === "function") {
        await conf.update("llmModel", picked.value, true);
      }
      await saveProviderPrefs(provider, { model: picked.value });
      resetPrefetchCircuit();
      syncSidebar();
      return picked.value;
    }

    if (isCliProvider(provider) && vscode.window.showQuickPick) {
      const cliModels = await cliModelLister(provider, { cliPath: currentLlmCliPath() });
      if (Array.isArray(cliModels) && cliModels.length > 0) {
        const spec = getCliProviderSpec(provider);
        const picks = [
          {
            label: `Default (${spec ? spec.binary : provider} configured model)`,
            description: current === "" ? "current" : "",
            value: "",
          },
          ...cliModels.map((m) => ({
            label: m,
            description: m === current ? "current" : "",
            value: m,
          })),
          {
            label: "Enter custom model name…",
            description: "Type any model identifier manually",
            value: "__manual__",
          },
        ];
        const picked = await vscode.window.showQuickPick(picks, {
          placeHolder: `Select a model for ${spec ? spec.label : provider}`,
        });
        if (!picked) return null;
        if (picked.value !== "__manual__") {
          if (typeof conf.update === "function") {
            await conf.update("llmModel", picked.value, true);
          }
          await saveProviderPrefs(provider, { model: picked.value });
          resetPrefetchCircuit();
          syncSidebar();
          return picked.value;
        }
      }
    }

    if (!vscode.window.showInputBox) return null;
    const cliSpec = getCliProviderSpec(provider);
    const entered = await vscode.window.showInputBox({
      prompt: "Enter model name (leave blank to use the selected provider's default model)",
      value: current,
      placeHolder: cliSpec ? cliSpec.modelPlaceholder : "e.g. qwen2.5-coder:7b, google/gemini-2.5-flash, gpt-4o-mini",
    });
    if (entered === undefined) return null;
    const next = entered.trim();
    if (typeof conf.update === "function") {
      await conf.update("llmModel", next, true);
    }
    await saveProviderPrefs(provider, { model: next });
    resetPrefetchCircuit();
    await refreshLocalEffortOptions();
    return next;
  }

  async function editLlmBaseUrl() {
    if (!vscode.window.showInputBox) return null;
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const current = String(getTrustedConfig(conf, "llmBaseUrl", "") || "");
    const entered = await vscode.window.showInputBox({
      prompt: "Enter OpenAI-compatible API base URL (leave blank to use provider default)",
      value: current,
      placeHolder: "e.g. http://127.0.0.1:11434/v1",
      validateInput: (val) => {
        const res = validateHttpEndpointUrl(val, { allowEmpty: true });
        return res.ok ? null : res.error;
      },
    });
    if (entered === undefined) return null;
    const checked = validateHttpEndpointUrl(entered, { allowEmpty: true });
    if (!checked.ok) {
      pushNotice({ level: "error", title: "Invalid Base URL", detail: checked.error });
      return null;
    }
    const next = checked.normalized;
    if (typeof conf.update === "function") {
      await conf.update("llmBaseUrl", next, true);
    }
    resetPrefetchCircuit();
    await refreshLocalEffortOptions();
    return next;
  }

  async function editServerUrl() {
    if (!vscode.window.showInputBox) return null;
    const current = currentServerUrl();
    const entered = await vscode.window.showInputBox({
      prompt: "Enter 'local' for built-in zero-server mode, or a self-hosted HTTP server URL",
      value: current,
      placeHolder: "local or http://127.0.0.1:8787",
      validateInput: (val) => {
        const res = validateHttpEndpointUrl(val, { allowEmpty: true, allowLocalKeyword: true });
        return res.ok ? null : res.error;
      },
    });
    if (entered === undefined) return null;
    const checked = validateHttpEndpointUrl(entered, { allowEmpty: true, allowLocalKeyword: true });
    if (!checked.ok) {
      pushNotice({ level: "error", title: "Invalid Server URL", detail: checked.error });
      return null;
    }
    const next = checked.normalized || "local";
    const conf = vscode.workspace.getConfiguration("hollowgit");
    if (typeof conf.update === "function") {
      await conf.update("serverUrl", next, true);
    }
    resetPrefetchCircuit();
    await checkEnvironment(false);
    syncSidebar();
    return next;
  }

  function maybePrefetchNextWindow(ws, roadmap, anchorTaskId = null) {
    if (!ws || !roadmap || typeof bridge.enrichNext !== "function") return null;
    if (prefetchInFlight) return prefetchInFlight;
    if (actionLocks.has("llmJob") || prefetchTripped || nowFn() < prefetchCooldownUntil) return null;
    const tasks = roadmap.tasks || [];
    if (!tasks.length) return null;

    const llmActive = Boolean(
      (roadmap.teaching_status && roadmap.teaching_status !== "deterministic")
      || (roadmap.session && roadmap.session.llm_stats && roadmap.session.llm_stats.enabled),
    );
    if (!llmActive) return null;

    const anchorId = anchorTaskId || (roadmap.progress && roadmap.progress.active_task_id) || tasks[0].id;
    const startIdx = Math.max(0, tasks.findIndex((t) => t.id === anchorId));
    let aheadEnriched = 0;
    let hasPendingAhead = false;
    for (let i = startIdx; i < tasks.length; i += 1) {
      const t = tasks[i];
      const enriched = typeof t.teaching_enriched === "boolean"
        ? t.teaching_enriched
        : Boolean(t.confidence && Number(t.confidence.teaching) > 0);
      if (enriched) {
        if (!hasPendingAhead) aheadEnriched += 1;
      } else {
        hasPendingAhead = true;
      }
    }
    if (!hasPendingAhead || aheadEnriched >= PREFETCH_THRESHOLD) return null;

    const serverUrl = currentServerUrl();
    const recordPrefetchFailure = (reason, { fatal = false } = {}) => {
      prefetchFailureCount += 1;
      const delayIdx = Math.min(prefetchFailureCount - 1, prefetchBackoffMs.length - 1);
      const delayMs = prefetchBackoffMs[Math.max(0, delayIdx)] || 30_000;
      prefetchCooldownUntil = nowFn() + delayMs;
      if (fatal || prefetchFailureCount >= MAX_PREFETCH_FAILURES) {
        prefetchTripped = true;
        outputChannel.appendLine(`[HollowGit prefetch] auto-prefetch paused (${reason}); use "Retry Missing" to retry manually.`);
      } else {
        outputChannel.appendLine(`[HollowGit prefetch] backoff ${Math.round(delayMs / 1000)}s after failure #${prefetchFailureCount}: ${reason}`);
      }
    };

    const cancelToken = createCancelToken();
    prefetchCancelToken = cancelToken;
    prefetchInFlight = Promise.resolve().then(async () => {
      syncSidebar();
      try {
        const res = await bridge.enrichNext({
          workspace: ws,
          startTaskId: anchorId,
          uploadExcerpts: canShareExcerpts(),
          serverUrl,
          cancelToken,
        });
        if (cancelToken.aborted) return null;
        if (res && res.roadmap) {
          lastRoadmap = res.roadmap;
        }
        const enrichedIds = (res && res.enriched_task_ids) || [];
        const skipped = Boolean(res && res.skipped);
        if (enrichedIds.length > 0 || skipped) {
          resetPrefetchCircuit();
        } else {
          recordPrefetchFailure("no tasks enriched in batch");
        }
        if (currentTaskId && enrichedIds.includes(currentTaskId) && typeof bridge.getTaskDetail === "function") {
          const detailRes = await bridge.getTaskDetail(ws, currentTaskId);
          if (detailRes?.detail?.task?.id === currentTaskId) {
            activeDetail = detailRes.detail;
            ghostController.setTaskTarget(activeDetail);
            if (!isGraduated()) {
              blockTeachingController.setTaskTarget(activeDetail, { editor: vscode.window.activeTextEditor, preserveState: true });
            }
          }
        }
        return res;
      } catch (err) {
        if (cancelToken.aborted) return null;
        const msg = err && err.message ? err.message : String(err);
        const isFatal = /required|401|403|429|NoPermissions|Blocked/i.test(msg);
        recordPrefetchFailure(msg, { fatal: isFatal });
        return null;
      } finally {
        prefetchInFlight = null;
        prefetchCancelToken = null;
        syncSidebar();
      }
    });
    return prefetchInFlight;
  }

  async function setLanguageLlm(language) {
    const lang = (language || "en").trim();
    const conf = vscode.workspace.getConfiguration("hollowgit");
    if (typeof conf.update === "function") {
      await conf.update("languageLlm", lang, true);
    }
    syncSidebar();
    return lang;
  }

  async function handleSmartTab(editor) {
    if (isGraduated()) {
      if (vscode.commands && typeof vscode.commands.executeCommand === "function") {
        await vscode.commands.executeCommand("tab");
      }
      return { action: "nativeTab" };
    }
    return ghostController.handleSmartTab(editor);
  }

  async function jumpToBlock({ taskId = null, startLine = 1, blockIndex = 0 } = {}) {
    const editor = await openTaskFile(taskId || currentTaskId, { pulse: false });
    if (!editor || !editor.document) return null;
    activeBlockIndex = Math.max(0, Number(blockIndex) || 0);
    const targetLine0 = Math.min(
      Math.max(0, (Number(startLine) || 1) - 1),
      Math.max(0, editor.document.lineCount - 1),
    );
    const pos = new vscode.Position(targetLine0, 0);
    if (typeof vscode.Selection === "function") {
      editor.selection = new vscode.Selection(pos, pos);
    } else {
      editor.selection = { active: pos, anchor: pos };
    }
    if (typeof editor.revealRange === "function") {
      editor.revealRange(
        new vscode.Range(pos, pos),
        vscode.TextEditorRevealType ? vscode.TextEditorRevealType.InCenter : 2,
      );
    }
    if (!isGraduated()) {
      blockTeachingController.focusBlock(editor, activeBlockIndex, 420);
    }
    syncSidebar();
    return editor;
  }

  function formatDegradedTeachingDetail(roadmap) {
    const warnings = (roadmap && Array.isArray(roadmap.warnings)) ? roadmap.warnings : [];
    const llmWarnings = warnings.filter(
      (w) => w && ["W_TEACHING_DEGRADED", "W_LLM_FALLBACK"].includes(w.code) && w.message,
    );
    const baseMsg = (llmWarnings.length ? llmWarnings : warnings)
      .map((w) => w && w.message)
      .filter(Boolean)
      .join("; ");
    const roll = roadmap && roadmap.rolling_enrichment ? roadmap.rolling_enrichment : null;
    if (roll && roll.pending_count > 0) {
      const counts = `${roll.enriched_count}/${roll.total_tasks} tasks enriched (${roll.pending_count} remaining)`;
      return baseMsg ? `${counts} — ${baseMsg}` : counts;
    }
    return baseMsg || "Some tasks fell back to deterministic prose. Retry only the missing tasks.";
  }

  async function withTeachingActivity(title, detail, task) {
    const pendingPrefetch = prefetchInFlight;
    if (pendingPrefetch) {
      prefetchCancelToken?.cancel();
      await pendingPrefetch;
    }
    const cancelToken = createCancelToken();
    try {
      return await withSidebarActivity(title, detail, () => task(cancelToken), {
        cancellable: true,
        onCancel: () => cancelToken.cancel(),
      });
    } catch (error) {
      if (error?.code !== "E_CANCELLED") throw error;
      pushNotice({ level: "info", title: "Mentor Guide generation cancelled" });
      return null;
    }
  }

  async function retryMissingTeaching() {
    return runExclusive("llmJob", async () => {
      const ws = workspaceRoot();
      if (!ws || !lastRoadmap) return null;
      resetPrefetchCircuit();
      const llmReady = await checkLlmReady();
      if (!llmReady.ok) {
        settingsOpen = true;
        settingsTab = "ai";
        pushNotice({
          level: "error",
          title: "Mentor Guide requires a model",
          detail: llmReady.reason,
        });
        return null;
      }
      const serverUrl = currentServerUrl();
      const taskFn = (cancelToken) => bridge.enrichNext({
        workspace: ws,
        startTaskId: currentTaskId,
        uploadExcerpts: canShareExcerpts(),
        serverUrl,
        forceRefresh: false,
        cancelToken,
      });
      const res = await withTeachingActivity(
        "Generating missing Mentor Guides",
        "Enriching only tasks that failed or are still pending (keeping completed tasks)...",
        taskFn,
      );
      if (!res) return null;
      if (res.roadmap) {
        lastRoadmap = res.roadmap;
      }
      if (currentTaskId) {
        const detailRes = await bridge.getTaskDetail(ws, currentTaskId);
        activeDetail = detailRes.detail;
        ghostController.setTaskTarget(activeDetail);
        if (!isGraduated()) {
          blockTeachingController.setTaskTarget(activeDetail, { editor: vscode.window.activeTextEditor });
        }
      }
      syncSidebar();
      const enrichedCount = Number(res && res.enriched_count) || 0;
      const roll = lastRoadmap && lastRoadmap.rolling_enrichment ? lastRoadmap.rolling_enrichment : null;
      const stillPending = roll ? Number(roll.pending_count) || 0 : 0;
      if (enrichedCount > 0 && stillPending === 0) {
        pushNotice({
          level: "success",
          title: `Enriched ${enrichedCount} missing task(s)`,
          detail: "All tasks now have Mentor Guides.",
        });
      } else if (enrichedCount > 0) {
        pushNotice({
          level: "info",
          title: `Enriched ${enrichedCount} task(s) (${stillPending} remaining)`,
          action: { label: "Retry Missing Tasks", payload: { type: "retryMissingTeaching" } },
        });
      } else {
        pushNotice({
          level: "warning",
          title: "No additional tasks were enriched",
          detail: formatDegradedTeachingDetail(lastRoadmap),
          action: stillPending > 0
            ? { label: "Retry Missing Tasks", payload: { type: "retryMissingTeaching" } }
            : null,
        });
      }
      return res;
    });
  }

  async function applyLanguageToRepo() {
    return runExclusive("llmJob", async () => {
      const ws = workspaceRoot();
      if (!ws || !lastRoadmap) return null;
      resetPrefetchCircuit();
      const llmReady = await checkLlmReady();
      if (!llmReady.ok) {
        settingsOpen = true;
        settingsTab = "ai";
        pushNotice({
          level: "error",
          title: "Mentor Guide requires a model",
          detail: llmReady.reason,
        });
        return null;
      }
      const languageLlm = currentLanguageLlm();
      const serverUrl = currentServerUrl();
      const uploadExcerpts = canShareExcerpts();
      const taskFn = (cancelToken) => bridge.refreshLanguage({
        workspace: ws,
        languageLlm,
        serverUrl,
        uploadExcerpts,
        forceRefresh: true,
        cancelToken,
      });
      const res = await withTeachingActivity(
        `Updating Mentor Guide language to "${languageLlm}"`,
        "Re-enriching task walkthroughs while keeping your progress...",
        taskFn,
      );
      if (!res) return null;
      lastRoadmap = res.roadmap;
      if (currentTaskId) {
        const detailRes = await bridge.getTaskDetail(ws, currentTaskId);
        activeDetail = detailRes.detail;
        ghostController.setTaskTarget(activeDetail);
        if (!isGraduated()) {
          blockTeachingController.setTaskTarget(activeDetail, { editor: vscode.window.activeTextEditor });
        }
      }
      settingsOpen = false;
      if (lastRoadmap && lastRoadmap.teaching_status !== "enriched") {
        const roll = lastRoadmap.rolling_enrichment || null;
        const hasPending = !roll || Number(roll.pending_count) > 0;
        pushNotice({
          level: "warning",
          title: `Mentor Guide is incomplete (${lastRoadmap.teaching_status || "deterministic"})`,
          detail: formatDegradedTeachingDetail(lastRoadmap),
          action: hasPending
            ? { label: "Retry Missing Tasks", payload: { type: "retryMissingTeaching" } }
            : null,
        });
      } else {
        pushNotice({
          level: "success",
          title: `Mentor Guide language updated to "${languageLlm}"`,
        });
      }
      return lastRoadmap;
    });
  }

  async function checkEnvironment(showNotification = false) {
    const rt = resolveBridgeRuntimeConfig();
    const activeProv = currentLlmProvider();
    const customCliPath = currentLlmCliPath();
    const cliPaths = isCliProvider(activeProv) && customCliPath ? { [activeProv]: customCliPath } : {};
    lastPreflight = await preflightRunner({
      pythonPath: rt.pythonPath,
      projectRoot: rt.projectRoot,
      serverUrl: currentServerUrl(),
      cliPaths,
      probeCliFn: cliProber,
    });
    const ws = workspaceRoot();
    let repoEnvWarning = "";
    if (showNotification && ws && lastRoadmap && typeof bridge.setupEnv === "function") {
      try {
        const envRes = await bridge.setupEnv(ws);
        if (envRes && envRes.roadmap) {
          lastRoadmap = envRes.roadmap;
        } else if (envRes && envRes.repo_env && lastRoadmap && lastRoadmap.session) {
          lastRoadmap = {
            ...lastRoadmap,
            session: { ...lastRoadmap.session, repo_env: envRes.repo_env },
          };
        }
        if (envRes && envRes.repo_env) {
          await syncWorkspaceIsolation(ws, lastRoadmap);
          if (envRes.repo_env.ready === false && envRes.repo_env.warning) {
            repoEnvWarning = envRes.repo_env.warning;
          }
        }
      } catch {
        // Non-fatal: keep core preflight result even if repo env refresh fails.
      }
    }
    if (showNotification) {
      settingsOpen = true;
      settingsTab = "system";
    }
    if (showNotification) {
      if (lastPreflight.ready && !repoEnvWarning) {
        pushNotice({
          level: "success",
          title: "Environment check passed",
          detail: "All required tools are ready.",
        });
      } else if (!lastPreflight.ready) {
        const missing = lastPreflight.checks.filter((c) => c.required && !c.ok).map((c) => c.label).join(", ");
        pushNotice({
          level: "warning",
          title: `Missing required tools: ${missing}`,
          detail: "Review Environment & Isolation below.",
        });
      } else {
        pushNotice({
          level: "warning",
          title: "Repo toolchain needs attention",
          detail: repoEnvWarning,
        });
      }
    } else {
      syncSidebar();
    }
    return lastPreflight;
  }

  async function selectTask(taskId, openFile = false, { preserveVisualState = false, prefetch = true } = {}) {
    const ws = workspaceRoot();
    if (!ws) return null;
    const tid = taskId || currentTaskId;
    if (!tid) return null;
    const prevTaskId = currentTaskId;
    const res = await bridge.getTaskDetail(ws, tid);
    activeDetail = res.detail;
    currentTaskId = activeDetail.task.id;
    if (!preserveVisualState || prevTaskId !== currentTaskId) {
      activeBlockIndex = 0;
    }
    ghostController.setTaskTarget(activeDetail);
    if (!isGraduated()) {
      blockTeachingController.setTaskTarget(activeDetail, {
        editor: vscode.window.activeTextEditor,
        preserveState: preserveVisualState && prevTaskId === currentTaskId,
      });
    }
    syncSidebar();
    if (prefetch && lastRoadmap) {
      maybePrefetchNextWindow(ws, lastRoadmap, currentTaskId);
    }
    if (openFile) {
      await openTaskFile(currentTaskId);
    }
    return activeDetail;
  }

  async function syncWorkspaceIsolation(ws, roadmap) {
    if (!ws || !roadmap) return;
    const repoEnv = roadmap.session ? roadmap.session.repo_env : null;
    const graduated = Boolean(roadmap.progress && roadmap.progress.graduated);
    const res = ensureWorkspaceVscodeSettings(ws, repoEnv, { graduated });
    const pyBin = res.pythonBin || (repoEnv && repoEnv.python_bin);
    const venvPath = (repoEnv && repoEnv.path) || (pyBin ? path.join(ws, ".hollowgit", "venv") : null);
    if (!pyBin || !vscode.extensions || typeof vscode.extensions.getExtension !== "function") {
      return;
    }
    const wsUri = vscode.Uri.file(ws);

    // 1. Modern VS Code Python Environments extension (ms-python.vscode-python-envs)
    const applyPythonEnvs = async () => {
      const envsExt = vscode.extensions.getExtension("ms-python.vscode-python-envs");
      if (!envsExt) return true;
      const envsApi = envsExt.isActive ? envsExt.exports : await envsExt.activate();
      if (
        !envsApi
        || typeof envsApi.resolveEnvironment !== "function"
        || typeof envsApi.setEnvironment !== "function"
      ) {
        return true;
      }
      let resolved = null;
      if (venvPath) {
        resolved = await envsApi.resolveEnvironment(vscode.Uri.file(venvPath));
      }
      if (!resolved) {
        resolved = await envsApi.resolveEnvironment(vscode.Uri.file(pyBin));
      }
      if (resolved) {
        await envsApi.setEnvironment(wsUri, resolved);
        return true;
      }
      return false;
    };
    try {
      const ok = await applyPythonEnvs();
      if (!ok) {
        const retry = setTimeout(() => {
          applyPythonEnvs().catch(() => {});
        }, 1500);
        if (typeof retry.unref === "function") retry.unref();
      }
    } catch {
      // Non-fatal: fall through to legacy ms-python.python API and .vscode/settings.json.
    }

    // 2. Classic VS Code Python extension (ms-python.python)
    try {
      const pyExt = vscode.extensions.getExtension("ms-python.python");
      if (pyExt) {
        const api = pyExt.isActive ? pyExt.exports : await pyExt.activate();
        if (api && api.environments && typeof api.environments.updateActiveEnvironmentPath === "function") {
          await api.environments.updateActiveEnvironmentPath(pyBin, wsUri);
        }
      }
    } catch {
      // Non-fatal: workspace .vscode/settings.json already sets python.defaultInterpreterPath.
    }
  }

  async function ensureAutoIsolatedTerminal() {
    if (autoTerminalOpened || !lastRoadmap) return null;
    const conf = vscode.workspace.getConfiguration("hollowgit");
    if (!conf.get("autoOpenTerminal", true)) return null;
    autoTerminalOpened = true;
    return openIsolatedTerminal({ preserveFocus: true, reuseExisting: true });
  }

  async function refreshRoadmap() {
    const ws = workspaceRoot();
    refreshProjectsCache(ws);
    if (!lastPreflight) {
      await checkEnvironment(false);
    }
    if (!ws) return null;
    try {
      const res = await bridge.getRoadmap(ws);
      lastRoadmap = res.roadmap;
      if (fileCompletion && (fileCompletion.workspace !== ws || !filePassed(lastRoadmap, fileCompletion.path))) {
        clearFileCompletion();
      }
      await syncWorkspaceIsolation(ws, lastRoadmap);
      if (!currentTaskId && lastRoadmap.progress) {
        currentTaskId = lastRoadmap.progress.active_task_id;
      }
      if (currentTaskId) {
        const detailRes = await bridge.getTaskDetail(ws, currentTaskId);
        activeDetail = detailRes.detail;
        if (isGraduated()) {
          ghostController.clear();
          blockTeachingController.clear();
          diagnostics.clear();
        } else {
          ghostController.setTaskTarget(activeDetail);
          blockTeachingController.setTaskTarget(activeDetail, { editor: vscode.window.activeTextEditor });
        }
      }
      syncSidebar();
      await ensureAutoIsolatedTerminal();
      maybePrefetchNextWindow(ws, lastRoadmap, currentTaskId);
      return lastRoadmap;
    } catch {
      syncSidebar();
      return null;
    }
  }

  async function openTaskFile(taskId, { pulse = true } = {}) {
    const ws = workspaceRoot();
    if (!ws) return null;
    const tid = taskId || currentTaskId;
    if (!tid) return null;
    const res = await bridge.getTaskDetail(ws, tid);
    activeDetail = res.detail;
    currentTaskId = activeDetail.task.id;
    activeBlockIndex = 0;
    ghostController.setTaskTarget(activeDetail);
    syncSidebar();

    const relPath = activeDetail.task.target.files[0].path;
    const safePath = safeResolveUnder(ws, relPath);
    if (!safePath.ok) {
      pushNotice({ level: "error", title: "Unsafe task path", detail: safePath.error });
      return null;
    }
    const fullPath = safePath.fullPath;
    fs.mkdirSync(path.dirname(fullPath), { recursive: true });
    if (!fs.existsSync(fullPath)) {
      fs.writeFileSync(fullPath, "", "utf8");
    }
    const uri = vscode.Uri.file(fullPath);
    const doc = await vscode.workspace.openTextDocument(uri);
    const editor = await vscode.window.showTextDocument(doc, {
      viewColumn: vscode.ViewColumn.One,
      preview: false,
    });
    ghostController.refreshDecorations(editor);
    ghostController.scheduleInlineTrigger(editor, 120, { force: true });
    if (!isGraduated()) {
      blockTeachingController.setTaskTarget(activeDetail, { editor, pulse });
    }
    return editor;
  }

  async function switchProjectDir(targetDir) {
    if (!targetDir) return null;
    const ws = workspaceRoot();
    if (ws && pathsEqual(ws, targetDir)) {
      await refreshRoadmap();
      return targetDir;
    }
    if (vscode.commands && vscode.commands.executeCommand) {
      await vscode.commands.executeCommand("vscode.openFolder", vscode.Uri.file(targetDir), {
        forceNewWindow: false,
      });
    }
    return targetDir;
  }

  async function deleteProject(targetDir) {
    const ws = workspaceRoot();
    const check = validateProjectDeletion(ws, targetDir);
    if (!check.ok) {
      pushNotice({ level: "error", title: "Cannot delete project", detail: check.error });
      return { ok: false, error: check.error };
    }
    const choice = await vscode.window.showWarningMessage(
      `Delete practice project "${check.folderName}" permanently?\nPath: ${check.targetDir}\nThis removes the folder and all its files from disk.`,
      { modal: true },
      "Delete Project",
    );
    if (choice !== "Delete Project") {
      return { ok: false, cancelled: true };
    }
    if (check.wasCurrent) {
      lastRoadmap = null;
      activeDetail = null;
      currentTaskId = null;
      activeBlockIndex = 0;
      ghostController.clear();
      blockTeachingController.clear();
      diagnostics.clear();
    }
    const res = deleteProjectDir(ws, check.targetDir);
    if (!res.ok) {
      pushNotice({ level: "error", title: "Failed to delete project", detail: res.error });
      return res;
    }
    if (res.planIdToEvict && typeof bridge.deleteCachedPlan === "function") {
      try {
        await bridge.deleteCachedPlan({
          planId: res.planIdToEvict,
          storageDir: res.storageDir || storageDir,
        });
      } catch (err) {
        outputChannel.appendLine(`[HollowGit deleteProject] cache cleanup skipped: ${err && err.message ? err.message : String(err)}`);
      }
    }
    outputChannel.appendLine(
      `[HollowGit deleteProject] deleted=${res.deletedDir}`
      + `${res.deletedCloneDir ? ` clone=${res.deletedCloneDir}` : ""}`
      + `${res.planIdToEvict ? ` evicted_plan=${res.planIdToEvict}` : ""}`,
    );
    refreshProjectsCache(ws);
    pushNotice({
      level: "success",
      title: `Deleted project "${res.folderName}"`,
      detail: res.wasCurrent ? "Returning to practice folder..." : "Removed from Practice Projects.",
    });
    if (res.wasCurrent && vscode.commands && vscode.commands.executeCommand) {
      await vscode.commands.executeCommand("vscode.openFolder", vscode.Uri.file(res.practiceRoot), {
        forceNewWindow: false,
      });
    }
    return res;
  }

  async function switchProject() {
    const ws = workspaceRoot();
    const projects = refreshProjectsCache(ws);
    if (!projects.length) {
      pushNotice({
        level: "info",
        title: "No practice projects found yet",
        detail: "Use Open Repository to start your first HollowGit session.",
      });
      return null;
    }
    const picked = await vscode.window.showQuickPick(
      projects.map((p) => ({
        label: p.isCurrent ? `$(check) ${p.folderName}` : p.folderName,
        description: `${p.repoLabel} · ${p.passed}/${p.total} tasks`,
        detail: p.dir,
        dir: p.dir,
      })),
      { placeHolder: "Select a HollowGit practice project to open in this VS Code window" },
    );
    if (!picked) return null;
    return switchProjectDir(picked.dir);
  }

  async function openRepo() {
    return runExclusive("openRepo", async () => {
      let ws = workspaceRoot();
      if (!ws) {
        if (vscode.window.showOpenDialog) {
          const picked = await vscode.window.showOpenDialog({
            canSelectFiles: false,
            canSelectFolders: true,
            canSelectMany: false,
            openLabel: "Select HollowGit Practice Folder",
          });
          if (!picked || !picked.length) return null;
          ws = picked[0].fsPath;
        } else {
          pushNotice({
            level: "error",
            title: "No practice folder open",
            detail: "Open a practice folder in VS Code before starting a HollowGit session.",
          });
          return null;
        }
      }
      const env = await checkEnvironment(false);
      if (!env.ready) {
        const missing = env.checks.filter((c) => c.required && !c.ok).map((c) => c.label).join(", ");
        settingsOpen = true;
        settingsTab = "system";
        pushNotice({
          level: "error",
          title: `Missing required tools: ${missing}`,
          detail: "Fix them in Settings -> System first.",
        });
        return null;
      }
      const llmReady = await checkLlmReady();
      if (!llmReady.ok) {
        settingsOpen = true;
        settingsTab = "ai";
        pushNotice({
          level: "error",
          title: "Mentor Guide requires a model",
          detail: llmReady.reason,
        });
        return null;
      }

      const input = await vscode.window.showInputBox({
        prompt: "Enter a public GitHub URL (repo or /tree/<branch>/<subfolder>) or sample:good",
        placeHolder: "https://github.com/owner/repo  or  .../tree/main/subfolder",
        validateInput: (val) => {
          const res = validateSourceInput(val);
          return res.ok ? null : res.error;
        },
      });
      if (!input) return null;
      const checked = validateSourceInput(input);
      if (!checked.ok) {
        pushNotice({ level: "error", title: "Invalid repository URL", detail: checked.error });
        return null;
      }

      const practiceRoot = resolvePracticeRoot(ws);
      const baseName = deriveProjectFolderName(checked);
      const resolved = resolveProjectTarget(practiceRoot, baseName);
      let targetDir = resolved.directDir;

      if (resolved.hasSession) {
        const choice = await vscode.window.showQuickPick(
          [
            {
              label: `Open existing project: ${path.basename(resolved.directDir)}`,
              description: "Resume saved progress without re-cloning",
              action: "resume",
            },
            {
              label: `Create fresh subfolder: ${path.basename(resolved.nextAvailableDir)}`,
              description: "Start a clean practice copy",
              action: "new",
            },
          ],
          { placeHolder: `Subfolder "${path.basename(resolved.directDir)}" already has a HollowGit session` },
        );
        if (!choice) return null;
        if (choice.action === "resume") {
          return switchProjectDir(resolved.directDir);
        }
        targetDir = resolved.nextAvailableDir;
      } else if (resolved.exists) {
        targetDir = resolved.nextAvailableDir;
      }

      const conf = vscode.workspace.getConfiguration("hollowgit");
      const serverUrl = currentServerUrl();
      const uploadExcerpts = canShareExcerpts();
      const languageLlm = currentLanguageLlm();
      resetPrefetchCircuit();
      const folderLabel = path.basename(targetDir);
      const targetExistedBefore = fs.existsSync(targetDir);
      const cancelToken = createCancelToken();

      let res;
      try {
        res = await withSidebarActivity(
          `Preparing ${folderLabel}`,
          `Cloning ${checked.owner && checked.name ? `${checked.owner}/${checked.name}` : folderLabel}...`,
          async (updateSidebarProgress) => {
            let lastNativePct = 0;
            const runInit = (nativeProgress) => bridge.initSession({
              source: checked.canonical,
              workspace: targetDir,
              serverUrl,
              uploadExcerpts,
              languageLlm,
              cancelToken,
              onProgress: (ev) => {
                updateSidebarProgress(ev);
                const pct = typeof ev.percent === "number"
                  ? Math.max(lastNativePct, Math.min(100, Math.round(ev.percent)))
                  : lastNativePct;
                const delta = Math.max(0, pct - lastNativePct);
                lastNativePct = pct;
                const stepPrefix = (ev.step && ev.total_steps) ? `[${ev.step}/${ev.total_steps}] ` : "";
                const msg = `${stepPrefix}${ev.detail || ev.label || "Working..."}`;
                statusBar.text = `$(sync~spin) HollowGit: ${pct}% ${ev.label || "Loading..."}`;
                if (nativeProgress && typeof nativeProgress.report === "function") {
                  nativeProgress.report({ message: msg, increment: delta });
                }
              },
            });

            if (vscode.window && typeof vscode.window.withProgress === "function") {
              const location = (vscode.ProgressLocation && vscode.ProgressLocation.Notification) || 15;
              return vscode.window.withProgress(
                {
                  location,
                  title: `HollowGit: Preparing ${folderLabel}`,
                  cancellable: true,
                },
                (nativeProgress, vsToken) => {
                  if (vsToken && typeof vsToken.onCancellationRequested === "function") {
                    vsToken.onCancellationRequested(() => cancelToken.cancel());
                  }
                  nativeProgress.report({ message: "[1/5] Starting...", increment: 0 });
                  return runInit(nativeProgress);
                },
              );
            }
            return runInit(null);
          },
          {
            stages: OPEN_REPO_STAGES,
            percent: 2,
            cancellable: true,
            onCancel: () => cancelToken.cancel(),
          },
        );
      } catch (err) {
        if (err && err.code === "E_CANCELLED") {
          if (!targetExistedBefore && fs.existsSync(targetDir) && !fs.existsSync(path.join(targetDir, ".hollowgit", "session.json"))) {
            try {
              fs.rmSync(targetDir, { recursive: true, force: true });
            } catch {
              // Non-fatal cleanup error.
            }
          }
          pushNotice({
            level: "info",
            title: `Cancelled opening ${folderLabel}`,
            detail: "Repository setup was cancelled.",
          });
          return null;
        }
        throw err;
      } finally {
        updateStatusBars();
      }

      lastRoadmap = res.roadmap;
      refreshProjectsCache(ws);
      const venvMsg = lastRoadmap.session && lastRoadmap.session.repo_env && lastRoadmap.session.repo_env.ready
        ? ` · isolated venv ready (${lastRoadmap.session.repo_env.creator})`
        : "";
      if (lastRoadmap && lastRoadmap.teaching_status && lastRoadmap.teaching_status !== "enriched") {
        const roll = lastRoadmap.rolling_enrichment || null;
        const hasPending = !roll || Number(roll.pending_count) > 0;
        pushNotice({
          level: "warning",
          title: `Opened ${path.basename(targetDir)} (Mentor Guide is incomplete)`,
          detail: formatDegradedTeachingDetail(lastRoadmap),
          action: hasPending
            ? { label: "Retry Missing Tasks", payload: { type: "retryMissingTeaching" } }
            : null,
        });
      } else {
        pushNotice({
          level: "success",
          title: `Ready: ${path.basename(targetDir)}`,
          detail: `${lastRoadmap.progress.total} tasks${venvMsg}. Opening project folder...`,
        });
      }
      await switchProjectDir(targetDir);
      return { targetDir, roadmap: lastRoadmap };
    });
  }

  async function refreshRepoEnv() {
    return runExclusive("envSetup", async () => {
      const ws = workspaceRoot();
      if (!ws || typeof bridge.setupEnv !== "function") return null;
      const res = await withSidebarActivity(
        "Detecting repo environment",
        "Checking language toolchains & version requirements...",
        () => bridge.setupEnv(ws),
      );
      if (res && res.roadmap) {
        lastRoadmap = res.roadmap;
      }
      await syncWorkspaceIsolation(ws, lastRoadmap);
      syncSidebar();
      pushNotice({
        level: res && res.ok ? "success" : "warning",
        title: res && res.ok ? "Repo environment ready" : "Repo environment needs attention",
        detail: (res && res.repo_env && res.repo_env.warning) || "Language toolchain detection updated.",
      });
      return res;
    });
  }

  async function openIsolatedTerminal({ preserveFocus = false, reuseExisting = false } = {}) {
    const ws = workspaceRoot();
    if (!ws) {
      pushNotice({ level: "error", title: "No learner folder open", detail: "Open a HollowGit learner folder first." });
      return null;
    }
    const existingList = Array.isArray(vscode.window.terminals) ? vscode.window.terminals : [];
    const existing = existingList.find(
      (t) => t && (
        t.name === "HollowGit (Isolated venv)"
        || t.name === "HollowGit (C/C++)"
        || t.name === "HollowGit (Node.js)"
        || t.name === "HollowGit"
      ),
    );
    if (reuseExisting && existing) {
      return existing;
    }
    let repoEnv = lastRoadmap && lastRoadmap.session ? lastRoadmap.session.repo_env : null;
    if (!repoEnv && typeof bridge.setupEnv === "function") {
      try {
        const envRes = await bridge.setupEnv(ws);
        if (envRes.roadmap) lastRoadmap = envRes.roadmap;
        repoEnv = envRes.repo_env || null;
        syncSidebar();
      } catch {
        // Fall back to workspace-only terminal if no session exists yet.
      }
    }
    const venvPath = repoEnv && (repoEnv.kind === "python" || repoEnv.python_bin) ? repoEnv.path : null;
    const env = {};
    if (venvPath) {
      const binDir = fs.existsSync(path.join(venvPath, "Scripts"))
        ? path.join(venvPath, "Scripts")
        : path.join(venvPath, "bin");
      const pathKey = Object.keys(process.env).find((k) => k.toUpperCase() === "PATH") || "PATH";
      env.VIRTUAL_ENV = venvPath;
      env[pathKey] = `${binDir}${path.delimiter}${process.env[pathKey] || ""}`;
    }
    let termName = "HollowGit";
    if (venvPath) {
      termName = "HollowGit (Isolated venv)";
    } else if (repoEnv && repoEnv.kind === "c_cpp") {
      termName = "HollowGit (C/C++)";
    } else if (repoEnv && repoEnv.kind === "js_ts_jsx_tsx") {
      termName = "HollowGit (Node.js)";
    }
    const term = vscode.window.createTerminal({
      name: termName,
      cwd: ws,
      env,
    });
    term.show(preserveFocus);
    return term;
  }

  async function changePythonVersion() {
    return runExclusive("envSetup", async () => {
      const ws = workspaceRoot();
      if (!ws) return null;
      const req = lastRoadmap && lastRoadmap.session && lastRoadmap.session.repo_env
        ? lastRoadmap.session.repo_env.required_python
        : null;
      const picks = [
        { label: "Auto (detect from repo / README)", description: req ? `Detected: ${req}` : "Use repo config or default", value: "auto" },
        { label: "Python 3.13", value: "3.13" },
        { label: "Python 3.12", value: "3.12" },
        { label: "Python 3.11", value: "3.11" },
        { label: "Python 3.10", value: "3.10" },
        { label: "Python 3.9", value: "3.9" },
        { label: "Custom version or specifier...", description: "e.g. 3.10.14 or >=3.9,<3.11", value: "__custom__" },
      ];
      const picked = await vscode.window.showQuickPick(picks, {
        placeHolder: "Select Python version to recreate .hollowgit/venv",
      });
      if (!picked) return null;
      let version = picked.value;
      if (version === "__custom__") {
        const entered = await vscode.window.showInputBox({
          prompt: "Enter Python version or PEP 440 specifier (e.g. 3.10, 3.11.9, >=3.9,<3.11)",
          placeHolder: "3.10",
        });
        if (!entered || !entered.trim()) return null;
        version = entered.trim();
      }
      const execSetup = () => bridge.setupEnv(ws, { pythonVersion: version, recreate: true });
      const res = await withSidebarActivity(
        "Recreating isolated venv",
        `Configuring .hollowgit/venv (${version})...`,
        execSetup,
      );
      if (res.roadmap) lastRoadmap = res.roadmap;
      await syncWorkspaceIsolation(ws, lastRoadmap);
      const actual = res.repo_env && res.repo_env.python_version ? `Python ${res.repo_env.python_version}` : version;
      if (res.ok) {
        pushNotice({ level: "success", title: "Isolated venv recreated", detail: `Active interpreter: ${actual}.` });
      } else {
        pushNotice({
          level: "error",
          title: "Failed to recreate venv",
          detail: res.repo_env && res.repo_env.error ? res.repo_env.error : "unknown error",
        });
      }
      return res;
    });
  }

  async function copyTextToClipboard(text) {
    const clean = String(text || "").trim();
    if (!clean) return false;
    if (vscode.env && vscode.env.clipboard && typeof vscode.env.clipboard.writeText === "function") {
      await vscode.env.clipboard.writeText(clean);
      pushNotice({
        level: "info",
        title: "Copied command to clipboard",
        detail: clean,
        autoHideMs: 3500,
      });
      return true;
    }
    return false;
  }

  async function installRepoDeps(target = null) {
    return runExclusive("installDeps", async () => {
      const ws = workspaceRoot();
      if (!ws) return null;
      if (!vscode.workspace.isTrusted) {
        pushNotice({
          level: "error",
          title: "Workspace trust required",
          detail: "HollowGit refuses to install repository dependencies in an untrusted VS Code workspace.",
        });
        return { ok: false, code: "workspace_trust_required" };
      }
      const primaryKind = lastRoadmap && lastRoadmap.session && lastRoadmap.session.repo_env
        ? lastRoadmap.session.repo_env.kind
        : null;
      const isJsTarget = target === "js_ts_jsx_tsx" || (!target && primaryKind === "js_ts_jsx_tsx");
      const modalPrompt = isJsTarget
        ? `Install Node.js dependencies into this workspace (${ws}/node_modules) with --ignore-scripts?\nLifecycle scripts are disabled and global packages will NOT be modified.`
        : `Install repository dependencies into the isolated virtual environment (${ws}/.hollowgit/venv)?\nYour host/global Python will NOT be modified.`;
      const confirmLabel = isJsTarget ? "Approve & Install in workspace" : "Approve & Install in venv";
      const choice = await vscode.window.showWarningMessage(
        modalPrompt,
        { modal: true },
        confirmLabel,
      );
      if (choice !== confirmLabel) {
        return { ok: false, code: "consent_required" };
      }
      const installOpts = { consent: true, workspaceTrust: true };
      if (target) installOpts.target = target;
      const execInstall = () => bridge.installDeps(ws, installOpts);
      const res = await withSidebarActivity(
        "Installing dependencies",
        isJsTarget ? "Running package installer (--ignore-scripts)..." : "Running installer inside .hollowgit/venv...",
        execInstall,
      );

      if (res.roadmap) lastRoadmap = res.roadmap;
      outputChannel.appendLine(`=== Install Repo Dependencies (${res.code}) ===`);
      if (res.command) outputChannel.appendLine(`Command: ${res.command}`);
      if (res.output_tail) outputChannel.appendLine(res.output_tail);
      outputChannel.show(true);

      if (res.ok) {
        pushNotice({
          level: "success",
          title: "Dependencies installed",
          detail: res.message || (isJsTarget ? "Installed inside workspace node_modules." : "Installed inside .hollowgit/venv."),
        });
      } else {
        pushNotice({
          level: "error",
          title: `Dependency install failed (${res.code})`,
          detail: res.error || "See HollowGit Output panel.",
        });
      }
      return res;
    });
  }

  async function handleActiveEditorChanged(editor) {
    if (!editor || !editor.document) return;
    if (isGraduated()) {
      ghostController.clear();
      blockTeachingController.clear(editor);
      return;
    }
    const ws = workspaceRoot();
    if (!ws) return;
    const rel = ghostController._relPathForDocument(editor.document);
    if (rel && lastRoadmap && lastRoadmap.tasks) {
      const match = lastRoadmap.tasks.find(
        (t) => t.path === rel && ["unlocked", "regressed", "milestone_pending"].includes(t.status),
      );
      if (match && (!activeDetail || activeDetail.task.id !== match.id)) {
        await selectTask(match.id, false);
      }
    }
    ghostController.refreshDecorations(editor);
    ghostController.scheduleInlineTrigger(editor, 120, { force: true });
    blockTeachingController.refresh(editor);
    syncCustomTabContext(editor);
  }

  async function toggleGhostText() {
    const current = ghostController.getMode();
    const next = current === "off" ? "inline" : "off";
    ghostController.setMode(next);
    ghostController.refreshDecorations(vscode.window.activeTextEditor);
    updateStatusBars();
    codeLensProvider.refresh();
    syncCustomTabContext();
    pushNotice({ level: "info", title: `Ghost code: ${next}` });
    return next;
  }

  async function openRelativeFileInEditor(relPath, canOpen = () => true) {
    const ws = workspaceRoot();
    if (!ws || !relPath) return null;
    const safePath = safeResolveUnder(ws, relPath);
    if (!safePath.ok || !fs.existsSync(safePath.fullPath)) return null;
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(safePath.fullPath));
    if (!canOpen() || workspaceRoot() !== ws) return null;
    return vscode.window.showTextDocument(doc, {
      viewColumn: vscode.ViewColumn.One,
      preview: false,
    });
  }

  function clearFileCompletion() {
    fileCompletion?.cancelToken?.cancel();
    fileCompletion = null;
  }

  function filePassed(roadmap, source) {
    const tasks = roadmap?.tasks?.filter((task) => task.path === source);
    return Boolean(tasks?.length && tasks.every((task) => task.status === "passed"));
  }

  async function exploreCompletedFile() {
    const completion = fileCompletion;
    if (!completion || completion.workspace !== workspaceRoot() || completion.cancelToken) return;
    if (!filePassed(lastRoadmap, completion.path)) {
      clearFileCompletion();
      syncSidebar();
      return;
    }

    const cancelToken = createCancelToken();
    completion.cancelToken = cancelToken;
    completion.error = "";
    const stillExploring = () =>
      !cancelToken.aborted && fileCompletion === completion && workspaceRoot() === completion.workspace;
    async function openPlayground() {
      if (completion.reveal && completion.reveal.editor === vscode.window.activeTextEditor) await completion.reveal.finished;
      return stillExploring() ? openRelativeFileInEditor(completion.practicePath, stillExploring) : null;
    }

    syncSidebar();
    try {
      if (completion.practicePath) {
        if (await openPlayground() || !stillExploring()) return;
        completion.practicePath = null;
      }
      if (!canShareExcerpts() || typeof bridge.createPractice !== "function") {
        completion.error = "A playground is unavailable. Check your Mentor Guide and Upload Excerpts settings.";
        return;
      }

      if (prefetchInFlight) await prefetchInFlight;
      if (!stillExploring()) return;
      const result = await bridge.createPractice({
        workspace: completion.workspace, path: completion.path, serverUrl: currentServerUrl(), cancelToken,
      });
      if (!stillExploring()) return;
      if (!result?.path) {
        completion.error = "A playground is unavailable for this file. You can retry or continue.";
        return;
      }

      completion.practicePath = result.path;
      if (activeDetail?.task?.target?.files?.[0]?.path === completion.path) {
        activeDetail = { ...activeDetail, practice_path: result.path };
      }
      await openPlayground();
    } catch (err) {
      if (!cancelToken.aborted && fileCompletion === completion) {
        completion.error = "Mentor Guide could not create a playground. You can retry or continue.";
        outputChannel.appendLine("[HollowGit Mentor Guide] " + (err?.message || String(err)));
      }
    } finally {
      if (fileCompletion === completion) {
        completion.cancelToken = null;
        syncSidebar();
      }
    }
  }

  async function continueAfterFile() {
    const completion = fileCompletion;
    if (!completion || completion.workspace !== workspaceRoot()) return;
    clearFileCompletion();
    syncSidebar();
    if (lastRoadmap?.progress?.complete || lastRoadmap?.progress?.graduated) return;
    await continueRoadmap(completion.taskId, completion.path, lastRoadmap, completion.reveal);
  }

  function celebrateCompletedFile(ws, passedPath) {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    if (getTrustedConfig(conf, "fileCompletionSound", true) === true) {
      void playCompletionSound().catch(() => false).then((played) => {
        if (!played) outputChannel.appendLine("[HollowGit] Could not play file completion sound.");
      });
    }

    const { activeTextEditor, visibleTextEditors = [] } = vscode.window;
    const target = path.join(ws, ...passedPath.split("/"));
    const editor = [activeTextEditor, ...visibleTextEditors].find(
      (candidate) => candidate?.document?.uri && pathsEqual(candidate.document.uri.fsPath, target),
    );
    const finished = fileCompletionReveal.play(editor);
    return finished ? { editor, finished, version: editor.document.version } : null;
  }

  async function advanceAfterTaskPass(passedTaskId, passedPath, roadmap, previousRoadmap) {
    if (!roadmap?.progress) return;
    const ws = workspaceRoot();
    const justCompleted = ws && passedPath && filePassed(roadmap, passedPath)
      && previousRoadmap?.tasks?.some((task) => task.path === passedPath && task.status !== "passed");
    const reveal = justCompleted ? celebrateCompletedFile(ws, passedPath) : null;
    const finished = Boolean(roadmap.progress.complete || roadmap.progress.graduated);

    if (fileCompletion?.workspace === ws && !filePassed(roadmap, fileCompletion.path)) clearFileCompletion();
    if (!justCompleted && fileCompletion?.workspace === ws && fileCompletion.path === passedPath) {
      syncSidebar();
      return;
    }

    if (justCompleted) {
      const detail = await selectTask(passedTaskId, false, { preserveVisualState: true, prefetch: false });
      if (workspaceRoot() !== ws || !filePassed(lastRoadmap, passedPath)) return;
      const canCreate = detail?.practice_eligible && canShareExcerpts() && typeof bridge.createPractice === "function";
      if (detail?.practice_path || canCreate) {
        clearFileCompletion();
        const completion = { workspace: ws, taskId: passedTaskId, path: passedPath, practicePath: detail.practice_path || "", reveal };
        fileCompletion = completion;
        syncSidebar();
        if ((settingsOpen || sidebarProvider.view?.visible !== true) && typeof vscode.window.showInformationMessage === "function") {
          const explore = completion.practicePath ? "Open Playground" : "Create & Explore";
          const next = finished ? "Finish" : "Next File";
          void Promise.resolve(vscode.window.showInformationMessage(passedPath + " is complete.", explore, next))
            .then((choice) => {
              if (fileCompletion !== completion) return;
              if (choice === explore) return exploreCompletedFile();
              if (choice === next) return continueAfterFile();
            })
            .catch((err) => outputChannel.appendLine("[HollowGit Playground] " + String(err)));
        }
        if (!finished) return;
      }
    }

    if (finished) {
      if (!justCompleted) {
        const taskId = roadmap.progress.active_task_id || passedTaskId;
        if (taskId) await selectTask(taskId, false, { preserveVisualState: true, prefetch: false });
      }
      if (roadmap.progress.graduated) {
        ghostController.clear();
        blockTeachingController.clear();
        diagnostics.clear();
        await syncWorkspaceIsolation(ws, roadmap);
      }
      const repoLabel = roadmap.repo ? `${roadmap.repo.owner}/${roadmap.repo.name}` : "repository";
      pushNotice({
        level: "success",
        title: `Completed all ${roadmap.progress.total} tasks!`,
        detail: `${repoLabel} is now in Free-Edit Mode.`,
      });
      return;
    }

    await continueRoadmap(passedTaskId, passedPath, roadmap, reveal);
  }

  async function continueRoadmap(passedTaskId, passedPath, roadmap, reveal = null) {
    const tasks = roadmap?.tasks || [];
    const passedTask = tasks.find((task) => task.id === passedTaskId);
    const passedLabel = passedTask ? `#${passedTask.order} (${passedTask.path})` : (passedPath || "task");
    const nextTask = tasks.find((task) => task.id === roadmap?.progress?.active_task_id);
    if (!nextTask || nextTask.id === passedTaskId) {
      if (currentTaskId) await selectTask(currentTaskId, false);
      else syncSidebar();
      return;
    }

    currentTaskId = nextTask.id;
    maybePrefetchNextWindow(workspaceRoot(), roadmap, nextTask.id);
    const sameFile = Boolean(passedPath && nextTask.path === passedPath);

    if (sameFile) {
      await selectTask(nextTask.id, false);
      const activeEd = vscode.window.activeTextEditor;
      if (activeEd) {
        ghostController.refreshDecorations(activeEd);
        ghostController.scheduleInlineTrigger(activeEd, 120);
      }
      pushNotice({
        level: "success",
        title: `Passed ${passedLabel}`,
        detail: `Continuing in ${nextTask.path} (Task #${nextTask.order}: L${nextTask.start_line}-${nextTask.end_line}).`,
      });
      return;
    }

    if (vscode.workspace.openTextDocument && vscode.window.showTextDocument) {
      if (reveal && reveal.editor === vscode.window.activeTextEditor) {
        // Give the reveal time to finish before replacing the completed file.
        await reveal.finished;
        if (currentTaskId !== nextTask.id) return;
        if (vscode.window.activeTextEditor !== reveal.editor || reveal.editor.document.version !== reveal.version) {
          await selectTask(nextTask.id, false);
          return;
        }
      }
      await openTaskFile(nextTask.id);
      pushNotice({
        level: "success",
        title: `Passed ${passedLabel} → Opened #${nextTask.order}: ${nextTask.path}`,
        action: passedPath
          ? { label: `Back to ${passedPath}`, payload: { type: "openRelativeFile", path: passedPath } }
          : null,
      });
      return;
    }

    await selectTask(nextTask.id, false);
  }

  function getOpenDocLinesForRel(ws, rel) {
    if (!ws || !rel) return null;
    const expected = path.join(ws, ...String(rel).split("/"));
    const active = vscode.window && vscode.window.activeTextEditor;
    let doc = (active && active.document && active.document.uri && pathsEqual(active.document.uri.fsPath, expected))
      ? active.document
      : null;
    if (!doc && vscode.workspace && Array.isArray(vscode.workspace.textDocuments)) {
      doc = vscode.workspace.textDocuments.find(
        (d) => d && d.uri && pathsEqual(d.uri.fsPath, expected),
      ) || null;
    }
    if (!doc) return null;
    const lines = [];
    for (let i = 0; i < doc.lineCount; i += 1) {
      lines.push(doc.lineAt(i).text);
    }
    return lines;
  }

  async function _processDocumentSaved(ws, rel) {
    try {
      const res = await bridge.onSave(ws, rel, null);
      const previousRoadmap = lastRoadmap;
      if (res.roadmap) lastRoadmap = res.roadmap;
      const activeRel = activeDetail
        && activeDetail.task
        && activeDetail.task.target
        && Array.isArray(activeDetail.task.target.files)
        && activeDetail.task.target.files[0]
        ? activeDetail.task.target.files[0].path
        : "";
      const matchesActive = Boolean(activeRel && activeRel === rel);
      diagnostics.updateForFile(
        ws,
        rel,
        res.checks || [],
        matchesActive ? (activeDetail.directives || []) : [],
        {
          docLines: getOpenDocLinesForRel(ws, rel),
          expectedPrefix: matchesActive ? (activeDetail.expected_prefix || "") : "",
        },
      );

      if (res.regressed && res.regressed.length) {
        if (fileCompletion && !filePassed(lastRoadmap, fileCompletion.path)) clearFileCompletion();
        blockTeachingController.setErrorState(
          vscode.window.activeTextEditor,
          res.checks || [],
          activeDetail ? activeDetail.directives : [],
        );
        pushNotice({
          level: "warning",
          title: `Edit regressed ${res.regressed.join(", ")}`,
          detail: `Relocked ${res.relocked.length} dependent task(s).`,
        });
      } else if (res.task_passed) {
        blockTeachingController.triggerPassFlash(vscode.window.activeTextEditor);
        await advanceAfterTaskPass(res.task_id, rel, res.roadmap, previousRoadmap);
        return res;
      } else if (res.milestone_ready) {
        blockTeachingController.triggerPassFlash(vscode.window.activeTextEditor);
        pushNotice({
          level: "success",
          title: `AST checks passed for ${rel}`,
          detail: "Run milestone tests when ready.",
        });
      } else if (Array.isArray(res.checks) && res.checks.some((c) => !c.ok)) {
        blockTeachingController.setErrorState(
          vscode.window.activeTextEditor,
          res.checks || [],
          activeDetail ? activeDetail.directives : [],
        );
      }
      if (currentTaskId) {
        await selectTask(currentTaskId, false, { preserveVisualState: true });
      } else {
        syncSidebar();
      }
      return res;
    } catch {
      return null;
    }
  }

  async function handleDocumentSaved(doc) {
    const ws = workspaceRoot();
    if (!ws || !doc || !doc.uri) return null;
    if (isGraduated()) return { ok: true, graduated: true };
    const fsPath = doc.uri.fsPath;
    const rel = relativePosixIfInside(ws, fsPath);
    if (!rel) return null;
    if (rel.startsWith(".hollowgit/") || rel.startsWith(".vscode/")) return null;

    // Single-flight coalescing per file: prevents overlapping Python on-save processes
    // and concurrent session.json writes when Auto Save or rapid Ctrl+S fires.
    if (saveInFlightByPath.has(rel)) {
      savePendingByPath.set(rel, true);
      return saveInFlightByPath.get(rel);
    }

    const run = (async () => {
      let lastRes = null;
      do {
        savePendingByPath.delete(rel);
        lastRes = await _processDocumentSaved(ws, rel);
      } while (savePendingByPath.get(rel));
      return lastRes;
    })();
    saveInFlightByPath.set(rel, run);
    try {
      return await run;
    } finally {
      saveInFlightByPath.delete(rel);
      savePendingByPath.delete(rel);
    }
  }

  async function runMilestone(taskId) {
    return runExclusive("milestone", async () => {
      const ws = workspaceRoot();
      if (!ws) return null;
      if (!vscode.workspace.isTrusted) {
        pushNotice({
          level: "error",
          title: "Workspace trust required",
          detail: "HollowGit refuses to run milestone tests in an untrusted VS Code workspace.",
        });
        return { ok: false, code: "workspace_trust_required" };
      }
      try {
        const tid = taskId || currentTaskId;
        const detailRes = await bridge.getTaskDetail(ws, tid);
        const detail = detailRes.detail;
        const milestone = detail.milestone;
        if (!milestone) {
          pushNotice({ level: "info", title: "No milestone command", detail: "Selected task has no milestone test command." });
          return { ok: false, code: "no_milestone" };
        }
        const cmds = milestone.commands.map((c) => c.command).join(" && ");
        const choice = await vscode.window.showWarningMessage(
          `Run repository tests in isolated venv inside ${ws}?\nCommand: ${cmds}\n(Not a sandbox; runs in your learner workspace only.)`,
          { modal: true },
          "Approve & Run Tests",
        );
        if (choice !== "Approve & Run Tests") {
          return { ok: false, code: "consent_required" };
        }
        const execTask = () => bridge.runMilestone(ws, tid, { consent: true, workspaceTrust: true });
        const res = await withSidebarActivity(
          `Running milestone ${milestone.id}`,
          cmds,
          execTask,
        );

        const previousRoadmap = lastRoadmap;
        if (res.roadmap) lastRoadmap = res.roadmap;
        if (res.result) {
          outputChannel.appendLine(`=== Milestone ${milestone.id}: ${res.result.command} ===`);
          outputChannel.appendLine(`status=${res.result.code} exit=${res.result.exit_code} duration=${res.result.duration_s}s`);
          if (res.result.output_tail) {
            outputChannel.appendLine(res.result.output_tail);
          }
          outputChannel.show(true);
        }
        if (res.ok) {
          const passedPath = detail.task.target.files[0].path;
          pushNotice({ level: "success", title: `Milestone ${milestone.id} PASSED!` });
          if (res.roadmap) {
            await advanceAfterTaskPass(tid, passedPath, res.roadmap, previousRoadmap);
            return res;
          }
        } else if (res.code === "code_check_failed") {
          const targetPath = detail.task.target.files[0].path;
          pushNotice({
            level: "warning",
            title: "AST checks must pass first",
            detail: `Finish and save ${targetPath} before running milestone tests.`,
          });
        } else {
          pushNotice({
            level: "error",
            title: `Milestone failed (${res.code || "failed"})`,
            detail: res.error || "See HollowGit Output panel.",
          });
        }
        await selectTask(tid, false);
        return res;
      } catch (err) {
        pushNotice({
          level: "error",
          title: "Milestone error",
          detail: err && err.message ? err.message : String(err),
        });
        return { ok: false, code: err.code || "error", error: err.message };
      }
    });
  }

  async function checkCurrentTask() {
    const ws = workspaceRoot();
    const taskId = currentTaskId;
    if (!ws || !taskId) return null;
    const detailRes = await bridge.getTaskDetail(ws, taskId);
    const relPath = detailRes.detail.task.target.files[0].path;
    const res = await bridge.onSave(ws, relPath, taskId);
    const previousRoadmap = lastRoadmap;
    if (res.roadmap) lastRoadmap = res.roadmap;
    diagnostics.updateForFile(
      ws,
      relPath,
      res.checks || [],
      detailRes.detail.directives || [],
      {
        docLines: getOpenDocLinesForRel(ws, relPath),
        expectedPrefix: detailRes.detail.expected_prefix || "",
      },
    );
    if (res.task_passed) {
      blockTeachingController.triggerPassFlash(vscode.window.activeTextEditor);
      await advanceAfterTaskPass(res.task_id || taskId, relPath, res.roadmap, previousRoadmap);
      return res;
    }
    if (Array.isArray(res.checks) && res.checks.some((c) => !c.ok)) {
      blockTeachingController.setErrorState(
        vscode.window.activeTextEditor,
        res.checks || [],
        detailRes.detail.directives || [],
      );
      await selectTask(currentTaskId, false, { preserveVisualState: true });
      return res;
    }
    await selectTask(currentTaskId, false);
    return res;
  }

  async function setSessionMode(mode) {
    const ws = workspaceRoot();
    if (!ws || typeof bridge.setMode !== "function") return null;
    const res = await bridge.setMode(ws, mode);
    if (res.roadmap) lastRoadmap = res.roadmap;
    if (mode === "reset" && lastRoadmap && lastRoadmap.progress) {
      clearFileCompletion();
      currentTaskId = lastRoadmap.progress.active_task_id;
    }
    await syncWorkspaceIsolation(ws, lastRoadmap);
    if (isGraduated()) {
      ghostController.clear();
      blockTeachingController.clear();
      diagnostics.clear();
      syncSidebar();
    } else if (currentTaskId) {
      await selectTask(currentTaskId, false);
    } else {
      syncSidebar();
    }
    if (mode === "strict") {
      pushNotice({ level: "info", title: "Strict AST checks re-enabled", detail: "Guided verification is active again." });
    } else if (mode === "reset") {
      pushNotice({ level: "info", title: "Progress reset", detail: "Ready to practice again!" });
    }
    return res;
  }

  async function resetRepoProgress() {
    const choice = await vscode.window.showWarningMessage(
      "Reset all HollowGit task progress for this repo? Your files on disk will NOT be deleted.",
      { modal: true },
      "Reset Progress",
    );
    if (choice !== "Reset Progress") return null;
    return setSessionMode("reset");
  }

  async function materializeProvisioning() {
    const ws = workspaceRoot();
    if (!ws) return null;
    const res = await bridge.materialize(ws);
    pushNotice({
      level: "success",
      title: `Materialized ${res.written} file(s)`,
      detail: "Non-authorable project files updated in workspace.",
    });
    return res;
  }

  return {
    bridge,
    sidebarProvider,
    ghostController,
    blockTeachingController,
    fileCompletionReveal,
    codeLensProvider,
    diagnostics,
    outputChannel,
    lmProxy,
    statusBar,
    ghostStatusBar,
    pushNotice,
    dismissNotice,
    clearNoticeTimers,
    resetPrefetchCircuit,
    refreshProjectsCache,
    checkEnvironment,
    checkLlmReady,
    refreshRoadmap,
    toggleSettings,
    setSettingsTab,
    syncSidebar,
    setLanguageLlm,
    setLlmProvider,
    setLlmReasoningEffort,
    refreshLocalEffortOptions,
    setLlmApiKey,
    clearLlmApiKey,
    editLlmModel,
    editLlmBaseUrl,
    editLlmCliPath,
    checkCliProvider,
    editServerUrl,
    buildLlmEnv,
    maybePrefetchNextWindow,
    handleSmartTab,
    jumpToBlock,
    setSessionMode,
    resetRepoProgress,
    applyLanguageToRepo,
    retryMissingTeaching,
    openRepo,
    switchProject,
    switchProjectDir,
    deleteProject,
    selectTask,
    openTaskFile,
    openIsolatedTerminal,
    installRepoDeps,
    copyTextToClipboard,
    refreshRepoEnv,
    changePythonVersion,
    toggleGhostText,
    handleActiveEditorChanged,
    handleDocumentSaved,
    runMilestone,
    checkCurrentTask,
    materializeProvisioning,
  };
}

function activate(context) {
  // eslint-disable-next-line global-require
  const vscode = require("vscode");
  const ctrl = createController(vscode, context);
  context.subscriptions.push(
    ctrl.statusBar,
    ctrl.ghostStatusBar,
    ctrl.ghostController,
    ctrl.blockTeachingController,
    ctrl.fileCompletionReveal,
    ctrl.codeLensProvider,
    ctrl.diagnostics,
    ctrl.outputChannel,
    ctrl.lmProxy,
    { dispose: () => { if (ctrl.bridge && typeof ctrl.bridge.dispose === "function") ctrl.bridge.dispose(); } },
    { dispose: () => ctrl.clearNoticeTimers() },
    vscode.window.registerWebviewViewProvider("hollowgit.panel", ctrl.sidebarProvider, {
      webviewOptions: { retainContextWhenHidden: true },
    }),
    vscode.languages.registerInlineCompletionItemProvider({ pattern: "**" }, ctrl.ghostController),
    vscode.languages.registerCodeLensProvider({ pattern: "**" }, ctrl.codeLensProvider),
    vscode.commands.registerCommand("hollowgit.focusPanel", () => vscode.commands.executeCommand("hollowgit.panel.focus")),
    vscode.commands.registerCommand("hollowgit.openRepo", () => ctrl.openRepo()),
    vscode.commands.registerCommand("hollowgit.switchProject", () => ctrl.switchProject()),
    vscode.commands.registerCommand("hollowgit.refreshRoadmap", () => ctrl.refreshRoadmap()),
    vscode.commands.registerCommand("hollowgit.toggleSettings", () => ctrl.toggleSettings()),
    vscode.commands.registerCommand("hollowgit.checkEnvironment", () => ctrl.checkEnvironment(true)),
    vscode.commands.registerCommand("hollowgit.openIsolatedTerminal", () => ctrl.openIsolatedTerminal()),
    vscode.commands.registerCommand("hollowgit.installRepoDeps", () => ctrl.installRepoDeps()),
    vscode.commands.registerCommand("hollowgit.showTask", (tid) => ctrl.selectTask(tid, false)),
    vscode.commands.registerCommand("hollowgit.openTaskFile", (tid) => ctrl.openTaskFile(tid)),
    vscode.commands.registerCommand("hollowgit.toggleGhostText", () => ctrl.toggleGhostText()),
    vscode.commands.registerCommand("hollowgit.checkCurrentTask", () => ctrl.checkCurrentTask()),
    vscode.commands.registerCommand("hollowgit.runMilestone", (tid) => ctrl.runMilestone(tid)),
    vscode.commands.registerCommand("hollowgit.materializeProvisioning", () => ctrl.materializeProvisioning()),
    vscode.commands.registerCommand("hollowgit.smartTab", () => ctrl.handleSmartTab()),
    vscode.workspace.onDidSaveTextDocument((doc) => ctrl.handleDocumentSaved(doc)),
    vscode.window.onDidChangeActiveTextEditor((ed) => ctrl.handleActiveEditorChanged(ed)),
    vscode.window.onDidChangeTextEditorSelection((ev) => {
      ctrl.ghostController.refreshDecorations(ev.textEditor);
      ctrl.ghostController.scheduleInlineTrigger(ev.textEditor, 60, { onlyIfEmptyLine: true });
      ctrl.blockTeachingController.refresh(ev.textEditor);
    }),
    vscode.workspace.onDidChangeTextDocument((ev) => {
      const active = vscode.window.activeTextEditor;
      if (active && active.document === ev.document) {
        ctrl.diagnostics.clearForUri(ev.document.uri);
        ctrl.ghostController.refreshDecorations(active);
        ctrl.ghostController.scheduleInlineTrigger(active, 60, { onlyIfEmptyLine: true });
        ctrl.blockTeachingController.clearErrorOnEdit(active);
      }
    }),
    ...(typeof vscode.workspace.onDidChangeConfiguration === "function"
      ? [vscode.workspace.onDidChangeConfiguration((ev) => {
          if (ev.affectsConfiguration("editor.wordWrap")) {
            ctrl.blockTeachingController.refresh(vscode.window.activeTextEditor);
          }
          if (ev.affectsConfiguration("hollowgit.llmCustomReasoningFormat")) {
            void ctrl.refreshLocalEffortOptions();
          }
          if (ev.affectsConfiguration("hollowgit.fileCompletionSound")
            || ev.affectsConfiguration("hollowgit.llmReasoningEffort")) {
            ctrl.syncSidebar();
          }
        })]
      : []),
  );
  ctrl.refreshRoadmap();
}

function deactivate() {}

module.exports = { activate, deactivate, createController };
