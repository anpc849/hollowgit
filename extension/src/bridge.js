"use strict";

const { spawn } = require("child_process");
const path = require("path");

class ClientBridge {
  constructor(options = {}) {
    this.pythonPath = options.pythonPath || "python3";
    this.projectRoot = options.projectRoot || path.resolve(__dirname, "..", "..");
    this.storageDir = options.storageDir || "";
    this.getExtraEnv = typeof options.getExtraEnv === "function" ? options.getExtraEnv : null;
  }

  async run(args, { needsLlm = false } = {}) {
    const extraEnv = (needsLlm && this.getExtraEnv) ? await this.getExtraEnv() : {};
    return new Promise((resolve, reject) => {
      const env = { ...process.env, ...(extraEnv || {}) };
      if (this.projectRoot) {
        env.PYTHONPATH = env.PYTHONPATH
          ? `${this.projectRoot}${path.delimiter}${env.PYTHONPATH}`
          : this.projectRoot;
      }
      if (this.storageDir) {
        env.HOLLOWGIT_STORAGE_DIR = this.storageDir;
      }
      const child = spawn(this.pythonPath, ["-m", "hollowgit.client.bridge", ...args], {
        env,
        stdio: ["ignore", "pipe", "pipe"],
      });
      let stdout = "";
      let stderr = "";
      child.stdout.on("data", (chunk) => { stdout += chunk.toString("utf8"); });
      child.stderr.on("data", (chunk) => { stderr += chunk.toString("utf8"); });
      child.on("error", (err) => reject(err));
      child.on("close", (exitCode) => {
        try {
          const parsed = JSON.parse(stdout.trim() || "{}");
          if (exitCode !== 0) {
            const error = new Error(parsed.message || parsed.error || stderr.trim() || `bridge exited with code ${exitCode}`);
            error.code = parsed.error || "E_BRIDGE";
            error.payload = parsed;
            reject(error);
            return;
          }
          resolve(parsed);
        } catch (err) {
          reject(new Error(`Invalid bridge JSON output (${err.message}): ${stderr || stdout}`));
        }
      });
    });
  }

  initSession({ source, workspace, serverUrl = "local", uploadExcerpts = true, languageLlm = "en" }) {
    const args = ["init", "--source", source, "--workspace", workspace, "--server-url", serverUrl || "local"];
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    if (languageLlm) args.push("--language-llm", languageLlm);
    if (!uploadExcerpts) args.push("--no-excerpts");
    return this.run(args, { needsLlm: true });
  }

  refreshLanguage({ workspace, languageLlm, serverUrl, uploadExcerpts = true, forceRefresh = false }) {
    const args = ["refresh-language", "--workspace", workspace, "--language-llm", languageLlm || "en"];
    if (serverUrl !== undefined && serverUrl !== null) args.push("--server-url", serverUrl || "local");
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    if (!uploadExcerpts) args.push("--no-excerpts");
    if (forceRefresh) args.push("--force-refresh");
    return this.run(args, { needsLlm: true });
  }

  enrichNext({ workspace, startTaskId = null, windowSize = 10, serverUrl, forceRefresh = false }) {
    const args = ["enrich-next", "--workspace", workspace, "--window-size", String(windowSize || 10)];
    if (startTaskId) args.push("--start-task-id", startTaskId);
    if (serverUrl !== undefined && serverUrl !== null) args.push("--server-url", serverUrl || "local");
    if (this.storageDir) args.push("--storage-dir", this.storageDir);
    if (forceRefresh) args.push("--force-refresh");
    return this.run(args, { needsLlm: true });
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

  installDeps(workspace, { consent, workspaceTrust, timeout }) {
    const args = ["install-deps", "--workspace", workspace];
    if (consent) args.push("--consent");
    if (workspaceTrust) args.push("--workspace-trust");
    if (timeout !== undefined) args.push("--timeout", String(timeout));
    return this.run(args);
  }

  setMode(workspace, mode) {
    return this.run(["set-mode", "--workspace", workspace, "--mode", mode]);
  }
}

module.exports = { ClientBridge };
