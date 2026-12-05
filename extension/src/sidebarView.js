"use strict";

const crypto = require("crypto");
const path = require("path");

function safeJsonForInlineScript(value) {
  return JSON.stringify(value)
    .replaceAll("<", "\\u003c")
    .replaceAll(">", "\\u003e")
    .replaceAll("&", "\\u0026")
    .replaceAll("\u2028", "\\u2028")
    .replaceAll("\u2029", "\\u2029");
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
      languageLlm: "en",
      llmProvider: "vscode-lm",
      llmModel: "",
      llmBaseUrl: "",
      llmCliPath: "",
      llmReasoningEffort: "default",
      llmEffortOptions: [{ value: "default", label: "Provider default" }],
      llmEffortDetail: "",
      cliProviderStatus: null,
      hasApiKey: false,
      serverUrl: "local",
      prefetching: false,
      activity: null,
      notices: [],
      settingsOpen: false,
      settingsTab: "ai",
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
    if (typeof webviewView.onDidDispose === "function") {
      webviewView.onDidDispose(() => {
        if (this.view === webviewView) {
          this.view = null;
        }
      });
    }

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

module.exports = { HollowGitSidebarProvider };
