"use strict";

const crypto = require("crypto");
const http = require("http");
const { vscodeEffortLevels } = require("./llmEffort");

const PREFERRED_MODEL_FAMILIES = [
  "gpt-4o",
  "gpt-4.1",
  "gemini-2.5-flash",
  "claude-3.5-sonnet",
  "claude-sonnet",
  "gpt-4o-mini",
];

function estimateTokens(text) {
  return Math.max(1, Math.ceil(String(text || "").length / 4));
}

function pickBestModel(models, requestedModel = "") {
  if (!Array.isArray(models) || !models.length) return null;
  const req = String(requestedModel || "").trim();
  if (req && req.toLowerCase() !== "auto") {
    const reqLower = req.toLowerCase();
    const exact = models.find(
      (m) =>
        String(m.id || "").toLowerCase() === reqLower
        || `${m.vendor || ""}/${m.id || ""}`.toLowerCase() === reqLower
        || String(m.family || "").toLowerCase() === reqLower,
    );
    if (exact) return exact;
    const partial = models.find(
      (m) =>
        String(m.id || "").toLowerCase().includes(reqLower)
        || String(m.family || "").toLowerCase().includes(reqLower)
        || String(m.name || "").toLowerCase().includes(reqLower),
    );
    if (partial) return partial;
  }
  for (const pref of PREFERRED_MODEL_FAMILIES) {
    const hit = models.find(
      (m) =>
        String(m.family || "").toLowerCase() === pref
        || String(m.id || "").toLowerCase().includes(pref),
    );
    if (hit) return hit;
  }
  return models[0];
}

function toLanguageModelMessages(vscode, messages) {
  const factory = vscode && vscode.LanguageModelChatMessage;
  const makeUser = (txt) => (factory && typeof factory.User === "function"
    ? factory.User(txt)
    : { role: "user", content: txt });
  const makeAssistant = (txt) => (factory && typeof factory.Assistant === "function"
    ? factory.Assistant(txt)
    : { role: "assistant", content: txt });

  const systemParts = [];
  const rest = [];
  for (const msg of Array.isArray(messages) ? messages : []) {
    if (!msg || typeof msg !== "object") continue;
    const text = typeof msg.content === "string" ? msg.content : JSON.stringify(msg.content || "");
    if (!text) continue;
    if (msg.role === "system") {
      systemParts.push(text);
    } else {
      rest.push({ role: msg.role, text });
    }
  }

  const out = [];
  const sysPrefix = systemParts.length
    ? `INSTRUCTIONS:\n${systemParts.join("\n\n")}\n\nIMPORTANT: Respond with ONLY a single valid JSON object. No markdown fences, no commentary.\n\nINPUT:\n`
    : "";

  let appliedPrefix = false;
  for (const item of rest) {
    if (item.role === "assistant") {
      out.push(makeAssistant(item.text));
    } else if (!appliedPrefix && sysPrefix) {
      appliedPrefix = true;
      out.push(makeUser(sysPrefix + item.text));
    } else {
      out.push(makeUser(item.text));
    }
  }
  if (!appliedPrefix && sysPrefix) {
    out.push(makeUser(sysPrefix.trim()));
  }
  return out;
}

/**
 * Ephemeral 127.0.0.1 OpenAI-compatible HTTP bridge backed by VS Code's official `vscode.lm` API.
 *
 * Protected by a per-session 256-bit random Bearer token so only HollowGit's child Python
 * bridge process can invoke it. Allows the entire Python rolling pre-gen, JSON repair,
 * sanitisation, and SQLite cache pipeline to work with VS Code Built-in AI (e.g. Copilot)
 * with zero API key setup.
 */
const MAX_CONCURRENT_REQUESTS = 6;
const MAX_OUTPUT_CHARS = 256 * 1024;

class VscodeLmProxy {
  constructor(vscode, outputChannel = null, options = {}) {
    this.vscode = vscode;
    this.outputChannel = outputChannel;
    this.token = crypto.randomBytes(32).toString("hex");
    this.server = null;
    this.port = null;
    this._starting = null;
    this._inFlight = 0;
    this.maxConcurrent = Number(options.maxConcurrent) || MAX_CONCURRENT_REQUESTS;
    this.maxOutputChars = Number(options.maxOutputChars) || MAX_OUTPUT_CHARS;
  }

  isAvailable() {
    return Boolean(this.vscode && this.vscode.lm && typeof this.vscode.lm.selectChatModels === "function");
  }

  async listModels() {
    if (!this.isAvailable()) return [];
    try {
      const models = await this.vscode.lm.selectChatModels();
      return Array.isArray(models) ? models : [];
    } catch (err) {
      this._log(`selectChatModels failed: ${err && err.message ? err.message : String(err)}`);
      return [];
    }
  }

  _log(line) {
    if (this.outputChannel && typeof this.outputChannel.appendLine === "function") {
      this.outputChannel.appendLine(`[HollowGit vscode.lm] ${line}`);
    }
  }

  async ensureStarted() {
    if (this.server && this.port) return this.port;
    if (this._starting) return this._starting;

    this._starting = new Promise((resolve, reject) => {
      const srv = http.createServer((req, res) => {
        this._handleRequest(req, res).catch((err) => {
          this._sendJson(res, 500, {
            error: { message: err && err.message ? err.message : String(err), type: "vscode_lm_error" },
          });
        });
      });
      srv.headersTimeout = 10_000;
      srv.requestTimeout = 15_000; // Only completes receipt of the incoming POST body.
      srv.once("error", (err) => {
        this._starting = null;
        reject(err);
      });
      srv.listen(0, "127.0.0.1", () => {
        const addr = srv.address();
        this.server = srv;
        this.port = addr && typeof addr === "object" ? addr.port : null;
        this._starting = null;
        resolve(this.port);
      });
    });
    return this._starting;
  }

  _sendJson(res, status, payload) {
    if (res.writableEnded || res.destroyed) return;
    const raw = Buffer.from(JSON.stringify(payload), "utf8");
    res.writeHead(status, {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": String(raw.length),
    });
    res.end(raw);
  }

  async _handleRequest(req, res) {
    if (req.method !== "POST" || (req.url !== "/v1/chat/completions" && req.url !== "/chat/completions")) {
      this._sendJson(res, 404, { error: { message: "Not found", type: "invalid_request_error" } });
      return;
    }

    const auth = String(req.headers.authorization || "");
    const expected = `Bearer ${this.token}`;
    const authBuf = Buffer.from(auth, "utf8");
    const expectedBuf = Buffer.from(expected, "utf8");
    if (authBuf.length !== expectedBuf.length || !crypto.timingSafeEqual(authBuf, expectedBuf)) {
      this._sendJson(res, 401, { error: { message: "Unauthorized", type: "authentication_error" } });
      return;
    }

    const chunks = [];
    let totalBytes = 0;
    for await (const chunk of req) {
      totalBytes += chunk.length;
      if (totalBytes > 8 * 1024 * 1024) {
        this._sendJson(res, 413, { error: { message: "Request body too large", type: "invalid_request_error" } });
        return;
      }
      chunks.push(chunk);
    }

    let body;
    try {
      body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    } catch (err) {
      this._sendJson(res, 400, { error: { message: `Invalid JSON: ${err.message}`, type: "invalid_request_error" } });
      return;
    }

    const models = await this.listModels();
    const model = pickBestModel(models, body.model);
    if (!model) {
      this._sendJson(res, 503, {
        error: {
          message: "No VS Code language models available. Sign in to GitHub Copilot (or another VS Code LM provider) and retry.",
          type: "model_unavailable",
        },
      });
      return;
    }

    const lmMessages = toLanguageModelMessages(this.vscode, body.messages);
    if (!lmMessages.length) {
      this._sendJson(res, 400, { error: { message: "messages must be non-empty", type: "invalid_request_error" } });
      return;
    }

    if (this._inFlight >= this.maxConcurrent) {
      this._sendJson(res, 429, { error: { message: "Too many concurrent vscode.lm requests", type: "rate_limit_error" } });
      return;
    }

    const cts = this.vscode && typeof this.vscode.CancellationTokenSource === "function"
      ? new this.vscode.CancellationTokenSource()
      : null;
    let outputCapped = false;
    const onClose = () => {
      if (cts) cts.cancel();
    };
    res.once("close", onClose);
    this._inFlight += 1;
    try {
      const token = cts ? cts.token : undefined;
      if (typeof model.countTokens === "function" && model.maxInputTokens > 0) {
        let inputTokens = 0;
        try {
          for (const message of lmMessages) inputTokens += await model.countTokens(message, token);
        } catch {
          // Some providers can only enforce their context limit at request time.
          inputTokens = 0;
        }
        if (inputTokens > model.maxInputTokens) {
          this._sendJson(res, 413, { error: { message: "Request exceeds the VS Code model input limit", type: "context_length_exceeded" } });
          return;
        }
      }
      const requestOptions = {
        justification: "HollowGit generates structured teaching explanations and walkthroughs for your learning workspace.",
      };
      if (vscodeEffortLevels(model).includes(body.reasoning_effort)) {
        requestOptions.modelOptions = { reasoningEffort: body.reasoning_effort };
      }
      if (res.destroyed) return;
      const chatResponse = await model.sendRequest(lmMessages, requestOptions, token);
      let content = "";
      for await (const fragment of chatResponse.text) {
        content += fragment;
        if (content.length >= this.maxOutputChars) {
          content = content.slice(0, this.maxOutputChars);
          outputCapped = true;
          if (cts) cts.cancel();
          break;
        }
        if (res.destroyed) return;
      }
      if (outputCapped) {
        this._log(`model=${model.id || model.family || "vscode-lm"} output capped at ${this.maxOutputChars} chars`);
      }
      let topKeys = "";
      try {
        const cleaned = content.trim().replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/i, "").trim();
        const parsedPreview = JSON.parse(cleaned);
        if (parsedPreview && typeof parsedPreview === "object" && !Array.isArray(parsedPreview)) {
          topKeys = ` keys=${Object.keys(parsedPreview).join(",")}`;
        }
      } catch {
        topKeys = " keys=non-json";
      }
      this._log(`model=${model.id || model.family || "vscode-lm"} response=${content.length} chars${topKeys}`);
      const promptChars = (body.messages || []).reduce((acc, m) => acc + String(m && m.content ? m.content : "").length, 0);
      this._sendJson(res, 200, {
        id: `vscode-lm-${Date.now()}`,
        object: "chat.completion",
        model: model.id || model.family || "vscode-lm",
        choices: [
          {
            index: 0,
            message: { role: "assistant", content },
            finish_reason: outputCapped ? "length" : "stop",
          },
        ],
        usage: {
          prompt_tokens: Math.max(1, Math.ceil(promptChars / 4)),
          completion_tokens: estimateTokens(content),
        },
      });
    } catch (err) {
      const code = err && err.code ? String(err.code) : "";
      const msg = err && err.message ? err.message : String(err);
      this._log(`sendRequest error (${code || "unknown"}): ${msg}`);
      if (res.destroyed) return;
      const status = code === "NoPermissions" || code === "Blocked" ? 403 : 502;
      this._sendJson(res, status, { error: { message: msg, code, type: "vscode_lm_error" } });
    } finally {
      this._inFlight = Math.max(0, this._inFlight - 1);
      res.off("close", onClose);
      if (cts && typeof cts.dispose === "function") {
        cts.dispose();
      }
    }
  }

  async getBridgeEnv(requestedModel = "") {
    if (!this.isAvailable()) {
      return { ok: false, reason: "VS Code Language Model API (vscode.lm) is unavailable in this editor version." };
    }
    const models = await this.listModels();
    const chosen = pickBestModel(models, requestedModel);
    if (!chosen) {
      return {
        ok: false,
        reason: "No VS Code language models found. Install and sign in to GitHub Copilot (Free or Pro) or another VS Code LM extension.",
      };
    }
    const port = await this.ensureStarted();
    return {
      ok: true,
      model: chosen,
      env: {
        HOLLOWGIT_LLM_PROVIDER: "vscode-lm",
        HOLLOWGIT_LLM_BASE_URL: `http://127.0.0.1:${port}/v1`,
        HOLLOWGIT_LLM_API_KEY: this.token,
        HOLLOWGIT_LLM_MODEL: chosen.id || chosen.family || "vscode-lm",
      },
    };
  }

  dispose() {
    if (this.server) {
      try {
        if (typeof this.server.closeAllConnections === "function") {
          this.server.closeAllConnections();
        }
        this.server.close();
      } catch {
        // Ignore close errors during shutdown.
      }
      this.server = null;
      this.port = null;
    }
  }
}

module.exports = { VscodeLmProxy, pickBestModel, toLanguageModelMessages };
