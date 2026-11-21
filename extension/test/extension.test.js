"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { validateGitHubUrl, validateSourceInput } = require("../src/urlValidator");
const { createController } = require("../src/extension");
const { computeGhostSuggestion } = require("../src/ghostText");
const { renderTaskHtml } = require("../src/taskPanel");

function makeMockVscode({ isTrusted = true, modalChoice = "Approve & Run Tests", ghostTextMode = "inline" } = {}) {
  const messages = { info: [], warn: [], error: [] };
  const configStore = { ghostTextMode, ghostTextLines: 6 };
  const decorations = [];

  class EventEmitter {
    constructor() { this.listeners = []; }
    get event() { return (fn) => this.listeners.push(fn); }
    fire(v) { this.listeners.forEach((fn) => fn(v)); }
  }
  class TreeItem {
    constructor(label, collapsibleState) {
      this.label = label;
      this.collapsibleState = collapsibleState;
    }
  }
  class ThemeIcon {
    constructor(id) { this.id = id; }
  }
  class ThemeColor {
    constructor(id) { this.id = id; }
  }
  class Position {
    constructor(line, character) {
      this.line = line;
      this.character = character;
    }
  }
  class Range {
    constructor(start, end) {
      this.start = start;
      this.end = end;
    }
  }
  class InlineCompletionItem {
    constructor(insertText, range) {
      this.insertText = insertText;
      this.range = range;
    }
  }

  return {
    messages,
    configStore,
    decorations,
    EventEmitter,
    TreeItem,
    ThemeIcon,
    ThemeColor,
    Position,
    Range,
    InlineCompletionItem,
    DecorationRangeBehavior: { ClosedClosed: 1 },
    TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
    StatusBarAlignment: { Left: 1 },
    ViewColumn: { One: 1, Beside: 2 },
    Uri: { file: (fsPath) => ({ fsPath }) },
    workspace: {
      isTrusted,
      workspaceFolders: [{ uri: { fsPath: "/tmp/learner-ws" } }],
      getConfiguration: () => ({
        get: (k, def) => (k in configStore ? configStore[k] : def),
        update: async (k, val) => { configStore[k] = val; },
      }),
    },
    window: {
      activeTextEditor: null,
      createStatusBarItem: () => ({ text: "", command: "", show() {} }),
      createTextEditorDecorationType: (opts) => ({ opts, dispose() {} }),
      showInformationMessage: (msg) => { messages.info.push(msg); return Promise.resolve(); },
      showWarningMessage: (msg) => { messages.warn.push(msg); return Promise.resolve(modalChoice); },
      showErrorMessage: (msg) => { messages.error.push(msg); return Promise.resolve(); },
      createWebviewPanel: () => ({
        title: "",
        webview: { html: "", onDidReceiveMessage() {} },
        onDidDispose() {},
      }),
    },
    commands: {
      executeCommand: async () => {},
    },
  };
}

function makeMockDocument(fsPath, lines) {
  return {
    uri: { fsPath },
    lineCount: lines.length,
    lineAt: (i) => ({ text: lines[i] || "" }),
  };
}

test("URL validator accepts canonical public GitHub URLs and rejects invalid ones", () => {
  assert.equal(validateGitHubUrl("https://github.com/owner/repo").ok, true);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/").ok, true);
  assert.equal(validateGitHubUrl("http://github.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://user:pass@github.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo.git").ok, false);
  assert.equal(validateGitHubUrl("https://gitlab.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/tree/main").ok, false);
  assert.equal(validateSourceInput("sample:good").kind, "sample");
  assert.equal(validateSourceInput("sample:unknown").ok, false);
});

test("computeGhostSuggestion handles empty files, mid-line typing, comments, blank lines, and typos", () => {
  const target = [
    "# type: ignore",
    "# noqa: E501",
    "",
    "",
    "def add(left, right):",
    "    return left + right",
    "",
  ].join("\n");

  // 1. Empty file -> multi-line preview starting from line 1
  const s1 = computeGhostSuggestion([""], 0, 0, target, 4);
  assert.equal(s1.kind, "inline");
  assert.equal(s1.text, "# type: ignore\n# noqa: E501\n\n");

  // 2. Partial typing on line 1 shrinks ghost text smoothly
  const s2 = computeGhostSuggestion(["# type: "], 0, 8, target, 2);
  assert.equal(s2.kind, "inline");
  assert.equal(s2.text, "ignore\n# noqa: E501");

  // 3. Learner adds an extra ordinary comment above -> alignment stays locked on next expected line
  const s3 = computeGhostSuggestion(["# my own note", ""], 1, 0, target, 2);
  assert.equal(s3.kind, "inline");
  assert.equal(s3.text, "# type: ignore\n# noqa: E501");

  // 4. Learner skips one blank line and starts typing `def a` -> locks onto `def add(left, right):`
  const s4 = computeGhostSuggestion(["# type: ignore", "# noqa: E501", "", "def a"], 3, 5, target, 2);
  assert.equal(s4.kind, "inline");
  assert.equal(s4.text, "dd(left, right):\n    return left + right");

  // 5. Typo on current line -> returns hint with target line
  const s5 = computeGhostSuggestion(["# type: ignore", "# noqa: E501", "", "def sub("], 3, 8, target, 2);
  assert.equal(s5.kind, "hint");
  assert.equal(s5.targetLine, "def add(left, right):");
  assert.equal(s5.targetLineNumber, 5);

  // 6. All lines completed -> done
  const s6 = computeGhostSuggestion(
    ["# type: ignore", "# noqa: E501", "", "", "def add(left, right):", "    return left + right"],
    5,
    23,
    target,
    4,
  );
  assert.equal(s6.kind, "done");
});

test("GhostTextController provides inline completions, typo hints, and mode cycling", async () => {
  const vscode = makeMockVscode({ ghostTextMode: "inline" });
  const mockBridge = {
    async getRoadmap() {
      return {
        ok: true,
        roadmap: {
          phases: [{ id: "p0", order: 1, name: "Bootstrap", summary: "Setup" }],
          tasks: [{
            id: "t_1", order: 1, title: "Write pyproject.toml", path: "pyproject.toml",
            start_line: 1, end_line: 2, status: "unlocked", tier: "task",
            phase: { id: "p0", name: "Bootstrap" },
          }],
          provisioning: [],
          progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1" },
        },
      };
    },
    async getTaskDetail() {
      return {
        ok: true,
        detail: {
          task: {
            id: "t_1", order: 1, title: "Write pyproject.toml",
            phase: { id: "p0", name: "Bootstrap" },
            target: { files: [{ path: "pyproject.toml", mode: "create", source_ref: { start_line: 1, end_line: 2 } }] },
            teaching: { goal: "Setup", why_here: "First", history_note: "Commit 1" },
            pass: { tier: "task", checks: [] },
          },
          status: "unlocked",
          target_code: "[project]\nname = \"demo\"\n",
          expected_prefix: "[project]\nname = \"demo\"\n",
          directives: [],
          last_checks: [],
        },
      };
    },
  };

  const ctrl = createController(vscode, null, mockBridge);
  await ctrl.refreshRoadmap();

  const doc = makeMockDocument("/tmp/learner-ws/pyproject.toml", ["[pro"]);
  const items = ctrl.ghostController.provideInlineCompletionItems(doc, new vscode.Position(0, 4));
  assert.equal(items.length, 1);
  assert.equal(items[0].insertText, "ject]\nname = \"demo\"");

  // Cycle inline -> overlay -> off
  assert.equal(await ctrl.toggleGhostText(), "overlay");
  assert.equal(ctrl.ghostController.provideInlineCompletionItems(doc, new vscode.Position(0, 4)).length, 0);

  // Overlay mode renders single-line decoration on editor
  const applied = [];
  const mockEditor = {
    document: doc,
    selection: { active: new vscode.Position(0, 4) },
    setDecorations: (type, ranges) => { applied.push({ type, ranges }); },
  };
  ctrl.ghostController.refreshDecorations(mockEditor);
  const overlayCall = applied.find((c) => c.type === ctrl.ghostController.overlayDecoration);
  assert.equal(overlayCall.ranges[0].renderOptions.after.contentText, "ject]");

  assert.equal(await ctrl.toggleGhostText(), "off");
  assert.equal(await ctrl.toggleGhostText(), "inline");
});

test("Roadmap tree provider, on-save regression warning, and milestone trust/consent gates", async () => {
  const sampleRoadmap = {
    phases: [{ id: "p0", order: 1, name: "Bootstrap", summary: "Setup" }],
    tasks: [
      {
        id: "t_1", order: 1, title: "Write pyproject.toml", path: "pyproject.toml",
        start_line: 1, end_line: 5, status: "unlocked", tier: "milestone",
        phase: { id: "p0", name: "Bootstrap" },
      },
    ],
    provisioning: [],
    progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1" },
  };
  const sampleDetail = {
    task: {
      id: "t_1", order: 1, title: "Write pyproject.toml",
      phase: { id: "p0", name: "Bootstrap" },
      target: { files: [{ path: "pyproject.toml", mode: "create", source_ref: { start_line: 1, end_line: 5 } }] },
      teaching: { goal: "Setup", why_here: "First", history_note: "Commit 1" },
      pass: { tier: "milestone", checks: [] },
    },
    status: "milestone_pending",
    target_code: "[project]\nname = 'x'\n",
    expected_prefix: "[project]\nname = 'x'\n",
    directives: [],
    last_checks: [{ type: "text_match", ok: true, detail: "text equal" }],
    milestone: { id: "m1", commands: [{ kind: "test", command: "python -m unittest" }] },
  };

  let milestoneCalls = 0;
  const mockBridge = {
    async getRoadmap() { return { ok: true, roadmap: sampleRoadmap }; },
    async getTaskDetail() { return { ok: true, detail: sampleDetail }; },
    async onSave() {
      return { ok: false, regressed: ["t_1"], relocked: ["t_2"], roadmap: sampleRoadmap };
    },
    async runMilestone(_ws, _tid, opts) {
      milestoneCalls += 1;
      assert.equal(opts.consent, true);
      assert.equal(opts.workspaceTrust, true);
      return { ok: true, code: "passed", roadmap: sampleRoadmap };
    },
  };

  // 1. Untrusted workspace MUST refuse milestone execution without calling bridge.
  const untrustedVscode = makeMockVscode({ isTrusted: false });
  const untrustedCtrl = createController(untrustedVscode, null, mockBridge);
  const resUntrusted = await untrustedCtrl.runMilestone("t_1");
  assert.equal(resUntrusted.code, "workspace_trust_required");
  assert.equal(milestoneCalls, 0);

  // 2. Trusted workspace but user cancels modal MUST refuse execution.
  const declinedVscode = makeMockVscode({ isTrusted: true, modalChoice: null });
  const declinedCtrl = createController(declinedVscode, null, mockBridge);
  const resDeclined = await declinedCtrl.runMilestone("t_1");
  assert.equal(resDeclined.code, "consent_required");
  assert.equal(milestoneCalls, 0);

  // 3. Trusted + approved executes milestone and tree renders phases & tasks.
  const trustedVscode = makeMockVscode({ isTrusted: true, modalChoice: "Approve & Run Tests" });
  const ctrl = createController(trustedVscode, null, mockBridge);
  await ctrl.refreshRoadmap();
  const roots = ctrl.treeProvider.getChildren();
  assert.equal(roots.length, 1);
  assert.equal(ctrl.treeProvider.getChildren(roots[0]).length, 1);

  await ctrl.handleDocumentSaved({ uri: { fsPath: "/tmp/learner-ws/pyproject.toml" } });
  assert.ok(trustedVscode.messages.warn.some((m) => m.includes("regressed t_1")));

  const resApproved = await ctrl.runMilestone("t_1");
  assert.equal(resApproved.ok, true);
  assert.equal(milestoneCalls, 1);

  const html = renderTaskHtml({
    ...sampleDetail,
    milestone_result: { ok: true, code: "passed", exit_code: 0, duration_s: 0.12, output_tail: "Ran 5 tests OK" },
  });
  assert.ok(html.includes("Milestone m1"));
  assert.ok(html.includes("Open pyproject.toml in Editor"));
  assert.ok(html.includes("Ran 5 tests OK"));

  // 4. code_check_failed shows clear warning message instead of failing silently.
  const preCheckVscode = makeMockVscode({ isTrusted: true, modalChoice: "Approve & Run Tests" });
  const preCheckCtrl = createController(preCheckVscode, null, {
    ...mockBridge,
    async runMilestone() {
      return { ok: false, code: "code_check_failed", error: "Code checks must pass first", roadmap: sampleRoadmap };
    },
  });
  const preRes = await preCheckCtrl.runMilestone("t_1");
  assert.equal(preRes.code, "code_check_failed");
  assert.ok(preCheckVscode.messages.warn.some((m) => m.includes("Finish and save pyproject.toml")));
});
