"use strict";

const crypto = require("crypto");
const path = require("path");

const LLM_LANGUAGES = [
  { code: "en", label: "English (en)" },
  { code: "vi", label: "Tiếng Việt / Vietnamese (vi)" },
  { code: "zh", label: "中文 / Chinese (zh)" },
  { code: "ja", label: "日本語 / Japanese (ja)" },
  { code: "ko", label: "한국어 / Korean (ko)" },
  { code: "es", label: "Español / Spanish (es)" },
  { code: "fr", label: "Français / French (fr)" },
  { code: "de", label: "Deutsch / German (de)" },
  { code: "pt", label: "Português / Portuguese (pt)" },
  { code: "hi", label: "हिन्दी / Hindi (hi)" },
];

const LLM_PROVIDERS = [
  { id: "vscode-lm", label: "VS Code Built-in AI (Copilot / vscode.lm)", defaultModel: "auto (VS Code model)", defaultBaseUrl: "vscode.lm (built-in)", needsKey: false },
  { id: "auto", label: "Auto (API key / env, else offline)", defaultModel: "", defaultBaseUrl: "", needsKey: true },
  { id: "ollama", label: "Ollama (Local, Free)", defaultModel: "qwen2.5-coder:7b", defaultBaseUrl: "http://127.0.0.1:11434/v1", needsKey: false },
  { id: "lmstudio", label: "LM Studio (Local, Free)", defaultModel: "local-model", defaultBaseUrl: "http://127.0.0.1:1234/v1", needsKey: false },
  { id: "openrouter", label: "OpenRouter (BYOK)", defaultModel: "google/gemini-2.5-flash", defaultBaseUrl: "https://openrouter.ai/api/v1", needsKey: true },
  { id: "openai", label: "OpenAI (BYOK)", defaultModel: "gpt-4o-mini", defaultBaseUrl: "https://api.openai.com/v1", needsKey: true },
  { id: "gemini", label: "Google Gemini (BYOK)", defaultModel: "gemini-2.5-flash", defaultBaseUrl: "https://generativelanguage.googleapis.com/v1beta/openai", needsKey: true },
  { id: "custom", label: "Custom OpenAI-Compatible", defaultModel: "gpt-4o-mini", defaultBaseUrl: "", needsKey: false },
  { id: "off", label: "Off (100% Deterministic Offline)", defaultModel: "", defaultBaseUrl: "", needsKey: false },
];

function safeJsonForInlineScript(value) {
  return JSON.stringify(value)
    .replaceAll("<", "\\u003c")
    .replaceAll(">", "\\u003e")
    .replaceAll("&", "\\u0026")
    .replaceAll("\u2028", "\\u2028")
    .replaceAll("\u2029", "\\u2029");
}

function renderSidebarHtml(state = {}) {
  // Renders the real React 19 + Meta Astryx component tree via the built SSR helper bundle.
  // eslint-disable-next-line global-require
  const ssr = require(path.resolve(__dirname, "..", "media", "sidebar-ssr.cjs"));
  return ssr.renderSidebarHtml(state);
}

function renderWebviewShellHtml({ webview, scriptUri, styleUri, initialState }) {
  const nonce = crypto.randomBytes(16).toString("base64");
  const cspSource = webview && webview.cspSource ? webview.cspSource : "'self'";
  const serialized = safeJsonForInlineScript(initialState || {});
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${cspSource} data:; font-src ${cspSource} data:; style-src ${cspSource} 'unsafe-inline'; script-src 'nonce-${nonce}';" />
  <link rel="stylesheet" href="${styleUri}" />
</head>
<body>
  <div id="root"></div>
  <script nonce="${nonce}">window.__HOLLOWGIT_INITIAL_STATE__ = ${serialized};</script>
  <script nonce="${nonce}" src="${scriptUri}"></script>
</body>
</html>`;
}

class HollowGitSidebarProvider {
  constructor(onMessage, options = {}) {
    this.onMessage = onMessage;
    this.extensionUri = options.extensionUri || null;
    this.vscode = options.vscode || null;
    this.view = null;
    this.state = {
      roadmap: null,
      detail: null,
      activeBlockIndex: 0,
      preflight: null,
      projects: [],
      ghostMode: "inline",
      ghostLines: 6,
      ghostTabBehavior: "word",
      blockTeachingMode: "compact",
      autoOpenNextTask: true,
      showTaskNotifications: true,
      languageLlm: "en",
      llmProvider: "vscode-lm",
      llmModel: "",
      llmBaseUrl: "",
      hasApiKey: false,
      serverUrl: "local",
      prefetching: false,
      activity: null,
      notices: [],
      settingsOpen: false,
    };
  }

  _mediaUri(filename) {
    const mediaPath = path.resolve(__dirname, "..", "media", filename);
    if (this.vscode && this.vscode.Uri && typeof this.vscode.Uri.joinPath === "function" && this.extensionUri) {
      return this.vscode.Uri.joinPath(this.extensionUri, "media", filename);
    }
    if (this.vscode && this.vscode.Uri && typeof this.vscode.Uri.file === "function") {
      return this.vscode.Uri.file(mediaPath);
    }
    return { fsPath: mediaPath };
  }

  resolveWebviewView(webviewView) {
    this.view = webviewView;
    const mediaRoot = this.vscode && this.vscode.Uri && typeof this.vscode.Uri.joinPath === "function" && this.extensionUri
      ? this.vscode.Uri.joinPath(this.extensionUri, "media")
      : (this.vscode && this.vscode.Uri ? this.vscode.Uri.file(path.resolve(__dirname, "..", "media")) : undefined);

    webviewView.webview.options = {
      enableScripts: true,
      ...(mediaRoot ? { localResourceRoots: [mediaRoot] } : {}),
    };

    webviewView.webview.onDidReceiveMessage((msg) => {
      if (msg && msg.type === "ready") {
        this.pushState();
        return;
      }
      if (this.onMessage) this.onMessage(msg);
    });

    const scriptUri = typeof webviewView.webview.asWebviewUri === "function"
      ? webviewView.webview.asWebviewUri(this._mediaUri("sidebar.js"))
      : "media/sidebar.js";
    const styleUri = typeof webviewView.webview.asWebviewUri === "function"
      ? webviewView.webview.asWebviewUri(this._mediaUri("sidebar.css"))
      : "media/sidebar.css";

    webviewView.webview.html = renderWebviewShellHtml({
      webview: webviewView.webview,
      scriptUri: String(scriptUri),
      styleUri: String(styleUri),
      initialState: this.state,
    });
  }

  pushState() {
    if (!this.view || !this.view.webview || typeof this.view.webview.postMessage !== "function") {
      return;
    }
    this.view.webview.postMessage({ type: "state", state: this.state });
  }

  update(patch) {
    this.state = { ...this.state, ...patch };
    this.pushState();
  }
}

module.exports = {
  HollowGitSidebarProvider,
  LLM_LANGUAGES,
  LLM_PROVIDERS,
  renderSidebarHtml,
  renderWebviewShellHtml,
};
