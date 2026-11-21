"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { validateGitHubUrl, validateSourceInput } = require("../src/urlValidator");
const { createController } = require("../src/extension");
const { renderTaskHtml } = require("../src/taskPanel");

function makeMockVscode({ isTrusted = true, modalChoice = "Approve & Run Tests" } = {}) {
  const messages = { info: [], warn: [], error: [] };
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
  return {
    messages,
    EventEmitter,
    TreeItem,
    ThemeIcon,
    TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
    StatusBarAlignment: { Left: 1 },
    ViewColumn: { Beside: 2 },
    workspace: {
      isTrusted,
      workspaceFolders: [{ uri: { fsPath: "/tmp/learner-ws" } }],
      getConfiguration: () => ({ get: (_k, def) => def }),
    },
    window: {
      createStatusBarItem: () => ({ text: "", command: "", show() {} }),
      showInfo: () => {},
      showInformationMessage: (msg) => { messages.info.push(msg); return Promise.resolve(); },
      showWarningMessage: (msg) => { messages.warn.push(msg); return Promise.resolve(modalChoice); },
      showErrorMessage: (msg) => { messages.error.push(msg); return Promise.resolve(); },
      createWebviewPanel: () => ({
        title: "",
        webview: { html: "", onDidReceiveMessage() {} },
        onDidDispose() {},
      }),
    },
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

  const html = renderTaskHtml(sampleDetail);
  assert.ok(html.includes("Milestone m1"));
  assert.ok(html.includes("pyproject.toml"));
});
