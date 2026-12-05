"use strict";

const { execFile, spawn } = require("child_process");
const path = require("path");
const { defaultPythonBinary } = require("./pathUtils");

const MAX_STDOUT_BYTES = 32 * 1024 * 1024; // 32 MB
const MAX_STDERR_BYTES = 4 * 1024 * 1024;  // 4 MB
const PROGRESS_PREFIX = "HOLLOWGIT_PROGRESS:";
const LOG_PREFIX = "HOLLOWGIT_LOG:";

function parseProgressLine(line) {
  if (typeof line !== "string" || !line.startsWith(PROGRESS_PREFIX)) {
    return null;
  }
  const raw = line.slice(PROGRESS_PREFIX.length).trim();
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function defaultTimeoutForCommand(cmd) {
  if (["init", "enrich-next", "refresh-language", "create-practice"].includes(cmd)) return null;
  if (cmd === "install-deps" || cmd === "setup-env") return 600_000;
  if (cmd === "run-milestone") return 720_000;
  return 45_000;
}

class ClientBridge {
  constructor(options = {}) {
    this.pythonPath = options.pythonPath || defaultPythonBinary();
    this.projectRoot = options.projectRoot || path.resolve(__dirname, "..", "..");
    this.storageDir = options.storageDir || "";
    this.getExtraEnv = typeof options.getExtraEnv === "function" ? options.getExtraEnv : null;
    this.getConfig = typeof options.getConfig === "function" ? options.getConfig : null;
    this.onLog = typeof options.onLog === "function" ? options.onLog : null;
    this._activeChildren = new Set();
  }

  _resolveRuntimeConfig() {
    const dyn = this.getConfig ? (this.getConfig() || {}) : {};
    const pythonPath = dyn.pythonPath || this.pythonPath || defaultPythonBinary();
    const projectRoot = dyn.projectRoot !== undefined ? dyn.projectRoot : this.projectRoot;
    return { pythonPath, projectRoot };
  }

  async run(args, { needsLlm = false, timeoutMs = null, onProgress = null, cancelToken = null } = {}) {
    if (cancelToken && cancelToken.aborted) {
      const err = new Error("Repository setup cancelled.");
      err.code = "E_CANCELLED";
      throw err;
    }
    const extraEnv = (needsLlm && this.getExtraEnv) ? await this.getExtraEnv() : {};
    if (cancelToken && cancelToken.aborted) {
      const err = new Error("Repository setup cancelled.");
      err.code = "E_CANCELLED";
      throw err;
    }
    const { pythonPath, projectRoot } = this._resolveRuntimeConfig();
    const cmdName = Array.isArray(args) && args.length ? String(args[0]) : "";
    const effectiveTimeout = typeof timeoutMs === "number" && timeoutMs > 0
      ? timeoutMs
      : defaultTimeoutForCommand(cmdName);

    return new Promise((resolve, reject) => {
      const env = {
        ...process.env,
        PYTHONUTF8: "1",
        PYTHONIOENCODING: "utf-8",
      };
      if (needsLlm) {
        // Prevent stale shell HOLLOWGIT_LLM_* vars from leaking across provider switches.
        delete env.HOLLOWGIT_LLM_PROVIDER;
        delete env.HOLLOWGIT_LLM_MODEL;
        delete env.HOLLOWGIT_LLM_BASE_URL;
        delete env.HOLLOWGIT_LLM_API_KEY;
        delete env.HOLLOWGIT_LLM_CLI_PATH;
        delete env.HOLLOWGIT_LLM_REASONING_EFFORT;
        delete env.HOLLOWGIT_LLM_CUSTOM_REASONING_FORMAT;
      }
      Object.assign(env, extraEnv || {});
      if (projectRoot) {
        env.PYTHONPATH = env.PYTHONPATH
          ? `${projectRoot}${path.delimiter}${env.PYTHONPATH}`
          : projectRoot;
      }
      if (this.storageDir) {
        env.HOLLOWGIT_STORAGE_DIR = this.storageDir;
      }
      const child = spawn(pythonPath, ["-m", "hollowgit.client.bridge", ...args], {
        env,
        stdio: ["ignore", "pipe", "pipe"],
      });
      this._activeChildren.add(child);

      let stdout = "";
      let stderr = "";
      let stderrLineBuf = "";
      let settled = false;
      let cancelled = false;
      let timer = null;
      let cancelGraceTimer = null;
      let cancelHandler = null;

      const finish = (fn, value) => {
        if (settled) return;
        settled = true;
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
        if (cancelGraceTimer) {
          clearTimeout(cancelGraceTimer);
          cancelGraceTimer = null;
        }
        if (cancelHandler && cancelToken && typeof cancelToken.offCancel === "function") {
          try {
            cancelToken.offCancel(cancelHandler);
          } catch {
            // Ignore cancel cleanup errors.
          }
        }
        this._activeChildren.delete(child);
        fn(value);
      };

      const handleStderrLine = (rawLine) => {
        const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
        if (line.startsWith(LOG_PREFIX)) {
          if (this.onLog) {
            try {
              this.onLog(line.slice(LOG_PREFIX.length));
            } catch {
              // Ignore log callback failures.
            }
          }
          return;
        }
        const progress = parseProgressLine(line);
        if (progress) {
          if (typeof onProgress === "function") {
            try {
              onProgress(progress);
            } catch {
              // Progress callback failures must never abort the bridge call.
            }
          }
          return;
        }
        if (stderr.length < MAX_STDERR_BYTES) {
          stderr += (stderr ? "\n" : "") + line;
        }
      };

      if (cancelToken && typeof cancelToken.onCancel === "function") {
        cancelHandler = () => {
          if (cancelled) return;
          cancelled = true;
          if (process.platform === "win32" && child.pid) {
            // Windows does not deliver SIGTERM to Python. Stop its CLI descendants too.
            execFile("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true }, (error) => {
              if (error && !settled) child.kill();
            });
          } else {
            try {
              child.kill("SIGTERM");
            } catch {
              // The child may already have exited.
            }
          }
          // Give the Python bridge a short grace window to run SIGTERM cleanup (kill sub-CLIs,
          // remove /tmp dirs and newly cloned repos) before force-killing and rejecting.
          cancelGraceTimer = setTimeout(() => {
            try {
              child.kill("SIGKILL");
            } catch {
              try {
                child.kill();
              } catch {
                // Ignore kill errors on exited child.
              }
            }
            const err = new Error("Repository setup cancelled.");
            err.code = "E_CANCELLED";
            finish(reject, err);
          }, 1500);
          if (typeof cancelGraceTimer.unref === "function") cancelGraceTimer.unref();
        };
        cancelToken.onCancel(cancelHandler);
      }

      if (effectiveTimeout > 0) {
        timer = setTimeout(() => {
          try {
            child.kill();
          } catch {
            // Ignore kill errors on exited child.
          }
          const err = new Error(`HollowGit bridge command "${cmdName || "unknown"}" timed out after ${Math.round(effectiveTimeout / 1000)}s`);
          err.code = "E_TIMEOUT";
          finish(reject, err);
        }, effectiveTimeout);
        if (typeof timer.unref === "function") timer.unref();
      }

      child.stdout.on("data", (chunk) => {
        if (stdout.length < MAX_STDOUT_BYTES) {
          stdout += chunk.toString("utf8");
        }
      });
      child.stderr.on("data", (chunk) => {
        stderrLineBuf += chunk.toString("utf8");
        let idx = stderrLineBuf.indexOf("\n");
        while (idx !== -1) {
          const line = stderrLineBuf.slice(0, idx);
          stderrLineBuf = stderrLineBuf.slice(idx + 1);
          handleStderrLine(line);
          idx = stderrLineBuf.indexOf("\n");
        }
      });
      child.on("error", (err) => finish(reject, err));
      child.on("close", (exitCode) => {
        if (cancelled) {
          const err = new Error("Repository setup cancelled.");
          err.code = "E_CANCELLED";
          finish(reject, err);
          return;
        }
        if (stderrLineBuf) {
          handleStderrLine(stderrLineBuf);
          stderrLineBuf = "";
        }
        try {
          const parsed = JSON.parse(stdout.trim() || "{}");
          if (exitCode !== 0) {
            const error = new Error(parsed.message || parsed.error || stderr.trim() || `bridge exited with code ${exitCode}`);
            error.code = parsed.error || "E_BRIDGE";
            error.payload = parsed;
            finish(reject, error);
            return;
          }
          finish(resolve, parsed);
        } catch (err) {
          finish(reject, new Error(`Invalid bridge JSON output (${err.message}): ${stderr || stdout}`));
        }
      });
    });
  }

  dispose() {
    for (const child of this._activeChildren) {
      try {
        child.kill();
      } catch {
        // Ignore errors when cleaning up child processes.
      }
    }
    this._activeChildren.clear();
  }

  initSession({ source, workspace, serverUrl = "local", uploadExcerpts = true, languageLlm = "en", onProgress = null, cancelToken = null }) {
    const args = ["init", "--source", source, "--workspace", workspace, "--server-url", serverUrl || "local"];
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    if (languageLlm) args.push("--language-llm", languageLlm);
    if (!uploadExcerpts) args.push("--no-excerpts");
    return this.run(args, { needsLlm: !/^https?:/i.test(serverUrl), onProgress, cancelToken });
  }

  refreshLanguage({ workspace, languageLlm, serverUrl, uploadExcerpts = true, forceRefresh = false, cancelToken = null }) {
    const args = ["refresh-language", "--workspace", workspace, "--language-llm", languageLlm || "en"];
    if (serverUrl !== undefined && serverUrl !== null) args.push("--server-url", serverUrl || "local");
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    if (!uploadExcerpts) args.push("--no-excerpts");
    if (forceRefresh) args.push("--force-refresh");
    return this.run(args, { needsLlm: !/^https?:/i.test(serverUrl || ""), cancelToken });
  }

  enrichNext({ workspace, startTaskId = null, windowSize = null, serverUrl, uploadExcerpts = true, forceRefresh = false, cancelToken = null }) {
    const args = ["enrich-next", "--workspace", workspace];
    if (windowSize !== null) args.push("--window-size", String(windowSize));
    if (startTaskId) args.push("--start-task-id", startTaskId);
    if (serverUrl !== undefined && serverUrl !== null) args.push("--server-url", serverUrl || "local");
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    args.push(uploadExcerpts ? "--include-excerpts" : "--no-excerpts");
    if (forceRefresh) args.push("--force-refresh");
    return this.run(args, { needsLlm: !/^https?:/i.test(serverUrl || ""), cancelToken });
  }

  createPractice({ workspace, path: source, serverUrl, cancelToken = null }) {
    const args = ["create-practice", "--workspace", workspace, "--path", source, "--server-url", serverUrl];
    return this.run(args, { needsLlm: !/^https?:/i.test(serverUrl), cancelToken });
  }

  localEffortOptions() {
    return this.run(["local-effort-options"], { needsLlm: true, timeoutMs: 5000 });
  }

  getRoadmap(workspace) {
    return this.run(["roadmap", "--workspace", workspace]);
  }

  getTaskDetail(workspace, taskId) {
    const args = ["task-detail", "--workspace", workspace];
    if (taskId) args.push("--task-id", taskId);
    return this.run(args);
  }

  onSave(workspace, relPath, taskId) {
    const args = ["on-save", "--workspace", workspace, "--path", relPath];
    if (taskId) args.push("--task-id", taskId);
    return this.run(args);
  }

  materialize(workspace) {
    return this.run(["materialize", "--workspace", workspace]);
  }

  runMilestone(workspace, taskId, { consent, workspaceTrust, timeout }) {
    const args = ["run-milestone", "--workspace", workspace, "--task-id", taskId];
    if (consent) args.push("--consent");
    if (workspaceTrust) args.push("--workspace-trust");
    if (timeout !== undefined) args.push("--timeout", String(timeout));
    return this.run(args);
  }

  setupEnv(workspace, { pythonVersion, recreate = false } = {}) {
    const args = ["setup-env", "--workspace", workspace];
    if (pythonVersion) args.push("--python-version", pythonVersion);
    if (recreate) args.push("--recreate");
    return this.run(args);
  }

  installDeps(workspace, { consent, workspaceTrust, timeout, target } = {}) {
    const args = ["install-deps", "--workspace", workspace];
    if (consent) args.push("--consent");
    if (workspaceTrust) args.push("--workspace-trust");
    if (timeout !== undefined) args.push("--timeout", String(timeout));
    if (target) args.push("--target", String(target));
    return this.run(args);
  }

  setMode(workspace, mode) {
    return this.run(["set-mode", "--workspace", workspace, "--mode", mode]);
  }

  deleteCachedPlan({ planId, storageDir } = {}) {
    if (!planId) return Promise.resolve({ ok: true, deleted: 0 });
    const args = ["delete-cached-plan", "--plan-id", String(planId)];
    const effectiveStorage = storageDir || this.storageDir;
    if (effectiveStorage) args.push("--storage-dir", String(effectiveStorage));
    return this.run(args);
  }
}

module.exports = { ClientBridge, PROGRESS_PREFIX, LOG_PREFIX, parseProgressLine };
