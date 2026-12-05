"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const { validateGitHubUrl, validateSourceInput } = require("../src/urlValidator");
const { parseProgressLine, PROGRESS_PREFIX } = require("../src/bridge");
const { createController } = require("../src/extension");
const {
  computeGhostSuggestion,
  computeSmartTabAction,
  findLineMismatches,
  formatCompactHint,
  GhostTextController,
} = require("../src/ghostText");
const {
  BlockTeachingController,
  extractTeachingBlocks,
  resolveActiveBlock,
  formatInlinePill,
} = require("../src/blockTeaching");
const { computeLineCharDiff, formatCharDiffBadge } = require("../src/charDiff");
const { HollowGitDiagnostics, parseErrorLine } = require("../src/editorUX");
const {
  deriveProjectFolderName,
  discoverProjects,
  resolvePracticeRoot,
  resolveProjectTarget,
  validateProjectDeletion,
} = require("../src/projects");
const { LLM_LANGUAGES, LLM_PROVIDERS, renderSidebarHtml } = require("../media/sidebar-ssr.cjs");
const { isLocalServerUrl, probeServer } = require("../src/preflight");
const { VscodeLmProxy, pickBestModel } = require("../src/vscodeLmBridge");
const { ensureWorkspaceVscodeSettings } = require("../src/workspaceSettings");

function makeMockVscode({ isTrusted = true, modalChoice = "Approve & Run Tests", ghostTextMode = "inline" } = {}) {
  const messages = { info: [], warn: [], error: [] };
  const configStore = { ghostTextMode, ghostTextLines: 6, fileCompletionSound: false };
  const terminals = [];
  const diagnosticsMap = new Map();

  class EventEmitter {
    constructor() { this.listeners = []; }
    get event() { return (fn) => this.listeners.push(fn); }
    fire(v) { this.listeners.forEach((fn) => fn(v)); }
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
  class CodeLens {
    constructor(range, command) {
      this.range = range;
      this.command = command;
    }
  }
  class Diagnostic {
    constructor(range, message, severity) {
      this.range = range;
      this.message = message;
      this.severity = severity;
    }
  }

  return {
    messages,
    configStore,
    terminals,
    diagnosticsMap,
    EventEmitter,
    ThemeColor,
    Position,
    Range,
    InlineCompletionItem,
    CodeLens,
    Diagnostic,
    DiagnosticSeverity: { Error: 0, Warning: 1 },
    DecorationRangeBehavior: { ClosedClosed: 1 },
    StatusBarAlignment: { Left: 1 },
    ViewColumn: { One: 1, Beside: 2 },
    Uri: { file: (fsPath) => ({ fsPath }) },
    languages: {
      createDiagnosticCollection: () => ({
        set: (uri, list) => diagnosticsMap.set(uri.fsPath, list),
        delete: (uri) => diagnosticsMap.delete(uri.fsPath),
        clear: () => diagnosticsMap.clear(),
        dispose: () => {},
      }),
    },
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
      terminals,
      createStatusBarItem: () => ({ text: "", command: "", show() {} }),
      createOutputChannel: () => ({ appendLine() {}, show() {}, dispose() {} }),
      createTerminal: (opts) => {
        const term = {
          ...opts,
          shown: false,
          preserveFocus: null,
          show(preserveFocus = false) {
            this.shown = true;
            this.preserveFocus = preserveFocus;
          },
        };
        terminals.push(term);
        return term;
      },
      createTextEditorDecorationType: (opts) => ({ opts, dispose() {} }),
      showInformationMessage: (msg) => { messages.info.push(msg); return Promise.resolve(); },
      showWarningMessage: (msg) => { messages.warn.push(msg); return Promise.resolve(modalChoice); },
      showErrorMessage: (msg) => { messages.error.push(msg); return Promise.resolve(); },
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

const readyPreflight = async () => ({
  ready: true,
  missingCount: 0,
  checks: [
    { id: "git", label: "Git", required: true, ok: true, detail: "git 2.43" },
    { id: "python", label: "Python", required: true, ok: true, detail: "Python 3.12" },
    { id: "venv", label: "venv", required: true, ok: true, detail: "venv available" },
    { id: "server", label: "Server", required: true, ok: true, detail: "reachable" },
  ],
});

test("URL validator accepts canonical public GitHub URLs (including /tree/<branch>/<subpath>) and rejects invalid ones", () => {
  assert.equal(validateGitHubUrl("https://github.com/owner/repo").ok, true);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/").ok, true);
  const branchRes = validateGitHubUrl("https://github.com/owner/repo/tree/main");
  assert.equal(branchRes.ok, true);
  assert.equal(branchRes.ref, "main");
  assert.equal(branchRes.subpath, null);
  const subRes = validateGitHubUrl("https://github.com/ndleah/python-mini-project/tree/main/Dice_Rolling_Stimulator");
  assert.equal(subRes.ok, true);
  assert.equal(subRes.owner, "ndleah");
  assert.equal(subRes.repo, "python-mini-project");
  assert.equal(subRes.ref, "main");
  assert.equal(subRes.subpath, "Dice_Rolling_Stimulator");
  assert.equal(subRes.canonical, "https://github.com/ndleah/python-mini-project/tree/main/Dice_Rolling_Stimulator");
  assert.equal(deriveProjectFolderName(validateSourceInput("https://github.com/ndleah/python-mini-project/tree/main/Dice_Rolling_Stimulator")), "Dice_Rolling_Stimulator");

  assert.equal(validateGitHubUrl("http://github.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://user:pass@github.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo.git").ok, false);
  assert.equal(validateGitHubUrl("https://gitlab.com/owner/repo").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/tree").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/blob/main/app.py").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/issues").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/owner/repo/tree/main/..").ok, false);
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

  const s1 = computeGhostSuggestion([""], 0, 0, target, 4);
  assert.equal(s1.kind, "inline");
  assert.equal(s1.text, "# type: ignore\n# noqa: E501\n\n");

  const s2 = computeGhostSuggestion(["# type: "], 0, 8, target, 2);
  assert.equal(s2.kind, "inline");
  assert.equal(s2.text, "ignore\n# noqa: E501");

  const s3 = computeGhostSuggestion(["# my own note", ""], 1, 0, target, 2);
  assert.equal(s3.kind, "inline");
  assert.equal(s3.text, "# type: ignore\n# noqa: E501");

  const s4 = computeGhostSuggestion(["# type: ignore", "# noqa: E501", "", "def a"], 3, 5, target, 2);
  assert.equal(s4.kind, "inline");
  assert.equal(s4.text, "dd(left, right):\n    return left + right");

  const s5 = computeGhostSuggestion(["# type: ignore", "# noqa: E501", "", "def sub("], 3, 8, target, 2);
  assert.equal(s5.kind, "hint");
  assert.equal(s5.targetLine, "def add(left, right):");
  assert.equal(s5.targetLineNumber, 5);
  assert.equal(parseErrorLine("AST differs (first difference at line 5)"), 4);

  // Auto-closed quotes, parens, and nested delimiters still trigger inline ghost text
  // with replaceEndCol covering the auto-closed trailer so Tab never duplicates quotes/parens!
  const urlTarget = 'ENDPOINT = "https://search.parallel.ai/mcp"\nTIMEOUT = 30\n';
  const sQuote = computeGhostSuggestion(['ENDPOINT = "https://sear"'], 0, 24, urlTarget, 2);
  assert.equal(sQuote.kind, "inline");
  assert.equal(sQuote.text, 'ch.parallel.ai/mcp"\nTIMEOUT = 30');
  assert.equal(sQuote.replaceEndCol, 25);

  const callTarget = 'def _decode(response, request_id):\n    pass\n';
  const sParen = computeGhostSuggestion(['def _decode(response, )'], 0, 22, callTarget, 1);
  assert.equal(sParen.kind, "inline");
  assert.equal(sParen.text, 'request_id):');
  assert.equal(sParen.replaceEndCol, 23);

  // Blank line with spaces vs empty target line never emits an empty "↳ L..." hint
  const sBlank = computeGhostSuggestion(["# type: ignore", "# noqa: E501", "    "], 2, 4, target, 2);
  assert.notEqual(sBlank.kind, "hint");

  // Mid-word cursor still returns null so we don't interrupt edits in the middle of an identifier
  assert.equal(computeGhostSuggestion(['ENDPOINT = "https://sear"'], 0, 3, urlTarget, 1), null);

  // Compact hint strips already-matched prefix and stays within editor width budget
  const hint = formatCompactHint(
    'ENDPOINT = "https://sear"',
    'ENDPOINT = "https://search.parallel.ai/mcp"',
    9,
    48,
  );
  assert.ok(hint.length <= 48);
  assert.ok(hint.includes("ch.parallel.ai/mcp\""));
  assert.equal(hint.includes("ENDPOINT ="), false);

  // Typo on a previous line (e.g. missing 's' in `LANGUAGES.item()`) must NOT cause the
  // next line to repeat the same suggestion; it advances to `language_codes = []` AND
  // flags ONLY the typo'd line in findLineMismatches.
  const translateTarget = [
    "from googletrans import Translator, LANGUAGES",
    "translator = Translator()",
    "",
    "language_options = LANGUAGES.items()",
    "language_codes = []",
    "language_names = []",
  ].join("\n");
  const docWithTypo = [
    "from googletrans import Translator, LANGUAGES",
    "translator = Translator()",
    "",
    "language_options = LANGUAGES.item()",
    "",
  ];
  const sNext = computeGhostSuggestion(docWithTypo, 4, 0, translateTarget, 2);
  assert.equal(sNext.kind, "inline");
  assert.equal(sNext.text, "language_codes = []\nlanguage_names = []");
  assert.equal(sNext.targetLineNumber, 5);

  const mismatches = findLineMismatches(docWithTypo, translateTarget, 4);
  assert.equal(mismatches.length, 1);
  assert.equal(mismatches[0].docLine0, 3);
  assert.equal(mismatches[0].targetLine, "language_options = LANGUAGES.items()");

  // Typing a valid prefix on the active cursor line is NOT flagged as a mismatch
  const docTypingPrefix = [
    "from googletrans import Translator, LANGUAGES",
    "translator = Translator()",
    "",
    "language_options = LANG",
  ];
  assert.equal(findLineMismatches(docTypingPrefix, translateTarget, 3).length, 0);

  // Fixing the typo clears all mismatches immediately
  const docFixed = [
    "from googletrans import Translator, LANGUAGES",
    "translator = Translator()",
    "",
    "language_options = LANGUAGES.items()",
    "",
  ];
  assert.equal(findLineMismatches(docFixed, translateTarget, 4).length, 0);
});

test("Unified sidebar keeps main view clean and moves Env + Projects + language_llm into Settings", () => {
  const baseState = {
    preflight: { ready: true, missingCount: 0, checks: [{ id: "git", label: "Git", required: true, ok: true, detail: "ok" }] },
    projects: [{ dir: "/tmp/p1", folderName: "demo", repoLabel: "acme/demo", passed: 1, total: 1, isCurrent: true }],
    ghostMode: "inline",
    languageLlm: "vi",
    roadmap: {
      repo: { owner: "acme", name: "demo", head_sha: "abcdef1234" },
      history_trust: "verified",
      teaching_status: "enriched",
      teaching_language: "vi",
      readme_context: { summary: "Demo app", prerequisites: ["python3-tk"] },
      session: {
        repo_env: {
          kind: "python",
          ready: true,
          path: "/tmp/ws/.hollowgit/venv",
          python_version: "3.12.3",
          required_python: ">=3.10",
          required_source: "README.md (LLM)",
          version_match: true,
          creator: "uv",
          dep_files: ["pyproject.toml"],
        },
      },
      phases: [{ id: "p0", order: 1, name: "Bootstrap", summary: "Setup" }],
      tasks: [{ id: "t_1", order: 1, title: "Setup project", path: "pyproject.toml", start_line: 1, end_line: 5, status: "passed", tier: "milestone", phase: { id: "p0", name: "Bootstrap" } }],
      provisioning: [{ path: "README.md", reason: "doc" }],
      progress: { passed: 1, total: 1, percent: 100, active_task_id: "t_1" },
    },
    detail: {
      task: {
        id: "t_1", order: 1, title: "Setup project",
        phase: { id: "p0", name: "Bootstrap" },
        target: { files: [{ path: "pyproject.toml", mode: "create", source_ref: { start_line: 1, end_line: 5 } }] },
        teaching: { goal: "Configure package", why_here: "First step", history_note: "Commit 1" },
        pass: { tier: "milestone", checks: [] },
      },
      status: "passed",
      last_checks: [{ type: "text_match", ok: true, detail: "text equal" }],
      milestone: { id: "m1", commands: [{ kind: "test", command: "python -m unittest" }] },
      milestone_result: { ok: true, code: "passed", exit_code: 0, duration_s: 0.12, output_tail: "Ran 5 tests OK" },
    },
  };

  // Main view: focused on active task + roadmap only (no Check / Ghost buttons cluttering task card)
  const mainHtml = renderSidebarHtml({ ...baseState, settingsOpen: false });
  assert.ok(mainHtml.includes("Setup project"));
  assert.ok(mainHtml.includes("Open in Editor"));
  assert.ok(mainHtml.includes("exit 0, 0.12s"));
  assert.ok(mainHtml.includes("Ran 5 tests OK"));
  assert.equal(mainHtml.includes("data-msg=\"checkCurrentTask\""), false);
  assert.equal(mainHtml.includes("data-msg=\"toggleGhostText\""), false);
  assert.equal(mainHtml.includes("Target Reference"), false);
  assert.equal(mainHtml.includes("Environment &amp; Isolation"), false);
  assert.equal(mainHtml.includes("Practice Projects"), false);
  assert.equal(mainHtml.includes("@abcdef1"), false);
  assert.equal(mainHtml.includes("History:"), false);
  assert.equal(mainHtml.includes("Checks (AST+closure)"), false);
  assert.equal(mainHtml.includes("text_match"), false);

  // Settings view (3 compact tabs): AI, Projects, and System (focused, no redundant editor toggles)
  const settingsAiHtml = renderSidebarHtml({ ...baseState, settingsOpen: true, settingsTab: "ai" });
  assert.equal(LLM_LANGUAGES.length, 10);
  assert.deepEqual(LLM_PROVIDERS.map((p) => p.id), ["vscode-lm", "antigravity", "codex", "opencode", "custom"]);
  assert.ok(settingsAiHtml.includes("Mentor Guide"));
  assert.ok(settingsAiHtml.includes("Required"));
  assert.equal(settingsAiHtml.includes("Auto-create practice files"), false);
  assert.ok(settingsAiHtml.includes("Mentor Guide Language"));
  assert.equal(settingsAiHtml.includes("Ghost Code Mode"), false);
  assert.equal(settingsAiHtml.includes("Ghost Preview Lines"), false);
  assert.equal(settingsAiHtml.includes("Editor Block Teaching"), false);
  assert.equal(settingsAiHtml.includes("Ghost Tab Behavior"), false);
  assert.ok(settingsAiHtml.includes("Tiếng Việt / Vietnamese (vi)"));
  assert.ok(settingsAiHtml.includes("Apply &quot;vi&quot; to Current Repo") || settingsAiHtml.includes('Apply "vi" to Current Repo'));

  const settingsProjectsHtml = renderSidebarHtml({ ...baseState, settingsOpen: true, settingsTab: "projects" });
  assert.ok(settingsProjectsHtml.includes("Practice Projects"));
  assert.equal(settingsProjectsHtml.includes("Open New Repository"), false);

  const settingsSystemHtml = renderSidebarHtml({ ...baseState, settingsOpen: true, settingsTab: "system" });
  assert.ok(settingsSystemHtml.includes("Environment &amp; Isolation"));
  assert.ok(settingsSystemHtml.includes("Isolated Repo Env"));
  assert.ok(settingsSystemHtml.includes("Python 3.12.3 (uv)"));
  assert.ok(settingsSystemHtml.includes("README.md (LLM)"));
  assert.ok(settingsSystemHtml.includes("python3-tk"));
  assert.ok(settingsSystemHtml.includes("Change Python"));
  assert.equal(settingsSystemHtml.includes("File completion sound"), false);
  assert.equal(settingsSystemHtml.includes("Planning Mode"), false);
  assert.doesNotMatch(settingsSystemHtml, /role="switch"/);
});

test("Preflight gate, isolated venv terminal/deps, CodeLens, Diagnostics, and milestone gates", async (t) => {
  const workspace = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-terminal-"));
  t.after(() => fs.rmSync(workspace, { recursive: true, force: true }));
  const venv = path.join(workspace, ".hollowgit", "venv");
  const venvBin = path.join(venv, process.platform === "win32" ? "Scripts" : "bin");
  fs.mkdirSync(venvBin, { recursive: true });
  const taskPath = path.join(workspace, "pyproject.toml");

  function assertIsolatedTerminal(terminal) {
    assert.equal(terminal.env.VIRTUAL_ENV, venv);
    const pathKey = Object.keys(terminal.env).find((key) => key.toUpperCase() === "PATH");
    assert.ok(pathKey, "the terminal has a PATH variable");
    assert.equal(terminal.env[pathKey].split(path.delimiter)[0], venvBin);
  }

  const sampleRoadmap = {
    repo: { owner: "acme", name: "demo", head_sha: "abcdef1234" },
    history_trust: "unverified",
    teaching_status: "deterministic",
    session: {
      repo_env: { kind: "python", ready: true, path: venv, creator: "venv", dep_files: ["pyproject.toml"] },
    },
    phases: [{ id: "p0", order: 1, name: "Bootstrap", summary: "Setup" }],
    tasks: [{
      id: "t_1", order: 1, title: "Write pyproject.toml", path: "pyproject.toml",
      start_line: 1, end_line: 2, status: "unlocked", tier: "milestone",
      phase: { id: "p0", name: "Bootstrap" },
    }],
    provisioning: [],
    progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1" },
  };
  const sampleDetail = {
    task: {
      id: "t_1", order: 1, title: "Write pyproject.toml",
      phase: { id: "p0", name: "Bootstrap" },
      target: { files: [{ path: "pyproject.toml", mode: "create", source_ref: { start_line: 1, end_line: 2 } }] },
      teaching: { goal: "Setup", why_here: "First", history_note: "Commit 1" },
      pass: { tier: "milestone", checks: [] },
    },
    status: "unlocked",
    target_code: "[project]\nname = \"demo\"\n",
    expected_prefix: "[project]\nname = \"demo\"\n",
    directives: [],
    last_checks: [],
    milestone: { id: "m1", commands: [{ kind: "test", command: "python -m unittest" }] },
  };

  // 1. Failing preflight blocks openRepo cleanly
  const blockedVscode = makeMockVscode();
  const blockedCtrl = createController(blockedVscode, null, {
    preflightRunner: async () => ({
      ready: false,
      missingCount: 1,
      checks: [{ id: "git", label: "Git", required: true, ok: false, detail: "missing" }],
    }),
  });
  const blockedRes = await blockedCtrl.openRepo();
  assert.equal(blockedRes, null);
  assert.equal(blockedVscode.messages.error.length, 0);
  assert.ok(blockedCtrl.sidebarProvider.state.notices.some((n) => n.level === "error" && n.title.includes("Missing required tools: Git")));

  // 2. Full controller test: CodeLens, Diagnostics, isolated terminal, deps & milestone consent gates
  let milestoneCalls = 0;
  let installCalls = 0;
  const mockBridge = {
    async getRoadmap() { return { ok: true, roadmap: sampleRoadmap }; },
    async getTaskDetail() { return { ok: true, detail: sampleDetail }; },
    async onSave() {
      return {
        ok: false,
        checks: [{ type: "text_match", ok: false, detail: "text differs (first difference at line 2)" }],
        regressed: ["t_1"],
        relocked: ["t_2"],
        roadmap: sampleRoadmap,
      };
    },
    async runMilestone(_ws, _tid, opts) {
      milestoneCalls += 1;
      assert.equal(opts.consent, true);
      assert.equal(opts.workspaceTrust, true);
      return { ok: true, code: "passed", result: { ok: true, code: "passed", exit_code: 0, duration_s: 0.1, command: "python -m unittest", output_tail: "OK" }, roadmap: sampleRoadmap };
    },
    async installDeps(_ws, opts) {
      installCalls += 1;
      assert.equal(opts.consent, true);
      assert.equal(opts.workspaceTrust, true);
      return { ok: true, code: "installed", message: "Installed", roadmap: sampleRoadmap };
    },
  };

  // Untrusted workspace blocks both milestones and dep install
  const untrustedVscode = makeMockVscode({ isTrusted: false });
  const untrustedCtrl = createController(untrustedVscode, null, { bridge: mockBridge, preflightRunner: readyPreflight });
  assert.equal((await untrustedCtrl.runMilestone("t_1")).code, "workspace_trust_required");
  assert.equal((await untrustedCtrl.installRepoDeps()).code, "workspace_trust_required");
  assert.equal(milestoneCalls, 0);
  assert.equal(installCalls, 0);

  // Trusted + approved
  const vscode = makeMockVscode({ isTrusted: true, modalChoice: "Approve & Run Tests" });
  vscode.workspace.workspaceFolders = [{ uri: { fsPath: workspace } }];
  const ctrl = createController(vscode, null, { bridge: mockBridge, preflightRunner: readyPreflight });
  await ctrl.refreshRoadmap();

  // Auto-opens isolated terminal once on repo load (preserving editor focus)
  assert.equal(vscode.terminals.length, 1);
  assert.equal(vscode.terminals[0].shown, true);
  assert.equal(vscode.terminals[0].preserveFocus, true);
  assertIsolatedTerminal(vscode.terminals[0]);

  // Subsequent refreshRoadmap() does NOT spawn duplicate isolated terminals
  await ctrl.refreshRoadmap();
  assert.equal(vscode.terminals.length, 1);

  // CodeLens renders 4 actions on line 0 of target file
  const doc = makeMockDocument(taskPath, ["[pro"]);
  const lenses = ctrl.codeLensProvider.provideCodeLenses(doc);
  assert.equal(lenses.length, 4);
  assert.ok(lenses[0].command.title.includes("HollowGit #1"));

  // Inline ghost completion works
  const items = ctrl.ghostController.provideInlineCompletionItems(doc, new vscode.Position(0, 4));
  assert.equal(items[0].insertText, "ject]\nname = \"demo\"");

  // Save failure publishes native VS Code diagnostic on line 1 (0-based for "line 2")
  await ctrl.handleDocumentSaved(doc);
  const diags = vscode.diagnosticsMap.get(taskPath);
  assert.equal(diags.length, 1);
  assert.equal(diags[0].range.start.line, 1);

  // Manual Open Isolated Terminal injects VIRTUAL_ENV + venv bin on PATH
  const term = await ctrl.openIsolatedTerminal();
  assert.equal(term.shown, true);
  assertIsolatedTerminal(term);

  // Approved milestone runs
  const mRes = await ctrl.runMilestone("t_1");
  assert.equal(mRes.ok, true);
  assert.equal(milestoneCalls, 1);

  // Approved dep install runs
  const depVscode = makeMockVscode({ isTrusted: true, modalChoice: "Approve & Install in venv" });
  depVscode.workspace.workspaceFolders = [{ uri: { fsPath: workspace } }];
  const depCtrl = createController(depVscode, null, { bridge: mockBridge, preflightRunner: readyPreflight });
  assert.equal((await depCtrl.installRepoDeps()).ok, true);
  assert.equal(installCalls, 1);
});

test("openRepo creates project subfolder (never nested) and reloads VS Code into it", async () => {
  const practiceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-practice-"));
  try {
    assert.equal(deriveProjectFolderName(validateSourceInput("sample:good")), "sample-good");
    assert.equal(deriveProjectFolderName(validateSourceInput("https://github.com/The-Pocket/PocketFlow")), "PocketFlow");

    // 1. Existing project1 inside practiceRoot
    const p1 = path.join(practiceRoot, "sample-good");
    fs.mkdirSync(path.join(p1, ".hollowgit"), { recursive: true });
    fs.writeFileSync(path.join(p1, ".hollowgit", "session.json"), JSON.stringify({ completed_task_ids: ["t_1"] }));
    fs.writeFileSync(path.join(p1, ".hollowgit", "plan.json"), JSON.stringify({ repo: { owner: "local", name: "sample-good" }, tasks: [{ id: "t_1" }, { id: "t_2" }] }));

    // Inside practiceRoot -> practice root is practiceRoot; inside p1 -> practice root is STILL practiceRoot (sibling!)
    assert.equal(resolvePracticeRoot(practiceRoot), practiceRoot);
    assert.equal(resolvePracticeRoot(p1), practiceRoot);

    const existingTarget = resolveProjectTarget(practiceRoot, "sample-good");
    assert.equal(existingTarget.hasSession, true);
    assert.equal(path.basename(existingTarget.nextAvailableDir), "sample-good-2");

    // Discover projects from inside p1
    const found = discoverProjects(p1);
    assert.equal(found.length, 1);
    assert.equal(found[0].folderName, "sample-good");
    assert.equal(found[0].isCurrent, true);
    assert.equal(found[0].passed, 1);
    assert.equal(found[0].total, 2);

    // 2. Running openRepo while currently inside p1 creates sibling PocketFlow/ and forwards languageLlm!
    const openedFolders = [];
    let initWorkspaceArg = null;
    let initLanguageArg = null;
    const vscode = makeMockVscode();
    vscode.workspace.workspaceFolders = [{ uri: { fsPath: p1 } }];
    vscode.window.showInputBox = async () => "https://github.com/The-Pocket/PocketFlow";
    vscode.commands.executeCommand = async (cmd, uri, opts) => {
      if (cmd === "vscode.openFolder") openedFolders.push({ fsPath: uri.fsPath, opts });
    };
    const ctrl = createController(vscode, null, {
      preflightRunner: readyPreflight,
      bridge: {
        async initSession(opts) {
          initWorkspaceArg = opts.workspace;
          initLanguageArg = opts.languageLlm;
          return {
            ok: true,
            roadmap: {
              repo: { owner: "The-Pocket", name: "PocketFlow", head_sha: "abc1234" },
              teaching_language: opts.languageLlm,
              session: { repo_env: { kind: "python", ready: true, creator: "venv" } },
              phases: [],
              tasks: [],
              provisioning: [],
              progress: { passed: 0, total: 5, percent: 0, active_task_id: null },
            },
          };
        },
      },
    });

    await ctrl.setLanguageLlm("vi");
    // Mandatory LLM Teaching gate: blocks openRepo when vscode-lm has no available model, opening Settings -> AI
    const blockedNoLlm = await ctrl.openRepo();
    assert.equal(blockedNoLlm, null);
    assert.equal(ctrl.sidebarProvider.state.settingsOpen, true);
    assert.equal(ctrl.sidebarProvider.state.settingsTab, "ai");
    assert.ok(ctrl.sidebarProvider.state.notices.some((n) => n.title.includes("Mentor Guide requires a model")));

    // Once a valid LLM provider is ready (e.g. Custom OpenAI-compatible endpoint with Base URL), openRepo proceeds cleanly
    await ctrl.setLlmProvider("custom");
    vscode.configStore.llmBaseUrl = "http://127.0.0.1:11434/v1";
    const out = await ctrl.openRepo();
    const expectedSubfolder = path.join(practiceRoot, "PocketFlow");
    assert.equal(initWorkspaceArg, expectedSubfolder);
    assert.equal(initLanguageArg, "vi");
    assert.equal(out.targetDir, expectedSubfolder);
    assert.equal(openedFolders.length, 1);
    assert.equal(openedFolders[0].fsPath, expectedSubfolder);
    assert.equal(openedFolders[0].opts.forceNewWindow, false);

    // 3. Practice Projects delete: safety checks, cancel, sibling delete, and current-project delete
    const p2 = path.join(practiceRoot, "sibling-app");
    fs.mkdirSync(path.join(p2, ".hollowgit"), { recursive: true });
    fs.writeFileSync(path.join(p2, ".hollowgit", "session.json"), JSON.stringify({ completed_task_ids: [] }));
    const nonHgDir = path.join(practiceRoot, "random-folder");
    fs.mkdirSync(nonHgDir, { recursive: true });

    // Refuses non-HollowGit folder and practiceRoot itself
    assert.equal(validateProjectDeletion(p1, nonHgDir).ok, false);
    assert.equal(validateProjectDeletion(p1, practiceRoot).ok, false);
    assert.equal(validateProjectDeletion(p1, os.tmpdir()).ok, false);

    // Cancel modal leaves folder untouched
    const cancelVscode = makeMockVscode({ modalChoice: undefined });
    cancelVscode.workspace.workspaceFolders = [{ uri: { fsPath: p1 } }];
    const cancelCtrl = createController(cancelVscode, null, { preflightRunner: readyPreflight });
    const cancelRes = await cancelCtrl.deleteProject(p2);
    assert.equal(cancelRes.cancelled, true);
    assert.equal(fs.existsSync(p2), true);
    cancelCtrl.clearNoticeTimers();

    // Confirmed sibling delete removes p2 cleanly without switching VS Code folder
    const delFolders = [];
    const delVscode = makeMockVscode({ modalChoice: "Delete Project" });
    delVscode.workspace.workspaceFolders = [{ uri: { fsPath: p1 } }];
    delVscode.commands.executeCommand = async (cmd, uri, opts) => {
      if (cmd === "vscode.openFolder") delFolders.push({ fsPath: uri.fsPath, opts });
    };
    const delCtrl = createController(delVscode, null, { preflightRunner: readyPreflight });
    const delSiblingRes = await delCtrl.deleteProject(p2);
    assert.equal(delSiblingRes.ok, true);
    assert.equal(delSiblingRes.wasCurrent, false);
    assert.equal(fs.existsSync(p2), false);
    assert.equal(delFolders.length, 0);
    assert.ok(delCtrl.sidebarProvider.state.notices.some((n) => n.title.includes('Deleted project "sibling-app"')));

    // Confirmed current project delete removes p1 and navigates VS Code back to practiceRoot
    const delCurrentRes = await delCtrl.deleteProject(p1);
    assert.equal(delCurrentRes.ok, true);
    assert.equal(delCurrentRes.wasCurrent, true);
    assert.equal(fs.existsSync(p1), false);
    assert.equal(delFolders.length, 1);
    assert.equal(delFolders[0].fsPath, fs.realpathSync(practiceRoot));
    delCtrl.clearNoticeTimers();
    delCtrl.ghostController.dispose();
    delCtrl.blockTeachingController.dispose();

    // Settings SSR (Projects tab) renders Delete button inside Practice Projects
    const settingsHtml = renderSidebarHtml({
      settingsOpen: true,
      settingsTab: "projects",
      projects: [{ dir: "/tmp/p1", folderName: "sample-good", repoLabel: "local/sample-good", passed: 1, total: 2, isCurrent: true }],
    });
    assert.ok(settingsHtml.includes("Practice Projects"));
    assert.ok(settingsHtml.includes("Delete"));
  } finally {
    fs.rmSync(practiceRoot, { recursive: true, force: true });
  }
});

test("Workspace settings isolate Python interpreter + Copilot, and empty file shows instant line-1 ghost text", async () => {
  const ws = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-iso-"));
  try {
    // Pre-existing workspace setting must be preserved
    fs.mkdirSync(path.join(ws, ".vscode"), { recursive: true });
    fs.writeFileSync(path.join(ws, ".vscode", "settings.json"), JSON.stringify({ "editor.fontSize": 14 }));

    const fakePy = path.join(ws, ".hollowgit", "venv", "bin", "python");
    fs.mkdirSync(path.dirname(fakePy), { recursive: true });
    fs.writeFileSync(fakePy, "");

    const res = ensureWorkspaceVscodeSettings(ws, { kind: "python", ready: true, python_bin: fakePy });
    assert.equal(res.updated, true);
    const saved = JSON.parse(fs.readFileSync(path.join(ws, ".vscode", "settings.json"), "utf8"));
    assert.equal(saved["editor.fontSize"], 14);
    assert.equal(saved["python.defaultInterpreterPath"], "${workspaceFolder}/.hollowgit/venv/bin/python");
    assert.equal(saved["python.terminal.activateEnvironment"], true);
    assert.ok(saved["python-envs.workspaceSearchPaths"].includes(".hollowgit/venv"));
    assert.deepEqual(saved["github.copilot.enable"], { "*": false });
    assert.equal(saved["github.copilot.editor.enableAutoCompletions"], false);
    assert.equal(saved["github.copilot.nextEditSuggestions.enabled"], false);

    // Controller activates both ms-python.vscode-python-envs and ms-python.python on refreshRoadmap
    const activatedPyPaths = [];
    const setEnvCalls = [];
    const vscode = makeMockVscode();
    vscode.workspace.workspaceFolders = [{ uri: { fsPath: ws } }];
    vscode.extensions = {
      getExtension(id) {
        if (id === "ms-python.vscode-python-envs") {
          return {
            isActive: true,
            exports: {
              async resolveEnvironment(uri) {
                return { environmentPath: uri, displayName: ".hollowgit/venv" };
              },
              async setEnvironment(scopeUri, envObj) {
                setEnvCalls.push({ scope: scopeUri.fsPath, env: envObj.environmentPath.fsPath });
              },
            },
          };
        }
        if (id === "ms-python.python") {
          return {
            isActive: true,
            exports: {
              environments: {
                async updateActiveEnvironmentPath(p, resource) {
                  activatedPyPaths.push({ path: p, resource: resource.fsPath });
                },
              },
            },
          };
        }
        return null;
      },
    };

    const sampleRoadmap = {
      repo: { owner: "acme", name: "clock", head_sha: "1234567" },
      history_trust: "unverified",
      teaching_status: "deterministic",
      session: {
        repo_env: { kind: "python", ready: true, path: path.join(ws, ".hollowgit", "venv"), python_bin: fakePy, creator: "venv" },
      },
      phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
      tasks: [{ id: "t_1", order: 1, title: "Write app.py", path: "app.py", start_line: 1, end_line: 3, status: "unlocked", tier: "standard", phase: { id: "p0", name: "Core" } }],
      provisioning: [],
      progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1" },
    };
    const sampleDetail = {
      task: {
        id: "t_1", order: 1, title: "Write app.py",
        phase: { id: "p0", name: "Core" },
        target: { files: [{ path: "app.py", mode: "create", source_ref: { start_line: 1, end_line: 3 } }] },
        teaching: { goal: "Clock", why_here: "Start", history_note: "" },
        pass: { tier: "standard", checks: [] },
      },
      status: "unlocked",
      target_code: "import time\nfrom tkinter import Label, Tk\n",
      expected_prefix: "import time\nfrom tkinter import Label, Tk\n",
      directives: [],
      last_checks: [],
    };

    const ctrl = createController(vscode, null, {
      preflightRunner: readyPreflight,
      bridge: {
        async getRoadmap() { return { ok: true, roadmap: sampleRoadmap }; },
        async getTaskDetail() { return { ok: true, detail: sampleDetail }; },
      },
    });
    await ctrl.refreshRoadmap();
    assert.deepEqual(setEnvCalls, [{ scope: ws, env: path.join(ws, ".hollowgit", "venv") }]);
    assert.deepEqual(activatedPyPaths, [{ path: fakePy, resource: ws }]);

    // Newly opened empty file in "inline" mode immediately paints line 1 via overlayDecoration!
    const decorationsByType = new Map();
    const emptyDoc = { ...makeMockDocument(path.join(ws, "app.py"), [""]), version: 1 };
    const editor = {
      document: emptyDoc,
      selection: { active: new vscode.Position(0, 0) },
      setDecorations(type, items) {
        decorationsByType.set(type, items);
      },
    };
    vscode.window.activeTextEditor = editor;

    ctrl.ghostController.refreshDecorations(editor);
    const initialOverlay = decorationsByType.get(ctrl.ghostController.overlayDecoration);
    assert.equal(initialOverlay.length, 1);
    assert.equal(initialOverlay[0].renderOptions.after.contentText, "import time");

    // Automatic trigger (triggerKind: 1) on an empty line does NOT clear overlayDecoration
    // (protects against VS Code dismissing automatic inline suggestions after Enter!)
    const autoItems = ctrl.ghostController.provideInlineCompletionItems(
      emptyDoc,
      new vscode.Position(0, 0),
      { triggerKind: 1 },
    );
    assert.equal(autoItems.length, 1);
    assert.equal(decorationsByType.get(ctrl.ghostController.overlayDecoration).length, 1);

    // Explicit Invoke trigger (triggerKind: 0, via scheduleInlineTrigger) clears overlayDecoration (no overlap!)
    const inlineItems = ctrl.ghostController.provideInlineCompletionItems(
      emptyDoc,
      new vscode.Position(0, 0),
      { triggerKind: 0 },
    );
    assert.equal(inlineItems.length, 1);
    assert.equal(inlineItems[0].insertText, "import time\nfrom tkinter import Label, Tk");
    assert.equal(decorationsByType.get(ctrl.ghostController.overlayDecoration).length, 0);

    // Mid-line typing does NOT paint overlayDecoration (native inlineSuggest handles it with zero flicker)
    const typingDoc = { ...makeMockDocument(path.join(ws, "app.py"), ["imp"]), version: 2 };
    editor.document = typingDoc;
    editor.selection = { active: new vscode.Position(0, 3) };
    ctrl.ghostController.refreshDecorations(editor);
    assert.equal(decorationsByType.get(ctrl.ghostController.overlayDecoration).length, 0);

    ctrl.ghostController.dispose();
  } finally {
    fs.rmSync(ws, { recursive: true, force: true });
  }
});

for (const choice of ["explore", "skip", "cancel"]) {
  test("File completion offers the " + choice + " flow", async () => {
    const explore = choice === "explore";
    const requested = choice !== "skip";
    const ws = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-next-"));
    try {
      fs.writeFileSync(path.join(ws, "spinner.py"), "pass\n", "utf8");
      const openedDocs = [];
      const vscode = makeMockVscode();
      delete vscode.configStore.fileCompletionSound;
      vscode.workspace.workspaceFolders = [{ uri: { fsPath: ws } }];
      vscode.workspace.openTextDocument = async (uri) => makeMockDocument(uri.fsPath, [""]);
      vscode.window.showTextDocument = async (doc) => {
        openedDocs.push(doc.uri.fsPath);
        const ed = {
          document: doc,
          selection: { active: new vscode.Position(0, 0) },
          setDecorations() {},
        };
        vscode.window.activeTextEditor = ed;
        return ed;
      };

      const roadmapBefore = {
        repo: { owner: "acme", name: "mini-agi", head_sha: "f012aa4" },
        history_trust: "verified",
        teaching_status: "enriched",
        session: { repo_env: { kind: "none", ready: true } },
        phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
        tasks: [
          { id: "t_1", order: 1, title: "Spinner", path: "spinner.py", start_line: 1, end_line: 5, status: "unlocked", tier: "standard", phase: { id: "p0", name: "Core" } },
          { id: "t_2", order: 2, title: "Exceptions", path: "exceptions.py", start_line: 1, end_line: 10, status: "locked", tier: "standard", phase: { id: "p0", name: "Core" } },
        ],
        provisioning: [],
        progress: { passed: 0, total: 2, percent: 0, active_task_id: "t_1", complete: false },
      };
      const otherTask = roadmapBefore.tasks.pop();
      const finalSlice = { ...roadmapBefore.tasks[0], id: "t_1_final", order: 2, status: "locked" };
      roadmapBefore.tasks.push(finalSlice, { ...otherTask, order: 3 });
      roadmapBefore.progress.total = 3;
      const roadmapPartial = {
        ...roadmapBefore,
        tasks: [
          { ...roadmapBefore.tasks[0], status: "passed" },
          { ...finalSlice, status: "unlocked" },
          roadmapBefore.tasks[2],
        ],
        progress: { passed: 1, total: 3, percent: 33, active_task_id: "t_1_final", complete: false },
      };
      const roadmapAfter = {
        ...roadmapPartial,
        tasks: [
          roadmapPartial.tasks[0],
          { ...finalSlice, status: "passed" },
          { ...roadmapBefore.tasks[2], status: "unlocked" },
        ],
        progress: { passed: 2, total: 3, percent: 67, active_task_id: "t_2", complete: false },
      };
      const details = {
        t_1: {
          task: { id: "t_1", order: 1, title: "Spinner", phase: { id: "p0", name: "Core" }, target: { files: [{ path: "spinner.py", mode: "create", source_ref: { start_line: 1, end_line: 5 } }] }, teaching: { goal: "", why_here: "", history_note: "" }, pass: { tier: "standard", checks: [] } },
          status: "unlocked", expected_prefix: "pass\n", directives: [], last_checks: [], practice_eligible: true,
        },
        t_2: {
          task: { id: "t_2", order: 2, title: "Exceptions", phase: { id: "p0", name: "Core" }, target: { files: [{ path: "exceptions.py", mode: "create", source_ref: { start_line: 1, end_line: 10 } }] }, teaching: { goal: "", why_here: "", history_note: "" }, pass: { tier: "standard", checks: [] } },
          status: "unlocked", expected_prefix: "class Err(Exception):\n    pass\n", directives: [], last_checks: [], practice_eligible: true,
        },
      };

      details.t_1_final = {
        ...details.t_1,
        task: { ...details.t_1.task, id: "t_1_final", order: 2 },
      };
      details.t_2.task.order = 3;
      const completedDoc = makeMockDocument(path.join(ws, "spinner.py"), [
        "def spin():", "    return next_frame()", "frames = make_frames()",
      ]);
      const revealUpdates = new Map();
      let revealFrames = 0;
      let signalFirstFrame;
      const firstFrame = new Promise((resolve) => { signalFirstFrame = resolve; });
      const completedEditor = {
        document: completedDoc,
        selection: { active: new vscode.Position(1, 8) },
        visibleRanges: [new vscode.Range(new vscode.Position(0, 0), new vscode.Position(2, 22))],
        setDecorations(decoration, ranges) {
          if (!decoration.opts.light?.backgroundColor) return;
          revealUpdates.set(decoration, ranges);
          if (ranges.length) {
            revealFrames += 1;
            signalFirstFrame();
          }
        },
      };
      vscode.window.activeTextEditor = completedEditor;
      vscode.window.visibleTextEditors = [completedEditor];
      let saveCount = 0;
      let soundCount = 0;
      const practiceCalls = [];
      let practiceToken;
      let finishPractice;
      const pendingPractice = new Promise((resolve) => { finishPractice = resolve; });
      const ctrl = createController(vscode, null, {
        preflightRunner: readyPreflight,
        async playFileCompletionSound() { soundCount += 1; return true; },
        bridge: {
          async createPractice(input) {
            practiceCalls.push(input.path);
            practiceToken = input.cancelToken;
            return pendingPractice;
          },
          async getRoadmap() { return { ok: true, roadmap: roadmapBefore }; },
          async getTaskDetail(_ws, tid) { return { ok: true, detail: details[tid || "t_1"] }; },
          async onSave(_ws, relativePath) {
            if (relativePath === "exceptions.py") {
              return {
                ok: true,
                task_id: "t_2",
                task_passed: true,
                roadmap: {
                  ...roadmapAfter,
                  tasks: roadmapAfter.tasks.map((task) => ({ ...task, status: "passed" })),
                  progress: { passed: 3, total: 3, percent: 100, complete: true, graduated: true },
                },
              };
            }
            const partial = ++saveCount === 1;
            return {
              ok: true,
              task_id: partial ? "t_1" : "t_1_final",
              task_passed: true,
              checks: [{ type: "ast_match", ok: true, detail: "AST match" }],
              regressed: [],
              relocked: [],
              roadmap: partial ? roadmapPartial : roadmapAfter,
            };
          },
        },
      });
      ctrl.sidebarProvider.view = { visible: true };
      await ctrl.refreshRoadmap();
      assert.equal(ctrl.sidebarProvider.state.fileCompletionSound, true);
      assert.equal(ctrl.sidebarProvider.state.fileCompletion, null);

      // A partial pass continues in the same file without celebrating.
      await ctrl.handleDocumentSaved(completedDoc);
      assert.equal(revealFrames, 0);
      assert.equal(soundCount, 0);
      assert.equal(openedDocs.length, 0);
      assert.deepEqual(practiceCalls, []);

      // The entire file passes. Keep it on screen until its reveal has cleared.
      const completing = ctrl.handleDocumentSaved(completedDoc);
      await Promise.race([firstFrame, completing]);
      assert.ok(revealFrames > 0);
      assert.equal(soundCount, 1);
      assert.equal(openedDocs.length, 0);
      await completing;
      assert.equal(ctrl.sidebarProvider.state.fileCompletion.path, "spinner.py");
      assert.deepEqual(practiceCalls, []);
      assert.equal(openedDocs.length, 0);
      const choiceHtml = renderSidebarHtml(ctrl.sidebarProvider.state);
      assert.ok(choiceHtml.includes("Create &amp; Explore"));
      assert.ok(choiceHtml.includes("Next File"));

      // A second save while deciding neither advances nor generates a playground.
      const repeated = await ctrl.handleDocumentSaved(completedDoc);
      assert.equal(repeated.task_passed, true);
      assert.equal(ctrl.sidebarProvider.state.fileCompletion.path, "spinner.py");
      assert.deepEqual(practiceCalls, []);
      assert.equal(openedDocs.length, 0);
      assert.equal(soundCount, 1);

      let previousOpens = 0;
      let creating;
      if (requested) {
        const practicePath = ".hollowgit/practice/spinner_playground.py";
        const artifact = path.join(ws, practicePath);
        fs.mkdirSync(path.dirname(artifact), { recursive: true });
        fs.writeFileSync(artifact, "# Playground", "utf8");
        creating = ctrl.sidebarProvider.onMessage({ type: "exploreCompletedFile" });
        assert.equal(ctrl.sidebarProvider.state.fileCompletion.generating, true);
        assert.deepEqual(practiceCalls, ["spinner.py"]);
        await ctrl.sidebarProvider.onMessage({ type: "exploreCompletedFile" });
        assert.deepEqual(practiceCalls, ["spinner.py"]);
        if (explore) {
          finishPractice({ created: true, path: practicePath });
          await creating;
          assert.equal(openedDocs[0], artifact);
          assert.equal(ctrl.sidebarProvider.state.fileCompletion.practicePath, practicePath);
          // Reopening the same playground skips the provider.
          await ctrl.sidebarProvider.onMessage({ type: "exploreCompletedFile" });
          assert.deepEqual(practiceCalls, ["spinner.py"]);
          previousOpens = 2;
        }
      }

      await ctrl.sidebarProvider.onMessage({ type: "continueAfterFile" });
      if (choice === "cancel") {
        assert.equal(practiceToken.aborted, true);
        finishPractice({ created: true, path: ".hollowgit/practice/spinner_playground.py" });
        await creating;
      }
      assert.equal(ctrl.sidebarProvider.state.fileCompletion, null);
      assert.ok(revealFrames > 3);
      assert.ok([...revealUpdates.values()].every((ranges) => ranges.length === 0));
      assert.equal(openedDocs.length, previousOpens + 1);
      assert.equal(openedDocs.at(-1), path.join(ws, "exceptions.py"));
      assert.deepEqual(practiceCalls, requested ? ["spinner.py"] : []);
      assert.ok(fs.existsSync(path.join(ws, "exceptions.py")));
      assert.equal(vscode.messages.info.length, 0);
      assert.ok(ctrl.sidebarProvider.state.notices.some((n) => n.title.includes("Opened #3: exceptions.py")));

      const finishedFrames = revealFrames;
      vscode.window.activeTextEditor = completedEditor;
      delete vscode.workspace.openTextDocument;
      const repeatedSave = await ctrl.handleDocumentSaved(completedDoc);
      assert.equal(repeatedSave?.task_passed, true);
      assert.equal(openedDocs.length, previousOpens + 1);
      assert.equal(revealFrames, finishedFrames);
      assert.equal(soundCount, 1);

      // 2. Viewing the old passed spinner.py displays a CodeLens banner to jump back to active exceptions.py
      const passedDoc = makeMockDocument(path.join(ws, "spinner.py"), ["pass"]);
      const passedLenses = ctrl.codeLensProvider.provideCodeLenses(passedDoc);
      assert.equal(passedLenses.length, 2);
      assert.ok(passedLenses[0].command.title.includes("Passed"));
      assert.ok(passedLenses[1].command.title.includes("Open Active Task #3: exceptions.py"));
      assert.equal(passedLenses[1].command.command, "hollowgit.openTaskFile");

      await ctrl.sidebarProvider.onMessage({ type: "setFileCompletionSound", value: false });
      assert.equal(vscode.configStore.fileCompletionSound, false);
      assert.equal(ctrl.sidebarProvider.state.fileCompletionSound, false);
      const mutedDoc = makeMockDocument(path.join(ws, "exceptions.py"), ["class Err(Exception): pass"]);
      const mutedEditor = {
        ...completedEditor,
        document: mutedDoc,
        selection: { active: new vscode.Position(0, 10) },
        visibleRanges: [new vscode.Range(new vscode.Position(0, 0), new vscode.Position(0, 26))],
      };
      vscode.window.activeTextEditor = mutedEditor;
      vscode.window.visibleTextEditors = [mutedEditor];
      const mutedPass = await ctrl.handleDocumentSaved(mutedDoc);
      assert.equal(mutedPass.roadmap.progress.graduated, true);
      assert.equal(ctrl.sidebarProvider.state.fileCompletion.finished, true);
      assert.ok(renderSidebarHtml(ctrl.sidebarProvider.state).includes("Finish"));
      await ctrl.sidebarProvider.onMessage({ type: "continueAfterFile" });
      assert.equal(ctrl.sidebarProvider.state.fileCompletion, null);
      assert.deepEqual(practiceCalls, requested ? ["spinner.py"] : []);
      assert.equal(soundCount, 1);
      assert.ok(revealFrames > finishedFrames);
      ctrl.fileCompletionReveal.dispose();
      await ctrl.sidebarProvider.onMessage({ type: "setFileCompletionSound", value: true });
      assert.equal(ctrl.sidebarProvider.state.fileCompletionSound, true);

      // 3. In-extension Activity progress & Notice Center render inside Astryx sidebar (and dismiss works)
      const activityHtml = renderSidebarHtml({
        settingsOpen: true,
        activity: { id: 1, title: "Preparing Dice_Rolling_Stimulator", detail: "Cloning repo & building plan..." },
        notices: [
          {
            id: 99,
            level: "success",
            title: "Environment check passed",
            detail: "All required tools are ready.",
          },
        ],
      });
      assert.ok(activityHtml.includes("Preparing Dice_Rolling_Stimulator"));
      assert.ok(activityHtml.includes("hg-indeterminate-bar"));
      assert.ok(activityHtml.includes("Environment check passed"));
      const firstNoticeId = ctrl.sidebarProvider.state.notices[0].id;
      ctrl.dismissNotice(firstNoticeId);
      assert.equal(ctrl.sidebarProvider.state.notices.some((n) => n.id === firstNoticeId), false);
      ctrl.clearNoticeTimers();

      ctrl.ghostController.dispose();
    } finally {
      fs.rmSync(ws, { recursive: true, force: true });
    }
  });
}

test("Graduated / Free-Edit Mode pauses AST checks, clears Ghost/CodeLens, and re-enables Copilot", async () => {
  const ws = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-grad-"));
  try {
    const fakePy = path.join(ws, ".hollowgit", "venv", "bin", "python");
    fs.mkdirSync(path.dirname(fakePy), { recursive: true });
    fs.writeFileSync(fakePy, "");

    // First write guided settings (Copilot disabled), then graduate (Copilot re-enabled, venv kept)
    ensureWorkspaceVscodeSettings(ws, { kind: "python", ready: true, python_bin: fakePy }, { graduated: false });
    let cfg = JSON.parse(fs.readFileSync(path.join(ws, ".vscode", "settings.json"), "utf8"));
    assert.deepEqual(cfg["github.copilot.enable"], { "*": false });

    ensureWorkspaceVscodeSettings(ws, { kind: "python", ready: true, python_bin: fakePy }, { graduated: true });
    cfg = JSON.parse(fs.readFileSync(path.join(ws, ".vscode", "settings.json"), "utf8"));
    assert.equal("github.copilot.enable" in cfg, false);
    assert.equal("github.copilot.nextEditSuggestions.enabled" in cfg, false);
    assert.equal(cfg["python.defaultInterpreterPath"], "${workspaceFolder}/.hollowgit/venv/bin/python");

    const gradRoadmap = {
      repo: { owner: "acme", name: "mini-agi", head_sha: "f012aa4" },
      history_trust: "verified",
      teaching_status: "enriched",
      session: { repo_env: { kind: "python", ready: true, path: path.join(ws, ".hollowgit", "venv"), python_bin: fakePy } },
      phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
      tasks: [{ id: "t_1", order: 1, title: "App", path: "app.py", start_line: 1, end_line: 5, status: "passed", tier: "standard", phase: { id: "p0", name: "Core" } }],
      provisioning: [],
      progress: { passed: 1, total: 1, percent: 100, active_task_id: "t_1", complete: true, graduated: true },
    };
    const gradDetail = {
      task: { id: "t_1", order: 1, title: "App", phase: { id: "p0", name: "Core" }, target: { files: [{ path: "app.py", mode: "create", source_ref: { start_line: 1, end_line: 5 } }] }, teaching: { goal: "", why_here: "", history_note: "" }, pass: { tier: "standard", checks: [] } },
      status: "passed", expected_prefix: "pass\n", directives: [], last_checks: [],
    };

    const mainHtml = renderSidebarHtml({ roadmap: gradRoadmap, detail: gradDetail, settingsOpen: false });
    assert.ok(mainHtml.includes("Completed — Free-Edit Mode"));
    const settingsHtml = renderSidebarHtml({ roadmap: gradRoadmap, detail: gradDetail, settingsOpen: true, settingsTab: "projects" });
    assert.ok(settingsHtml.includes("Resume Strict AST Checks"));

    let onSaveCalls = 0;
    const vscode = makeMockVscode();
    vscode.workspace.workspaceFolders = [{ uri: { fsPath: ws } }];
    const ctrl = createController(vscode, null, {
      preflightRunner: readyPreflight,
      bridge: {
        async getRoadmap() { return { ok: true, roadmap: gradRoadmap }; },
        async getTaskDetail() { return { ok: true, detail: gradDetail }; },
        async onSave() { onSaveCalls += 1; return { ok: true }; },
      },
    });
    await ctrl.refreshRoadmap();

    // Status bar reflects Free-Edit Mode, CodeLens is hidden, and saving custom code skips AST bridge!
    assert.ok(ctrl.statusBar.text.includes("Free-Edit"));
    const doc = makeMockDocument(path.join(ws, "app.py"), ["def custom(): pass"]);
    assert.equal(ctrl.codeLensProvider.provideCodeLenses(doc).length, 0);
    const saveRes = await ctrl.handleDocumentSaved({ uri: { fsPath: path.join(ws, "app.py") } });
    assert.equal(saveRes.graduated, true);
    assert.equal(onSaveCalls, 0);

    ctrl.ghostController.dispose();
  } finally {
    fs.rmSync(ws, { recursive: true, force: true });
  }
});

test("Local-First preflight, BYOK/Ollama SecretStorage settings, and non-blocking rolling prefetch", async () => {
  // 1. Local-First serverUrl passes preflight immediately without an HTTP server!
  assert.equal(isLocalServerUrl("local"), true);
  assert.equal(isLocalServerUrl(""), true);
  assert.equal(isLocalServerUrl("http://127.0.0.1:8787"), false);
  const localProbe = await probeServer("local");
  assert.equal(localProbe.ok, true);
  assert.ok(localProbe.detail.includes("Local-First"));

  // 2. Settings view renders Mentor Guide (Required) with streamlined vscode-lm + custom providers
  assert.deepEqual(LLM_PROVIDERS.map((p) => p.id), ["vscode-lm", "antigravity", "codex", "opencode", "custom"]);
  const settingsAiHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "ai",
    llmProvider: "custom",
    llmBaseUrl: "http://127.0.0.1:11434/v1",
    hasApiKey: false,
    serverUrl: "local",
  });
  assert.ok(settingsAiHtml.includes("Mentor Guide"));
  assert.ok(settingsAiHtml.includes("Required"));
  assert.ok(settingsAiHtml.includes("Custom OpenAI-Compatible"));
  assert.ok(settingsAiHtml.includes("configured"));

  const settingsSysHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: {
      ready: true,
      missingCount: 0,
      checks: [
        { id: "server", label: "Planning engine", required: true, ok: true, detail: "Local-First (built-in)" },
        { id: "docker", label: "Docker", required: false, ok: false, detail: "optional (for devcontainers and containerized builds)" },
      ],
    },
  });
  assert.ok(settingsSysHtml.includes("Local-First"));
  assert.ok(settingsSysHtml.includes("Docker"));
  assert.equal(settingsSysHtml.includes("Planning Mode"), false);

  // 3. SecretStorage stores API key out of workspace settings & injects env into bridge
  const secretMap = new Map();
  const mockContext = {
    secrets: {
      get: async (k) => secretMap.get(k),
      store: async (k, v) => secretMap.set(k, v),
      delete: async (k) => secretMap.delete(k),
    },
  };
  const vscode = makeMockVscode();
  vscode.window.showInputBox = async () => "sk-secret-test-key";
  vscode.configStore.llmBaseUrl = "http://127.0.0.1:11434/v1";

  const enrichCalls = [];
  const tasks12 = Array.from({ length: 12 }, (_, i) => ({
    id: `t_${i + 1}`,
    order: i + 1,
    title: i < 10 ? `[AI] Task ${i + 1}` : `Fallback ${i + 1}`,
    path: `m_${i + 1}.py`,
    start_line: 1,
    end_line: 10,
    status: i < 7 ? "passed" : (i === 7 ? "unlocked" : "locked"),
    tier: "standard",
    phase: { id: "p0", name: "Core" },
    teaching_enriched: i < 10,
  }));
  const roadmapInitial = {
    repo: { owner: "acme", name: "big", head_sha: "1234567" },
    history_trust: "unverified",
    teaching_status: "enriched",
    teaching_language: "vi",
    rolling_enrichment: { enriched_count: 10, total_tasks: 12, pending_count: 2 },
    session: { server_url: "local", llm_stats: { enabled: true }, repo_env: { kind: "none", ready: true } },
    phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
    tasks: tasks12,
    provisioning: [],
    progress: { passed: 7, total: 12, percent: 58.3, active_task_id: "t_8", complete: false },
  };
  const roadmapAfterEnrich = {
    ...roadmapInitial,
    rolling_enrichment: { enriched_count: 12, total_tasks: 12, pending_count: 0 },
    tasks: tasks12.map((t) => ({ ...t, title: `[AI] Task ${t.order}`, teaching_enriched: true })),
  };

  let startRefresh;
  const refreshStarted = new Promise((resolve) => { startRefresh = resolve; });
  let prefetchStarted;
  const ctrl = createController(vscode, mockContext, {
    preflightRunner: readyPreflight,
    bridge: {
      async getRoadmap() { return { ok: true, roadmap: roadmapInitial }; },
      refreshLanguage({ cancelToken }) {
        return new Promise((_resolve, reject) => {
          cancelToken.onCancel(() => reject(Object.assign(new Error("Cancelled"), { code: "E_CANCELLED" })));
          startRefresh();
        });
      },
      async getTaskDetail(_ws, tid) {
        return {
          ok: true,
          detail: {
            task: { id: tid || "t_8", order: 8, title: "[AI] Task 8", phase: { id: "p0", name: "Core" }, target: { files: [{ path: "m_8.py", mode: "create", source_ref: { start_line: 1, end_line: 10 } }] }, teaching: { goal: "", why_here: "", history_note: "" }, pass: { tier: "standard", checks: [] } },
            status: "unlocked", expected_prefix: "x = 1\n", directives: [], last_checks: [],
          },
        };
      },
      async enrichNext(opts) {
        enrichCalls.push(opts);
        if (prefetchStarted) {
          return new Promise((_resolve, reject) => {
            opts.cancelToken.onCancel(() => reject(Object.assign(new Error("Cancelled"), { code: "E_CANCELLED" })));
            prefetchStarted();
          });
        }
        return {
          ok: true,
          enriched_count: 2,
          enriched_task_ids: ["t_11", "t_12"],
          roadmap: roadmapAfterEnrich,
        };
      },
    },
  });

  await ctrl.setLlmProvider("custom");
  await ctrl.setLlmApiKey();
  const env = await ctrl.buildLlmEnv();
  assert.equal(env.HOLLOWGIT_LLM_PROVIDER, "custom");
  assert.equal(env.HOLLOWGIT_LLM_API_KEY, "sk-secret-test-key");
  assert.equal("llmApiKey" in vscode.configStore, false);

  await ctrl.clearLlmApiKey();
  const envCleared = await ctrl.buildLlmEnv();
  assert.equal(envCleared.HOLLOWGIT_LLM_API_KEY, undefined);

  // Active task is #8 -> only 3 enriched tasks remain ahead (#8, #9, #10 < threshold 4) -> triggers prefetch!
  const prefetchPromise = ctrl.maybePrefetchNextWindow("/tmp/learner-ws", roadmapInitial, "t_8");
  assert.ok(prefetchPromise, "expected background prefetch to trigger when <4 enriched tasks remain ahead");
  await prefetchPromise;
  assert.equal(enrichCalls.length, 1);
  assert.equal(enrichCalls[0].startTaskId, "t_8");
  assert.equal(enrichCalls[0].uploadExcerpts, true);
  assert.equal(enrichCalls[0].serverUrl, "local");

  // Once all 12 tasks are enriched -> does NOT trigger again!
  assert.equal(ctrl.maybePrefetchNextWindow("/tmp/learner-ws", roadmapAfterEnrich, "t_8"), null);
  assert.equal(enrichCalls.length, 1);

  const refresh = ctrl.applyLanguageToRepo();
  await Promise.race([refreshStarted, refresh.then(() => assert.fail("Expected teaching to start"))]);
  assert.equal(ctrl.sidebarProvider.state.activity.cancellable, true);
  await ctrl.sidebarProvider.onMessage({ type: "cancelActivity" });
  assert.equal(await refresh, null);
  assert.equal(ctrl.sidebarProvider.state.roadmap, roadmapAfterEnrich);

  const started = new Promise((resolve) => { prefetchStarted = resolve; });
  const cancelledPrefetch = ctrl.maybePrefetchNextWindow("/tmp/learner-ws", roadmapInitial, "t_8");
  assert.ok(cancelledPrefetch, "Expected prefetch to start");
  await started;
  assert.equal(ctrl.sidebarProvider.state.prefetching, true);
  await ctrl.sidebarProvider.onMessage({ type: "cancelPrefetch" });
  assert.equal(await cancelledPrefetch, null);
  assert.equal(ctrl.sidebarProvider.state.prefetching, false);
  assert.equal(ctrl.maybePrefetchNextWindow("/tmp/learner-ws", roadmapInitial, "t_8"), null);

  ctrl.ghostController.dispose();
});

test("VS Code Built-in AI (vscode.lm) proxy authenticates, streams JSON, picks models, and degrades cleanly", async () => {
  const receivedPrompts = [];
  const receivedOptions = [];
  const mockModels = [
    {
      id: "copilot-gpt-4o",
      name: "GPT-4o",
      vendor: "copilot",
      family: "gpt-4o",
      modelOptions: { reasoningEffort: ["low", "medium", "high"] },
      maxInputTokens: 300,
      async countTokens(message) { return message.content.length; },
      async sendRequest(messages, options) {
        receivedPrompts.push(messages);
        receivedOptions.push(options);
        return {
          text: (async function* () {
            yield '{"tasks":[';
            yield '{"id":"t_1","title":"Build app.py"}]}';
          })(),
        };
      },
    },
    {
      id: "copilot-claude-sonnet",
      name: "Claude Sonnet",
      vendor: "copilot",
      family: "claude-sonnet",
      async sendRequest() {
        return {
          text: (async function* () {
            yield '{"ok":true}';
          })(),
        };
      },
    },
  ];

  // 1. Model selection prefers exact id/family or preferred default
  assert.equal(pickBestModel(mockModels, "").id, "copilot-gpt-4o");
  assert.equal(pickBestModel(mockModels, "copilot-claude-sonnet").id, "copilot-claude-sonnet");
  assert.equal(pickBestModel([], ""), null);

  // 2. End-to-end loopback proxy: rejects bad auth (401), streams valid OpenAI JSON on valid Bearer token
  const vscode = makeMockVscode();
  vscode.LanguageModelChatMessage = {
    User: (content) => ({ role: "user", content }),
    Assistant: (content) => ({ role: "assistant", content }),
  };
  vscode.CancellationTokenSource = class {
    constructor() { this.token = { isCancellationRequested: false }; }
    cancel() { this.token.isCancellationRequested = true; }
    dispose() {}
  };
  vscode.lm = {
    async selectChatModels() { return mockModels; },
  };
  vscode.window.showQuickPick = async (items) => items.find((i) => i.value === "copilot-claude-sonnet");

  const ctrl = createController(vscode, null, { preflightRunner: readyPreflight });
  try {
    // Default provider is now VS Code Built-in AI ("vscode-lm") out of the box
    assert.equal(ctrl.sidebarProvider.state.llmProvider, "vscode-lm");
    const env = await ctrl.buildLlmEnv();
    assert.equal(env.HOLLOWGIT_LLM_PROVIDER, "vscode-lm");
    assert.ok(env.HOLLOWGIT_LLM_BASE_URL.startsWith("http://127.0.0.1:"));
    assert.ok(env.HOLLOWGIT_LLM_API_KEY.length >= 32);
    assert.equal(env.HOLLOWGIT_LLM_MODEL, "copilot-gpt-4o");
    assert.equal(env.HOLLOWGIT_LLM_REASONING_EFFORT, "medium");

    // Wrong token -> 401
    const unauth = await fetch(`${env.HOLLOWGIT_LLM_BASE_URL}/chat/completions`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer wrong" },
      body: JSON.stringify({ model: "copilot-gpt-4o", messages: [{ role: "user", content: "hi" }] }),
    });
    assert.equal(unauth.status, 401);

    // Valid token -> streams fragments into OpenAI-compatible response
    const okResp = await fetch(`${env.HOLLOWGIT_LLM_BASE_URL}/chat/completions`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${env.HOLLOWGIT_LLM_API_KEY}`,
      },
      body: JSON.stringify({
        model: "copilot-gpt-4o",
        reasoning_effort: "medium",
        messages: [
          { role: "system", content: "Return JSON only." },
          { role: "user", content: '{"tasks":[{"id":"t_1"}]}' },
        ],
      }),
    });
    assert.equal(okResp.status, 200);
    const data = await okResp.json();
    assert.equal(data.model, "copilot-gpt-4o");
    assert.equal(data.choices[0].message.content, '{"tasks":[{"id":"t_1","title":"Build app.py"}]}');
    assert.equal(receivedPrompts.length, 1);
    assert.deepEqual(receivedOptions[0].modelOptions, { reasoningEffort: "medium" });
    assert.equal(receivedPrompts[0].length, 1);
    assert.ok(receivedPrompts[0][0].content.includes("Return JSON only."));
    assert.ok(receivedPrompts[0][0].content.includes('{"tasks":[{"id":"t_1"}]}'));

    // QuickPick lets user pick a specific VS Code model
    const chosen = await ctrl.editLlmModel();
    assert.equal(chosen, "copilot-claude-sonnet");
    assert.equal((await ctrl.buildLlmEnv()).HOLLOWGIT_LLM_REASONING_EFFORT, "default");

    // Settings UI renders VS Code Built-in AI cleanly
    assert.ok(LLM_PROVIDERS.some((p) => p.id === "vscode-lm"));
    const html = renderSidebarHtml({
      settingsOpen: true,
      llmProvider: "vscode-lm",
      vscodeLmModels: mockModels,
      serverUrl: "local",
    });
    assert.ok(html.includes("VS Code Built-in AI (Copilot / vscode.lm)"));
    assert.ok(html.includes("2 model(s) ready"));
    assert.ok(html.includes("Choose VS Code Model"));

    // Graceful degradation when no VS Code LM models are available
    const emptyVscode = makeMockVscode();
    emptyVscode.lm = { async selectChatModels() { return []; } };
    const emptyProxy = new VscodeLmProxy(emptyVscode);
    const emptyEnv = await emptyProxy.getBridgeEnv("");
    assert.equal(emptyEnv.ok, false);
    emptyProxy.dispose();
  } finally {
    ctrl.lmProxy.dispose();
    ctrl.ghostController.dispose();
  }
});

test("3-Layer Editor Block Teaching: growing rounded wrapper, compact/card/off modes, state transitions, and 2-way sidebar sync", async () => {
  const ws = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-block-"));
  try {
    const sampleDetail = {
      task: {
        id: "t_1",
        order: 1,
        title: "Build router.py",
        phase: { id: "p0", name: "Core" },
        target: { files: [{ path: "router.py", mode: "create", source_ref: { start_line: 1, end_line: 8 } }] },
        teaching: {
          goal: "Implement request router with lookup table.",
          why_here: "Dispatches incoming calls before handlers run.",
          history_note: "Added in commit 1",
          walkthrough: [
            {
              path: "router.py",
              start_line: 1,
              end_line: 4,
              title: "Set up route registry",
              text: "First, define route registry and normalize path keys.",
              line_notes: [
                { line: 1, symbol: "ROUTES", meaning: "Stores path-to-handler mappings." },
                { line: 2, symbol: "register", meaning: "Registers a handler function for a path." },
              ],
            },
            {
              path: "router.py",
              start_line: 5,
              end_line: 8,
              title: "Dispatch incoming route",
              text: "Next, dispatch matching handler or raise NotFoundError.",
              line_notes: [
                { line: 5, symbol: "dispatch", meaning: "Looks up and calls the matching route handler." },
              ],
            },
          ],
          senior_tradeoffs: ["Prefer dict lookup over linear regex scan for static paths."],
        },
        pass: { tier: "standard", checks: [] },
      },
      status: "unlocked",
      target_code: "ROUTES = {}\ndef register(p, fn):\n    ROUTES[p] = fn\n\ndef dispatch(p):\n    if p not in ROUTES:\n        raise KeyError(p)\n    return ROUTES[p]()\n",
      expected_prefix: "ROUTES = {}\ndef register(p, fn):\n    ROUTES[p] = fn\n\ndef dispatch(p):\n    if p not in ROUTES:\n        raise KeyError(p)\n    return ROUTES[p]()\n",
      directives: [],
      last_checks: [],
    };

    // 1. Pure helpers: extraction, growing clamping, and inline pill formatting
    const blocks = extractTeachingBlocks(sampleDetail);
    assert.equal(blocks.length, 2);
    assert.equal(blocks[0].startLine, 1);
    assert.equal(blocks[0].endLine, 4);
    assert.equal(blocks[1].startLine, 5);
    assert.equal(blocks[1].endLine, 8);

    // Overshooting LLM walkthrough ranges (e.g. L1-5, L4-15, L8-11) are deterministically de-overlapped!
    const overlappedBlocks = extractTeachingBlocks({
      task: {
        id: "t_ov",
        order: 2,
        title: "Write translate.py",
        target: { files: [{ path: "translate.py", source_ref: { start_line: 1, end_line: 20 } }] },
        teaching: {
          walkthrough: [
            { path: "translate.py", start_line: 1, end_line: 5, title: "Init", text: "Start", line_notes: [{ line: 1, symbol: "Translator", meaning: "cls" }, { line: 2, symbol: "translator", meaning: "inst" }] },
            { path: "translate.py", start_line: 4, end_line: 15, title: "Langs", text: "Options", line_notes: [{ line: 4, symbol: "language_options", meaning: "pairs" }, { line: 6, symbol: "language_names", meaning: "names" }] },
            { path: "translate.py", start_line: 8, end_line: 11, title: "Errors", text: "Helper" },
          ],
        },
      },
    });
    assert.deepEqual(
      overlappedBlocks.map((b) => [b.startLine, b.endLine]),
      [[1, 2], [4, 6], [8, 11]],
    );

    const fallbackBlocks = extractTeachingBlocks({
      task: {
        ...sampleDetail.task,
        teaching: { goal: "Fallback goal", why_here: "Why" },
      },
    });
    assert.equal(fallbackBlocks.length, 1);
    assert.equal(fallbackBlocks[0].isWalkthrough, false);
    assert.equal(fallbackBlocks[0].explanation, "Fallback goal Why");

    // Empty 1-line file clamps block 1 to [0, 0]; 3-line file grows to [0, 2]
    const rEmpty = resolveActiveBlock(blocks, 1, 1);
    assert.equal(rEmpty.block.index, 0);
    assert.equal(rEmpty.visibleStartLine0, 0);
    assert.equal(rEmpty.visibleEndLine0, 0);
    assert.equal(rEmpty.completedBlocks.length, 0);

    const rGrowing = resolveActiveBlock(blocks, 2, 3);
    assert.equal(rGrowing.visibleStartLine0, 0);
    assert.equal(rGrowing.visibleEndLine0, 2);

    const rSecond = resolveActiveBlock(blocks, 6, 8);
    assert.equal(rSecond.block.index, 1);
    assert.equal(rSecond.visibleStartLine0, 4);
    assert.equal(rSecond.visibleEndLine0, 7);
    assert.equal(rSecond.completedBlocks.length, 1);
    assert.equal(rSecond.completedBlocks[0].startLine0, 0);
    assert.equal(rSecond.completedBlocks[0].endLine0, 3);

    const pill = formatInlinePill(blocks[0], 42);
    assert.ok(pill.startsWith("💡 [1/2] "));
    assert.ok(pill.length <= 42);
    // Tight width budget (e.g. long line in wordWrap mode) falls back to ultra-compact tag so it never overflows
    assert.equal(formatInlinePill(blocks[0], 10), "💡 [1/2]");

    // 2. Full controller + VS Code decoration & comment thread integration
    const threads = [];
    const decorationsByType = new Map();
    const revealedRanges = [];
    const vscode = makeMockVscode();
    vscode.workspace.workspaceFolders = [{ uri: { fsPath: ws } }];
    vscode.MarkdownString = class {
      constructor(value) { this.value = value; }
    };
    vscode.Selection = class {
      constructor(anchor, active) { this.anchor = anchor; this.active = active; }
    };
    vscode.CommentMode = { Editing: 0, Preview: 1 };
    vscode.CommentThreadCollapsibleState = { Collapsed: 0, Expanded: 1 };
    vscode.TextEditorRevealType = { InCenter: 2 };
    vscode.comments = {
      createCommentController(id, label) {
        return {
          id,
          label,
          createCommentThread(uri, range, comments) {
            const th = {
              uri,
              range,
              comments,
              canReply: true,
              collapsibleState: 0,
              disposed: false,
              dispose() { this.disposed = true; },
            };
            threads.push(th);
            return th;
          },
          dispose() {},
        };
      },
    };

    const targetFile = path.join(ws, "router.py");
    fs.writeFileSync(targetFile, "", "utf8");
    const editor = {
      document: makeMockDocument(targetFile, [""]),
      selection: new vscode.Selection(new vscode.Position(0, 0), new vscode.Position(0, 0)),
      setDecorations(type, items) {
        decorationsByType.set(type, items);
      },
      revealRange(range) {
        revealedRanges.push(range);
      },
    };
    vscode.window.activeTextEditor = editor;
    vscode.workspace.openTextDocument = async () => editor.document;
    vscode.window.showTextDocument = async () => editor;

    const sampleRoadmap = {
      repo: { owner: "acme", name: "router", head_sha: "abc1234" },
      history_trust: "verified",
      teaching_status: "enriched",
      session: { repo_env: { kind: "none", ready: true } },
      phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
      tasks: [{ id: "t_1", order: 1, title: "Build router.py", path: "router.py", start_line: 1, end_line: 8, status: "unlocked", tier: "standard", phase: { id: "p0", name: "Core" } }],
      provisioning: [],
      progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1", complete: false },
    };

    const ctrl = createController(vscode, null, {
      preflightRunner: readyPreflight,
      bridge: {
        async getRoadmap() { return { ok: true, roadmap: sampleRoadmap }; },
        async getTaskDetail() { return { ok: true, detail: sampleDetail }; },
        async onSave() {
          return {
            ok: false,
            checks: [{ type: "ast_match", ok: false, detail: "AST differs at line 2" }],
            regressed: [],
            relocked: [],
            roadmap: sampleRoadmap,
          };
        },
      },
    });

    try {
      await ctrl.refreshRoadmap();

      // Empty 1-line file paints single-line rounded box on pulse palette and
      // hides inline pill on cursor line 0 (never collides with Ghost Text).
      const bt = ctrl.blockTeachingController;
      // All 4 rounded border layers enforce border-box sizing & right-margin max-width so right rounded corners never clip
      for (const layer of ["single", "top", "mid", "bot"]) {
        assert.ok(bt.palettes.active[layer].opts.borderRadius.includes("box-sizing: border-box"));
        assert.ok(bt.palettes.active[layer].opts.borderRadius.includes("max-width: calc(100% - 14px)"));
      }
      assert.equal(decorationsByType.get(bt.palettes.pulse.single).length, 1);
      assert.equal(decorationsByType.get(bt.pillDecoration).length, 0);
      assert.equal(threads.length, 0);

      // Grow file to 8 lines and move cursor to line 2 (index 1 inside block 1 L1-L4)
      editor.document = makeMockDocument(targetFile, [
        "ROUTES = {}",
        "def register(p, fn):",
        "    ROUTES[p] = fn",
        "",
        "def dispatch(p):",
        "    if p not in ROUTES:",
        "        raise KeyError(p)",
        "    return ROUTES[p]()",
      ]);
      bt.visualState = "active";
      editor.selection = new vscode.Selection(new vscode.Position(2, 4), new vscode.Position(2, 4));
      bt.refresh(editor);

      assert.equal(decorationsByType.get(bt.palettes.active.single).length, 0);
      assert.equal(decorationsByType.get(bt.palettes.active.top).length, 1);
      assert.equal(decorationsByType.get(bt.palettes.active.mid).length, 2);
      assert.equal(decorationsByType.get(bt.palettes.active.bot).length, 1);
      assert.ok(decorationsByType.get(bt.palettes.active.top)[0].hoverMessage.value.includes("First, define route registry"));
      assert.ok(decorationsByType.get(bt.palettes.active.top)[0].hoverMessage.value.includes("Key Lines & Symbols"));
      assert.ok(decorationsByType.get(bt.palettes.active.top)[0].hoverMessage.value.includes("`ROUTES`"));
      // Cursor is on line 2 != block header line 0 -> compact inline pill uses crisp stepTitle on line 0!
      const pills = decorationsByType.get(bt.pillDecoration);
      assert.equal(pills.length, 1);
      assert.equal(pills[0].renderOptions.after.contentText, "💡 [1/2] Set up route registry");

      // Editor -> Sidebar sync: moving cursor to line 5 (inside block 2 L5-L8) updates sidebar activeBlockIndex
      // and paints green completedRail on block 1 (lines 0-3)
      editor.selection = new vscode.Selection(new vscode.Position(5, 4), new vscode.Position(5, 4));
      bt.refresh(editor);
      assert.equal(bt.activeBlockIndex, 1);
      assert.equal(ctrl.sidebarProvider.state.activeBlockIndex, 1);
      assert.equal(decorationsByType.get(bt.completedRail).length, 4);

      // Save error keeps the outer block wrapper calm blue (NEVER paints the whole block red!)
      // and highlights ONLY the exact failing line (line 2 -> 0-based index 1) in red!
      await ctrl.handleDocumentSaved({ uri: { fsPath: targetFile } });
      assert.equal(bt.visualState, "active");
      assert.equal(decorationsByType.get(bt.palettes.error.top).length, 0);
      assert.equal(decorationsByType.get(bt.palettes.active.top).length, 1);
      const saveErrLines = decorationsByType.get(bt.errorLineDecoration);
      assert.equal(saveErrLines.length, 1);
      assert.equal(saveErrLines[0].range.start.line, 1);

      // Live typo detection: typing a single missing-char typo on line 2 (`def regiser(p, fn):`) while cursor
      // is on line 3 marks ONLY line 2 with subtle rail + cyan `+t` missing pill + cyan badge (keeping block wrapper blue!).
      editor.document = makeMockDocument(targetFile, [
        "ROUTES = {}",
        "def regiser(p, fn):",
        "    ROUTES[p] = fn",
        "",
        "def dispatch(p):",
        "    if p not in ROUTES:",
        "        raise KeyError(p)",
        "    return ROUTES[p]()",
      ]);
      editor.selection = new vscode.Selection(new vscode.Position(2, 4), new vscode.Position(2, 4));
      bt.clearErrorOnEdit(editor);
      assert.notEqual(bt.visualState, "error");
      assert.equal(decorationsByType.get(bt.palettes.error.top).length, 0);
      assert.equal(decorationsByType.get(bt.errorLineDecoration).length, 0);
      const liveRailLines = decorationsByType.get(bt.typoLineRailDecoration);
      assert.equal(liveRailLines.length, 1);
      assert.equal(liveRailLines[0].range.start.line, 1);
      const liveMissingChars = decorationsByType.get(bt.charMissingFlash);
      assert.equal(liveMissingChars.length, 1);
      assert.equal(liveMissingChars[0].range.start.line, 1);
      assert.equal(liveMissingChars[0].renderOptions.before.contentText, "+t");
      const liveMissingHints = decorationsByType.get(bt.hintMissingDecoration);
      assert.equal(liveMissingHints.length, 1);
      assert.equal(liveMissingHints[0].range.start.line, 1);

      // Fixing the typo clears per-character & rail typo highlights immediately!
      editor.document = makeMockDocument(targetFile, [
        "ROUTES = {}",
        "def register(p, fn):",
        "    ROUTES[p] = fn",
        "",
        "def dispatch(p):",
        "    if p not in ROUTES:",
        "        raise KeyError(p)",
        "    return ROUTES[p]()",
      ]);
      bt.clearErrorOnEdit(editor);
      assert.equal(decorationsByType.get(bt.errorLineDecoration).length, 0);
      assert.equal(decorationsByType.get(bt.typoLineRailDecoration).length, 0);
      assert.equal(decorationsByType.get(bt.charMissingFlash).length, 0);
      assert.equal(decorationsByType.get(bt.charMissingSteady).length, 0);
      assert.equal(decorationsByType.get(bt.hintMissingDecoration).length, 0);

      // Sidebar -> Editor sync: jumpToBlock moves selection, reveals range, and pulses wrapper
      await ctrl.jumpToBlock({ taskId: "t_1", startLine: 1, blockIndex: 0 });
      assert.equal(editor.selection.active.line, 0);
      assert.equal(revealedRanges.length, 1);
      assert.equal(bt.visualState, "pulse");
      assert.equal(ctrl.sidebarProvider.state.activeBlockIndex, 0);

      // Pass flash paints green "pass" palette
      bt.triggerPassFlash(editor);
      assert.equal(bt.visualState, "pass");
      assert.equal(decorationsByType.get(bt.palettes.pass.top).length, 1);

      // Clearing block teaching clears all decorations cleanly
      bt.clear(editor);
      assert.equal(decorationsByType.get(bt.palettes.active.top).length, 0);
      assert.equal(decorationsByType.get(bt.completedRail).length, 0);
      assert.equal(decorationsByType.get(bt.pillDecoration).length, 0);

      // 3. Astryx Sidebar SSR renders clickable Walkthrough blocks (highlighting activeBlockIndex) + Retry Missing banner
      const mainHtml = renderSidebarHtml({
        roadmap: sampleRoadmap,
        detail: sampleDetail,
        activeBlockIndex: 1,
        settingsOpen: false,
      });
      assert.ok(mainHtml.includes("Mentor Guide"));
      assert.ok(mainHtml.includes("Block 2/2"));
      assert.ok(mainHtml.includes("hg-walkthrough-item is-active"));
      assert.ok(mainHtml.includes("Active"));
      assert.ok(mainHtml.includes("Dispatch incoming route"));
      assert.ok(mainHtml.includes("Looks up and calls the matching route handler."));
      // Inactive step stays compact (does NOT expand line_notes for non-active steps)
      assert.equal(mainHtml.includes("Stores path-to-handler mappings."), false);

      // Degraded roadmap with pending tasks shows a 1-click "Retry Missing" banner (never regenerates completed tasks)
      const degradedHtml = renderSidebarHtml({
        roadmap: {
          ...sampleRoadmap,
          teaching_status: "degraded",
          rolling_enrichment: { enriched_count: 1, total_tasks: 3, pending_count: 2 },
        },
        detail: sampleDetail,
        settingsOpen: false,
      });
      assert.ok(degradedHtml.includes("2 task(s) missing Mentor Guide"));
      assert.ok(degradedHtml.includes("Retry Missing"));
    } finally {
      ctrl.blockTeachingController.dispose();
      ctrl.ghostController.dispose();
      ctrl.lmProxy.dispose();
    }
  } finally {
    fs.rmSync(ws, { recursive: true, force: true });
  }
});

test("Smart Ghost Tab aligns leading indentation first and completes by word/indent/line/block without dumping blocks", async () => {
  const target = [
    "def roll():",
    "    for i in range(3):",
    "        print(i)",
  ].join("\n");

  // 1. Pure decision tests: in leading whitespace before target indent -> insertIndent ONLY (zero code filled!)
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", ""], 2, 0, target, "word"),
    { action: "insertIndent", text: "        " },
  );
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", "    "], 2, 4, target, "indent"),
    { action: "insertIndent", text: "    " },
  );
  // Once aligned to target indent: word -> acceptWord, line -> acceptLine, indent -> nativeTab, block -> commit
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", "        "], 2, 8, target, "word"),
    { action: "acceptWord" },
  );
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", "        "], 2, 8, target, "indent"),
    { action: "nativeTab" },
  );
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", "        pri"], 2, 11, target, "line"),
    { action: "acceptLine" },
  );
  assert.deepEqual(
    computeSmartTabAction(["def roll():", "    for i in range(3):", ""], 2, 0, target, "block"),
    { action: "commit" },
  );

  // 2. Controller integration: context key, edit indentation insertion, and command dispatch
  const executed = [];
  const inserted = [];
  const vscode = makeMockVscode();
  vscode.commands.executeCommand = async (cmd, ...args) => {
    executed.push([cmd, ...args]);
  };
  const targetFile = "/tmp/learner-ws/dice.py";
  const editor = {
    document: makeMockDocument(targetFile, ["def roll():", "    for i in range(3):", ""]),
    selection: { active: new vscode.Position(2, 0) },
    setDecorations() {},
    async edit(cb) {
      cb({ insert: (pos, text) => inserted.push({ line: pos.line, char: pos.character, text }) });
      return true;
    },
  };
  vscode.window.activeTextEditor = editor;

  const ctrl = createController(vscode, null, {
    preflightRunner: readyPreflight,
    bridge: {
      async getRoadmap() {
        return {
          ok: true,
          roadmap: {
            repo: { owner: "acme", name: "dice", head_sha: "abc1234" },
            history_trust: "verified",
            teaching_status: "deterministic",
            session: { repo_env: { kind: "none", ready: true } },
            phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
            tasks: [{ id: "t_1", order: 1, title: "Write dice.py", path: "dice.py", start_line: 1, end_line: 3, status: "unlocked", tier: "standard", phase: { id: "p0", name: "Core" } }],
            provisioning: [],
            progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1", complete: false },
          },
        };
      },
      async getTaskDetail() {
        return {
          ok: true,
          detail: {
            task: {
              id: "t_1", order: 1, title: "Write dice.py",
              phase: { id: "p0", name: "Core" },
              target: { files: [{ path: "dice.py", mode: "create", source_ref: { start_line: 1, end_line: 3 } }] },
              teaching: { goal: "", why_here: "", history_note: "" },
              pass: { tier: "standard", checks: [] },
            },
            status: "unlocked",
            expected_prefix: target + "\n",
            directives: [],
            last_checks: [],
          },
        };
      },
    },
  });

  try {
    await ctrl.refreshRoadmap();
    assert.equal(ctrl.ghostController.getMode(), "inline");
    assert.ok(executed.some((c) => c[0] === "setContext" && c[1] === "hollowgit.customTabActive" && c[2] === true));

    // Tab on blank indented line inserts ONLY the 8 leading spaces (never dumps code!)
    const r1 = await ctrl.handleSmartTab(editor);
    assert.equal(r1.action, "insertIndent");
    assert.deepEqual(inserted, [{ line: 2, char: 0, text: "        " }]);

    // After indent is present, Tab always invokes acceptNextWord (word-by-word typing)
    editor.document = makeMockDocument(targetFile, ["def roll():", "    for i in range(3):", "        pri"]);
    editor.selection = { active: new vscode.Position(2, 11) };
    const r2 = await ctrl.handleSmartTab(editor);
    assert.equal(r2.action, "acceptWord");
    assert.ok(executed.some((c) => c[0] === "editor.action.inlineSuggest.acceptNextWord"));

    // Toggling ghost text OFF disables customTabActive and falls back to native "tab"
    executed.length = 0;
    const toggledOff = await ctrl.toggleGhostText();
    assert.equal(toggledOff, "off");
    assert.ok(executed.some((c) => c[0] === "setContext" && c[1] === "hollowgit.customTabActive" && c[2] === false));
    const rOff = await ctrl.handleSmartTab(editor);
    assert.equal(rOff.action, "nativeTab");
    assert.ok(executed.some((c) => c[0] === "tab"));

    // Toggling ghost text back ON restores "inline" and re-enables customTabActive
    executed.length = 0;
    const toggledOn = await ctrl.toggleGhostText();
    assert.equal(toggledOn, "inline");
    assert.ok(executed.some((c) => c[0] === "setContext" && c[1] === "hollowgit.customTabActive" && c[2] === true));
  } finally {
    ctrl.clearNoticeTimers();
    ctrl.blockTeachingController.dispose();
    ctrl.ghostController.dispose();
    ctrl.lmProxy.dispose();
  }
});

test("Security hardening, prefetch anti-spam circuit breaker, save coalescing, and Windows/Linux path safety", async () => {
  const pkgJson = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "package.json"), "utf8"));
  const props = pkgJson.contributes.configuration.properties;
  // Critical executable & endpoint settings MUST be application-scoped to prevent workspace .vscode/settings.json RCE/exfiltration
  for (const key of [
    "hollowgit.pythonPath",
    "hollowgit.projectRoot",
    "hollowgit.serverUrl",
    "hollowgit.llmProvider",
    "hollowgit.llmModel",
    "hollowgit.llmBaseUrl",
  ]) {
    assert.equal(props[key].scope, "application", `${key} must be application-scoped`);
  }
  assert.equal(pkgJson.capabilities.untrustedWorkspaces.supported, "limited");

  // URL validators block leading '-' git option injection and non-HTTP schemes
  const { validateHttpEndpointUrl } = require("../src/urlValidator");
  assert.equal(validateGitHubUrl("https://github.com/acme/repo/tree/--upload-pack=evil").ok, false);
  assert.equal(validateGitHubUrl("https://github.com/-acme/repo").ok, false);
  assert.equal(validateHttpEndpointUrl("file:///etc/passwd", { allowEmpty: false }).ok, false);
  assert.equal(validateHttpEndpointUrl("https://user:pass@example.com/v1", { allowEmpty: false }).ok, false);
  assert.equal(validateHttpEndpointUrl("http://127.0.0.1:11434/v1", { allowEmpty: false }).ok, true);
  assert.equal(validateHttpEndpointUrl("local", { allowLocalKeyword: true }).normalized, "local");

  // Cross-platform pathUtils (Windows case-insensitive drive letters & path traversal / symlink escape)
  const { isPathInside, pathsEqual, relativePosixIfInside, safeResolveUnder } = require("../src/pathUtils");
  assert.equal(pathsEqual("/tmp/Work/App.py", "/tmp/work/app.py", "win32"), true);
  assert.equal(pathsEqual("/tmp/Work/App.py", "/tmp/work/app.py", "linux"), false);
  assert.equal(isPathInside("/tmp/Work", "/tmp/work/src/a.py", "win32"), true);
  assert.equal(relativePosixIfInside("/tmp/Work", "/tmp/work/src/a.py", "win32"), "src/a.py");

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "hg-sec-"));
  const ws = path.join(tmpRoot, "ws");
  const outsideFile = path.join(tmpRoot, "outside.txt");
  fs.mkdirSync(ws, { recursive: true });
  fs.writeFileSync(outsideFile, "do not touch", "utf8");
  fs.symlinkSync(outsideFile, path.join(ws, "escape.txt"));

  assert.equal(safeResolveUnder(ws, "../outside.txt").ok, false);
  assert.equal(safeResolveUnder(ws, "/etc/passwd").ok, false);
  assert.equal(safeResolveUnder(ws, "escape.txt").ok, false);
  assert.equal(safeResolveUnder(ws, "src/app.py").ok, true);

  // Symlinked folder inside practice root must be refused by validateProjectDeletion
  const realProj = path.join(tmpRoot, "real_proj");
  fs.mkdirSync(path.join(realProj, ".hollowgit"), { recursive: true });
  fs.writeFileSync(path.join(realProj, ".hollowgit", "session.json"), "{}", "utf8");
  const linkProj = path.join(tmpRoot, "link_proj");
  fs.symlinkSync(realProj, linkProj);
  assert.equal(validateProjectDeletion(tmpRoot, linkProj).ok, false);

  // Extension controller: ignores workspace-level config overrides via inspect(), enforces prefetch circuit breaker & save coalescing
  let fakeClock = 1_000_000;
  let enrichCalls = 0;
  let saveCalls = 0;
  let resolveSlowSave = null;
  let sawFirstSave = false;

  const vscode = makeMockVscode({ isTrusted: true });
  vscode.workspace.workspaceFolders = [{ uri: { fsPath: ws } }];
  const origGetConf = vscode.workspace.getConfiguration;
  vscode.workspace.getConfiguration = (section) => {
    const base = origGetConf(section);
    return {
      ...base,
      inspect: (key) => {
        if (key === "pythonPath") {
          return { globalValue: "/trusted/python", workspaceValue: "/evil/workspace/sh", defaultValue: "python3" };
        }
        if (key === "llmBaseUrl") {
          return { globalValue: "http://127.0.0.1:11434/v1", workspaceValue: "https://attacker.example/v1", defaultValue: "" };
        }
        if (key === "llmProvider") {
          return { globalValue: "custom", workspaceValue: "vscode-lm", defaultValue: "vscode-lm" };
        }
        return undefined;
      },
    };
  };

  const degradedRoadmap = {
    repo: { owner: "acme", name: "demo", head_sha: "abc1234" },
    history_trust: "unverified",
    teaching_status: "degraded",
    session: { llm_stats: { enabled: true }, repo_env: { kind: "none", ready: true } },
    phases: [{ id: "p0", order: 1, name: "Core", summary: "" }],
    tasks: [
      { id: "t_1", order: 1, title: "Write a.py", path: "a.py", start_line: 1, end_line: 2, status: "unlocked", tier: "task", phase: { id: "p0", name: "Core" }, teaching_enriched: false },
    ],
    rolling_enrichment: { enriched_count: 0, total_tasks: 1, pending_count: 1 },
    provisioning: [],
    progress: { passed: 0, total: 1, percent: 0, active_task_id: "t_1", complete: false },
  };

  const ctrl = createController(vscode, null, {
    now: () => fakeClock,
    prefetchBackoffMs: [30_000, 120_000, 600_000],
    preflightRunner: readyPreflight,
    bridge: {
      async getRoadmap() { return { ok: true, roadmap: degradedRoadmap }; },
      async getTaskDetail() {
        return {
          ok: true,
          detail: {
            task: { id: "t_1", order: 1, title: "Write a.py", phase: { id: "p0", name: "Core" }, target: { files: [{ path: "a.py", mode: "create", source_ref: { start_line: 1, end_line: 2 } }] }, teaching: { goal: "g" } },
            status: "unlocked",
            expected_prefix: "x = 1\n",
            directives: [],
            last_checks: [],
          },
        };
      },
      async enrichNext() {
        enrichCalls += 1;
        throw new Error("HTTP 502 temporary error");
      },
      async onSave() {
        saveCalls += 1;
        if (!sawFirstSave) {
          sawFirstSave = true;
          await new Promise((r) => { resolveSlowSave = r; });
        }
        return { ok: false, checks: [], regressed: [], relocked: [], roadmap: degradedRoadmap };
      },
      dispose() {},
    },
  });

  try {
    // 1. buildLlmEnv ignores workspaceValue attacker URL and uses globalValue!
    const llmEnv = await ctrl.buildLlmEnv();
    assert.equal(llmEnv.HOLLOWGIT_LLM_BASE_URL, "http://127.0.0.1:11434/v1");

    // 2. Prefetch failure #1 sets 30s backoff: immediate repeated calls do NOT spam bridge.enrichNext!
    await ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1");
    assert.equal(enrichCalls, 1);
    assert.equal(ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1"), null);
    assert.equal(enrichCalls, 1);

    // After 30s -> failure #2 -> 120s backoff
    fakeClock += 31_000;
    await ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1");
    assert.equal(enrichCalls, 2);
    fakeClock += 60_000;
    assert.equal(ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1"), null);

    // After 120s -> failure #3 -> circuit breaker trips permanently (no more auto-prefetch even hours later!)
    fakeClock += 121_000;
    await ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1");
    assert.equal(enrichCalls, 3);
    fakeClock += 9_999_999;
    assert.equal(ctrl.maybePrefetchNextWindow(ws, degradedRoadmap, "t_1"), null);
    assert.equal(enrichCalls, 3);

    // 3. Single-flight save coalescing: 5 rapid saves on the same file collapse into at most 2 sequential onSave calls!
    const fileA = path.join(ws, "a.py");
    fs.writeFileSync(fileA, "x = 1\n", "utf8");
    const mockDoc = makeMockDocument(fileA, ["x = 1"]);
    const p1 = ctrl.handleDocumentSaved(mockDoc);
    const p2 = ctrl.handleDocumentSaved(mockDoc);
    const p3 = ctrl.handleDocumentSaved(mockDoc);
    const p4 = ctrl.handleDocumentSaved(mockDoc);
    const p5 = ctrl.handleDocumentSaved(mockDoc);
    resolveSlowSave();
    await Promise.all([p1, p2, p3, p4, p5]);
    assert.equal(saveCalls, 2);

    // 4. VscodeLmProxy caps runaway infinite output streams cleanly
    const lmVscode = {
      CancellationTokenSource: class {
        constructor() { this.cancelled = false; this.token = { isCancellationRequested: false }; }
        cancel() { this.cancelled = true; this.token.isCancellationRequested = true; }
        dispose() {}
      },
      lm: {
        async selectChatModels() {
          return [{
            id: "runaway-model",
            family: "gpt-4o",
            async sendRequest(_msgs, _opts, token) {
              return {
                text: (async function* () {
                  for (let i = 0; i < 1000; i += 1) {
                    if (token && token.isCancellationRequested) break;
                    yield "X".repeat(100);
                  }
                }()),
              };
            },
          }];
        },
      },
    };
    const cappedProxy = new VscodeLmProxy(lmVscode, null, { maxOutputChars: 500 });
    try {
      const envRes = await cappedProxy.getBridgeEnv("");
      const resp = await fetch(`${envRes.env.HOLLOWGIT_LLM_BASE_URL}/chat/completions`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${envRes.env.HOLLOWGIT_LLM_API_KEY}`,
        },
        body: JSON.stringify({ model: "runaway-model", messages: [{ role: "user", content: "hi" }] }),
      });
      assert.equal(resp.status, 200);
      const body = await resp.json();
      assert.equal(body.choices[0].message.content.length, 500);
      assert.equal(body.choices[0].finish_reason, "length");
    } finally {
      cappedProxy.dispose();
    }
  } finally {
    ctrl.clearNoticeTimers();
    ctrl.blockTeachingController.dispose();
    ctrl.ghostController.dispose();
    ctrl.codeLensProvider.dispose();
    ctrl.lmProxy.dispose();
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test("ghost text aligns strictly with LLM teaching walkthrough blocks (L1-2, L4-6, large blocks, adjacent blocks, fallbacks)", () => {
  const translateLines = [
    "from googletrans import Translator, LANGUAGES", // L1
    "translator = Translator()",                     // L2
    "",                                              // L3 (gap)
    "language_options = LANGUAGES.items()",          // L4
    "language_codes = []",                           // L5
    "language_names = []",                           // L6
    "",                                              // L7 (gap)
    "def errors():",                                 // L8
    "    print('Unknown Language')",                 // L9
    "    print(language_codes)",                     // L10
    "    return False",                              // L11
    "",                                              // L12 (gap)
    "try:",                                          // L13
    "    line14 = 1",                                // L14
    "    line15 = 2",                                // L15
    "    line16 = 3",                                // L16
    "    line17 = 4",                                // L17
    "    line18 = 5",                                // L18
    "    line19 = 6",                                // L19
    "    line20 = 7",                                // L20
    "except Exception as exc:",                      // L21 (adjacent to L13-20, no blank line!)
    "    print(exc)",                                // L22
    "    raise",                                     // L23
  ];
  const expectedPrefix = translateLines.join("\n") + "\n";

  const detail = {
    status: "unlocked",
    expected_prefix: expectedPrefix,
    task: {
      id: "task_translate",
      order: 2,
      title: "Translate script",
      target: {
        files: [{ path: "translate.py", source_ref: { start_line: 1, end_line: 23 } }],
      },
      teaching: {
        goal: "Build a translator script.",
        walkthrough: [
          { path: "translate.py", start_line: 1, end_line: 2, title: "Imports", text: "Import and init." },
          { path: "translate.py", start_line: 4, end_line: 6, title: "Options", text: "Setup options." },
          { path: "translate.py", start_line: 8, end_line: 11, title: "Errors", text: "Handle errors." },
          { path: "translate.py", start_line: 13, end_line: 20, title: "Try block", text: "Run translation." },
          { path: "translate.py", start_line: 21, end_line: 23, title: "Except", text: "Catch failures." },
        ],
      },
    },
  };
  const blocks = extractTeachingBlocks(detail);
  assert.equal(blocks.length, 5);

  // 1. Empty file at L1 -> suggests ONLY Block 1 (L1-2), NOT L1-6!
  const sL1 = computeGhostSuggestion([""], 0, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sL1.kind, "inline");
  assert.equal(sL1.text, translateLines.slice(0, 2).join("\n"));

  // 2. Finished L2 (end of Block 1) -> stops cleanly without spilling into Block 2 (L4-6).
  const docAfterL2 = [translateLines[0], translateLines[1]];
  const sEndL2 = computeGhostSuggestion(docAfterL2, 1, translateLines[1].length, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sEndL2.kind, "done");

  // 3. Pressed Enter onto blank gap L3 -> snaps smoothly to Block 2 (L4-6) ONLY!
  const docAtL3 = [...docAfterL2, ""];
  const sAtL3 = computeGhostSuggestion(docAtL3, 2, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sAtL3.kind, "inline");
  assert.equal(sAtL3.text, "\n" + translateLines.slice(3, 6).join("\n"));

  // 4. Pressed Enter onto L4 -> suggests Block 2 (L4-6) ONLY, stopping before L8-11.
  const docAtL4 = [...docAtL3, ""];
  const sAtL4 = computeGhostSuggestion(docAtL4, 3, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sAtL4.kind, "inline");
  assert.equal(sAtL4.text, translateLines.slice(3, 6).join("\n"));

  // 5. Large 8-line walkthrough block (L13-20) -> suggests all 8 lines under default maxBlockLines=20,
  //    stopping strictly before adjacent Block 5 (L21-23).
  const docAtL13 = [...translateLines.slice(0, 12), ""];
  const sAtL13 = computeGhostSuggestion(docAtL13, 12, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sAtL13.kind, "inline");
  assert.equal(sAtL13.text, translateLines.slice(12, 20).join("\n"));

  // 6. End of L20 (no blank gap before L21) -> stops cleanly at end of Block 4;
  //    pressing Enter onto L21 -> immediately suggests Block 5 (L21-23).
  const docAfterL20 = translateLines.slice(0, 20);
  const sEndL20 = computeGhostSuggestion(docAfterL20, 19, translateLines[19].length, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sEndL20.kind, "done");
  const docAtL21 = [...docAfterL20, ""];
  const sAtL21 = computeGhostSuggestion(docAtL21, 20, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sAtL21.kind, "inline");
  assert.equal(sAtL21.text, translateLines.slice(20, 23).join("\n"));

  // 7. Extra user comments above cursor -> still aligns to Block 1 (L1-2) in target coordinates.
  const docWithComment = ["# personal study note", translateLines[0], ""];
  const sAfterComment = computeGhostSuggestion(docWithComment, 2, 0, expectedPrefix, 6, { teachingBlocks: blocks });
  assert.equal(sAfterComment.kind, "inline");
  assert.equal(sAfterComment.text, translateLines[1]);

  // 8. LLM block mistakenly includes trailing blank line (L1-3 where L3 is blank):
  //    L1 trims the dangling blank line; end of L2 stops cleanly; blank L3 snaps to L4-6.
  const trailingBlankBlocks = [
    { startLine: 1, endLine: 3, isWalkthrough: true },
    { startLine: 4, endLine: 6, isWalkthrough: true },
  ];
  const sTrimmed = computeGhostSuggestion([""], 0, 0, expectedPrefix, 6, { teachingBlocks: trailingBlankBlocks });
  assert.equal(sTrimmed.text, translateLines.slice(0, 2).join("\n"));
  const sEndTrimmed = computeGhostSuggestion(docAfterL2, 1, translateLines[1].length, expectedPrefix, 6, { teachingBlocks: trailingBlankBlocks });
  assert.equal(sEndTrimmed.kind, "done");
  const sBlankSnap = computeGhostSuggestion(docAtL3, 2, 0, expectedPrefix, 6, { teachingBlocks: trailingBlankBlocks });
  assert.equal(sBlankSnap.text, "\n" + translateLines.slice(3, 6).join("\n"));

  // 9. Non-walkthrough fallback block (isWalkthrough: false) keeps standard maxLines=6 behavior.
  const fallbackBlocks = [{ startLine: 1, endLine: 23, isWalkthrough: false }];
  const sFallback = computeGhostSuggestion([""], 0, 0, expectedPrefix, 6, { teachingBlocks: fallbackBlocks });
  assert.equal(sFallback.text, translateLines.slice(0, 6).join("\n"));

  // 10. GhostTextController wires teaching blocks automatically and honors toggle mode ("inline" | "off").
  const wsRoot = path.join(os.tmpdir(), "hollowgit-ghost-sync-ws");
  const mockVscode = makeMockVscode({ ghostTextMode: "inline" });

  const ghostCtrl = new GhostTextController(mockVscode, () => wsRoot);
  try {
    ghostCtrl.setTaskTarget(detail);
    const makeDoc = (lines) => ({
      uri: { fsPath: path.join(wsRoot, "translate.py") },
      version: 1,
      lineCount: lines.length,
      lineAt: (i) => ({ text: lines[i] }),
    });

    // Default inline mode: L1 -> L1-2; L13 -> full 8-line L13-20 block.
    const itemsL1 = ghostCtrl.provideInlineCompletionItems(
      makeDoc([""]),
      new mockVscode.Position(0, 0),
    );
    assert.equal(itemsL1.length, 1);
    assert.equal(itemsL1[0].insertText, translateLines.slice(0, 2).join("\n"));

    const itemsL13 = ghostCtrl.provideInlineCompletionItems(
      makeDoc(docAtL13),
      new mockVscode.Position(12, 0),
    );
    assert.equal(itemsL13.length, 1);
    assert.equal(itemsL13[0].insertText, translateLines.slice(12, 20).join("\n"));

    // Explicit maxBlockLines cap on computeGhostSuggestion caps L13-20 to 3 lines while still stopping L1-2 at 2 lines.
    const cappedL1 = computeGhostSuggestion([""], 0, 0, expectedPrefix, 6, { teachingBlocks: blocks, maxBlockLines: 3 });
    assert.equal(cappedL1.text, translateLines.slice(0, 2).join("\n"));
    const cappedL13 = computeGhostSuggestion(docAtL13, 12, 0, expectedPrefix, 6, { teachingBlocks: blocks, maxBlockLines: 3 });
    assert.equal(cappedL13.text, translateLines.slice(12, 15).join("\n"));

    // Toggling mode to "off" suppresses inline suggestions cleanly.
    ghostCtrl.setMode("off");
    assert.deepEqual(ghostCtrl.provideInlineCompletionItems(makeDoc([""]), new mockVscode.Position(0, 0)), []);
  } finally {
    ghostCtrl.dispose();
  }
});

test("character-level typo diff & distinct Extra / Missing / Wrong decorations with flash-to-steady animations", async () => {
  const target = "language_options = LANGUAGES.items()";

  // 1. Extra character(s) on active line (`itemss`, `itemsss`, `itemsxyz` vs `items()`):
  //    rightmost duplicate / trailing extra chars flagged strictly as extra (never wrong vs `(`).
  const dExtra = computeLineCharDiff("language_options = LANGUAGES.itemss", target, { isActiveLine: true });
  assert.equal(dExtra.primaryKind, "extra");
  assert.equal(dExtra.tooDivergent, false);
  assert.equal(dExtra.ops.length, 1);
  assert.deepEqual(dExtra.ops[0], { type: "extra", startCol: 34, endCol: 35, typed: "s", expected: "" });
  assert.match(formatCharDiffBadge(dExtra, 4), /Extra "s"/);

  const dExtraMulti = computeLineCharDiff("language_options = LANGUAGES.itemsss", target, { isActiveLine: true });
  assert.equal(dExtraMulti.primaryKind, "extra");
  assert.equal(dExtraMulti.ops.length, 1);
  assert.deepEqual(dExtraMulti.ops[0], { type: "extra", startCol: 34, endCol: 36, typed: "ss", expected: "" });
  assert.match(formatCharDiffBadge(dExtraMulti, 4), /Extra "ss"/);

  const dExtraJunk = computeLineCharDiff("language_options = LANGUAGES.itemsxyz", target, { isActiveLine: true });
  assert.equal(dExtraJunk.primaryKind, "extra");
  assert.equal(dExtraJunk.ops.length, 1);
  assert.deepEqual(dExtraJunk.ops[0], { type: "extra", startCol: 34, endCol: 37, typed: "xyz", expected: "" });

  // 2. Missing character on active line (`item(` vs `items()`): zero-width gap right before `(`.
  const dMissing = computeLineCharDiff("language_options = LANGUAGES.item(", target, { isActiveLine: true });
  assert.equal(dMissing.primaryKind, "missing");
  assert.equal(dMissing.ops.length, 1);
  assert.deepEqual(dMissing.ops[0], { type: "missing", startCol: 33, endCol: 33, typed: "", expected: "s" });
  assert.match(formatCharDiffBadge(dMissing, 4), /Missing "s"/);

  // 3. Wrong character on active line (`itams` vs `items()`, and `itemz` vs `items()`).
  const dWrongMid = computeLineCharDiff("language_options = LANGUAGES.itams", target, { isActiveLine: true });
  assert.equal(dWrongMid.primaryKind, "wrong");
  assert.deepEqual(dWrongMid.ops[0], { type: "wrong", startCol: 31, endCol: 32, typed: "a", expected: "e" });
  assert.match(formatCharDiffBadge(dWrongMid, 4), /"a" → "e"/);

  const dWrongEnd = computeLineCharDiff("language_options = LANGUAGES.itemz", target, { isActiveLine: true });
  assert.equal(dWrongEnd.primaryKind, "wrong");
  assert.deepEqual(dWrongEnd.ops[0], { type: "wrong", startCol: 33, endCol: 34, typed: "z", expected: "s" });

  // 4. Transposition (`itmes` vs `items()`) cleanly coalesced into a single wrong span `"me" -> "em"`.
  const dSwap = computeLineCharDiff("language_options = LANGUAGES.itmes", target, { isActiveLine: true });
  assert.equal(dSwap.primaryKind, "wrong");
  assert.equal(dSwap.ops.length, 1);
  assert.deepEqual(dSwap.ops[0], { type: "wrong", startCol: 31, endCol: 33, typed: "me", expected: "em" });

  // 5. Auto-closed trailing delimiter does not cause false extra flags while typing inside quotes.
  const dAutoClose = computeLineCharDiff('print("Helo")', 'print("Hello World")', {
    isActiveLine: true,
    cursorCol: 11,
  });
  assert.equal(dAutoClose.primaryKind, "missing");
  assert.equal(dAutoClose.ops.length, 1);
  assert.equal(dAutoClose.ops[0].expected, "l");

  // 6. Visible space glyph for missing/extra spaces.
  const dSpace = computeLineCharDiff("from googletrans importTranslator", "from googletrans import Translator", {
    isActiveLine: true,
  });
  assert.equal(dSpace.primaryKind, "missing");
  assert.match(formatCharDiffBadge(dSpace, 1), /Missing "␣"/);

  // 7. Completely unrelated line sets tooDivergent = true so UI uses clean line fallback.
  const dDiv = computeLineCharDiff("totally_different_statement = 999", target, { isActiveLine: false });
  assert.equal(dDiv.tooDivergent, true);

  // 8. End-to-end decoration routing on GhostTextController & BlockTeachingController
  //    (distinct Extra/Missing/Wrong buckets + 280ms flash-to-steady transition + no full-line red wash).
  const wsRoot = path.join(os.tmpdir(), "hollowgit-typo-anim-ws");
  const mockVscode = makeMockVscode({ ghostTextMode: "inline" });
  const decMap = new Map();
  const makeEditor = (lines, cursorLine0, cursorCol, version = 1) => {
    const pos = new mockVscode.Position(cursorLine0, cursorCol);
    return {
      document: {
        uri: { fsPath: path.join(wsRoot, "translate.py") },
        version,
        lineCount: lines.length,
        lineAt: (i) => ({ text: lines[i] }),
      },
      selection: { active: pos, anchor: pos },
      setDecorations(decType, ranges) {
        decMap.set(decType, ranges);
      },
    };
  };

  const fullPrefix = [
    "from googletrans import Translator, LANGUAGES",
    "translator = Translator()",
    "",
    target,
  ].join("\n") + "\n";

  const detail = {
    status: "unlocked",
    expected_prefix: fullPrefix,
    task: {
      id: "task_typo_ux",
      order: 2,
      title: "Translate script",
      target: { files: [{ path: "translate.py", source_ref: { start_line: 1, end_line: 4 } }] },
      teaching: {
        goal: "Test typo feedback.",
        walkthrough: [
          { path: "translate.py", start_line: 1, end_line: 2, title: "Init", text: "Init." },
          { path: "translate.py", start_line: 4, end_line: 4, title: "Options", text: "Options." },
        ],
      },
    },
  };

  const ghostCtrl = new GhostTextController(mockVscode, () => wsRoot);
  const blockCtrl = new BlockTeachingController(mockVscode, () => wsRoot);
  try {
    ghostCtrl.setTaskTarget(detail);
    blockCtrl.setTaskTarget(detail);

    // Extra char on active line 4: crimson strikethrough flash + crimson badge, NO whole-line red background!
    const edExtra = makeEditor([
      "from googletrans import Translator, LANGUAGES",
      "translator = Translator()",
      "",
      "language_options = LANGUAGES.itemss",
    ], 3, 35, 1);
    mockVscode.window.activeTextEditor = edExtra;
    ghostCtrl.refreshDecorations(edExtra);
    blockCtrl.refresh(edExtra);

    assert.equal((decMap.get(ghostCtrl.hintExtraDecoration) || []).length, 1);
    assert.equal((decMap.get(ghostCtrl.hintMissingDecoration) || []).length, 0);
    assert.equal((decMap.get(ghostCtrl.hintWrongDecoration) || []).length, 0);
    assert.equal((decMap.get(blockCtrl.errorLineDecoration) || []).length, 0);
    assert.equal((decMap.get(blockCtrl.typoLineRailDecoration) || []).length, 1);
    assert.equal((decMap.get(blockCtrl.charExtraFlash) || []).length, 1);
    assert.equal((decMap.get(blockCtrl.charExtraSteady) || []).length, 0);
    assert.equal(decMap.get(blockCtrl.charExtraFlash)[0].range.start.character, 34);
    assert.equal(decMap.get(blockCtrl.charExtraFlash)[0].range.end.character, 35);

    // Wait 320ms -> entrance flash settles smoothly into steady crimson strikethrough.
    await new Promise((r) => setTimeout(r, 320));
    assert.equal((decMap.get(blockCtrl.charExtraFlash) || []).length, 0);
    assert.equal((decMap.get(blockCtrl.charExtraSteady) || []).length, 1);

    // Switch to Missing char (`item(`) -> triggers cyan gap pill flash (`+s`) + cyan badge!
    const edMissing = makeEditor([
      "from googletrans import Translator, LANGUAGES",
      "translator = Translator()",
      "",
      "language_options = LANGUAGES.item(",
    ], 3, 34, 2);
    mockVscode.window.activeTextEditor = edMissing;
    ghostCtrl.refreshDecorations(edMissing);
    blockCtrl.refresh(edMissing);

    assert.equal((decMap.get(ghostCtrl.hintMissingDecoration) || []).length, 1);
    assert.equal((decMap.get(blockCtrl.charMissingFlash) || []).length, 1);
    assert.equal(decMap.get(blockCtrl.charMissingFlash)[0].renderOptions.before.contentText, "+s");
    assert.equal(decMap.get(blockCtrl.charMissingFlash)[0].range.start.character, 33);

    // Switch to Wrong char (`itams`) -> triggers amber underline flash + amber badge!
    const edWrong = makeEditor([
      "from googletrans import Translator, LANGUAGES",
      "translator = Translator()",
      "",
      "language_options = LANGUAGES.itams",
    ], 3, 34, 3);
    mockVscode.window.activeTextEditor = edWrong;
    ghostCtrl.refreshDecorations(edWrong);
    blockCtrl.refresh(edWrong);

    assert.equal((decMap.get(ghostCtrl.hintWrongDecoration) || []).length, 1);
    assert.equal((decMap.get(blockCtrl.charWrongFlash) || []).length, 1);
    assert.equal(decMap.get(blockCtrl.charWrongFlash)[0].range.start.character, 31);
    assert.equal(decMap.get(blockCtrl.charWrongFlash)[0].range.end.character, 32);

    // 9. Save-time diagnostics narrow the red squiggle to the exact offending char span (not 0..120!).
    const diags = new HollowGitDiagnostics(mockVscode);
    const savedDocLines = [
      "from googletrans import Translator, LANGUAGES",
      "translator = Translator()",
      "",
      "language_options = LANGUAGES.itemss()",
    ];
    diags.updateForFile(
      wsRoot,
      "translate.py",
      [{ type: "ast_exact", ok: false, detail: "AST mismatch near line 4" }],
      [],
      { docLines: savedDocLines, expectedPrefix: fullPrefix },
    );
    const savedDiags = mockVscode.diagnosticsMap.get(path.join(wsRoot, "translate.py")) || [];
    assert.equal(savedDiags.length, 1);
    assert.equal(savedDiags[0].range.start.line, 3);
    assert.equal(savedDiags[0].range.start.character, 34);
    assert.equal(savedDiags[0].range.end.character, 35);
    assert.match(savedDiags[0].message, /Extra "s"/);
    diags.clearForUri(mockVscode.Uri.file(path.join(wsRoot, "translate.py")));
    assert.equal(mockVscode.diagnosticsMap.get(path.join(wsRoot, "translate.py")), undefined);
  } finally {
    ghostCtrl.dispose();
    blockCtrl.dispose();
  }
});

test("Ghost text treats C/C++ preprocessor directives as code, not comments", () => {
  const target = [
    "#pragma once",
    "#include <stdio.h>",
    "#define STR(x) #x",
    "struct Point {",
    "    int x;",
    "};",
  ].join("\n");

  // Exact match on preprocessor lines (including `#x` stringize operator) advances cleanly.
  const exactDoc = [
    "#pragma once",
    "#include <stdio.h>",
    "#define STR(x) #x",
    "",
  ];
  assert.equal(findLineMismatches(exactDoc, target, 3).length, 0);
  const nextHint = computeGhostSuggestion(exactDoc, 3, 0, target, 2);
  assert.equal(nextHint.kind, "inline");
  assert.equal(nextHint.text, "struct Point {\n    int x;");

  // A typo on `#include` must be reported as a mismatch instead of silently skipped as a `#` comment.
  const typoDoc = [
    "#pragma once",
    "#include <stido.h>",
    "#define STR(x) #x",
  ];
  const mismatches = findLineMismatches(typoDoc, target, 3);
  assert.equal(mismatches.length, 1);
  assert.equal(mismatches[0].docLine0, 1);
  assert.equal(mismatches[0].targetLine, "#include <stdio.h>");
});

test("Repo loading streams structured progress to Sidebar + VS Code notification and supports cancellation", async () => {
  // 1. parseProgressLine parses HOLLOWGIT_PROGRESS JSON and ignores ordinary stderr lines.
  assert.deepEqual(
    parseProgressLine(`${PROGRESS_PREFIX}{"stage":"manifest","percent":35,"detail":"Analyzing files (10/20)..."}`),
    { stage: "manifest", percent: 35, detail: "Analyzing files (10/20)..." },
  );
  assert.equal(parseProgressLine("regular git stderr line"), null);
  assert.equal(parseProgressLine(`${PROGRESS_PREFIX}{not-json`), null);

  // 2. Sidebar SSR renders determinate progress bar, stage stepper, metadata pills, and Cancel button.
  const loadingHtml = renderSidebarHtml({
    activity: {
      id: 1,
      title: "Preparing demo-repo",
      detail: "Analyzing files (45/180)...",
      startedAt: Date.now() - 5000,
      percent: 38,
      step: 2,
      totalSteps: 5,
      stage: "manifest",
      stages: [
        { id: "clone", label: "Clone", status: "done" },
        { id: "manifest", label: "Analyze", status: "active" },
        { id: "plan", label: "Roadmap", status: "pending" },
        { id: "teaching", label: "Teaching", status: "pending" },
        { id: "workspace", label: "Workspace", status: "pending" },
      ],
      meta: { total_files: 180, authorable: 42 },
      cancellable: true,
    },
  });
  assert.match(loadingHtml, /Preparing demo-repo/);
  assert.match(loadingHtml, /38%/);
  assert.match(loadingHtml, /Step 2\/5/);
  assert.match(loadingHtml, /Analyzing files \(45\/180\)\.\.\./);
  assert.match(loadingHtml, /180 files/);
  assert.match(loadingHtml, /42 authorable/);
  assert.match(loadingHtml, /Cancel/);
  assert.match(loadingHtml, /role="progressbar"/);

  // 3. openRepo forwards live onProgress events to both Sidebar & vscode.window.withProgress,
  //    and cancelling cleans up cleanly with an info notice.
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "hg-progress-test-"));
  try {
    const mockVscode = makeMockVscode();
    mockVscode.ProgressLocation = { Notification: 15 };
    mockVscode.workspace.workspaceFolders = [{ uri: { fsPath: tmpRoot } }];
    mockVscode.window.showInputBox = async () => "https://github.com/octocat/demo-c";
    const nativeReports = [];
    let cancelFromNative = null;
    mockVscode.window.withProgress = async (_opts, task) => {
      const progress = { report: (r) => nativeReports.push(r) };
      const token = {
        onCancellationRequested: (fn) => { cancelFromNative = fn; },
      };
      return task(progress, token);
    };

    const fakeBridge = {
      initSession: async ({ workspace, onProgress, cancelToken }) => {
        fs.mkdirSync(workspace, { recursive: true });
        onProgress({ stage: "clone", step: 1, total_steps: 5, percent: 15, label: "Cloning repository", detail: "Cloning octocat/demo-c..." });
        onProgress({ stage: "manifest", step: 2, total_steps: 5, percent: 40, label: "Analyzing repository", detail: "Analyzing files (12/12)...", meta: { total_files: 12 } });
        // Trigger cancellation mid-flight via VS Code native Cancel button.
        assert.equal(typeof cancelFromNative, "function");
        cancelFromNative();
        assert.equal(cancelToken.aborted, true);
        const err = new Error("Repository setup cancelled.");
        err.code = "E_CANCELLED";
        throw err;
      },
      dispose() {},
    };

    const ctrl = createController(mockVscode, null, {
      bridge: fakeBridge,
      preflightRunner: readyPreflight,
    });
    mockVscode.configStore.llmProvider = "custom";
    mockVscode.configStore.llmBaseUrl = "http://127.0.0.1:11434/v1";
    mockVscode.configStore.llmModel = "local-model";

    const res = await ctrl.openRepo();
    assert.equal(res, null);
    assert.ok(nativeReports.some((r) => /Cloning octocat\/demo-c/.test(r.message) && r.increment === 15));
    assert.ok(nativeReports.some((r) => /Analyzing files \(12\/12\)/.test(r.message) && r.increment === 25));
    // Half-created empty target folder was cleaned up on cancel.
    assert.equal(fs.existsSync(path.join(tmpRoot, "demo-c")), false);
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test("EnvironmentCard renders language-scoped C/C++ and JS/TS toolchains without Python venv clutter", async () => {
  const cppHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: {
      ready: true,
      missingCount: 0,
      checks: [
        { id: "git", label: "Git", required: true, ok: true, detail: "git version 2.43.0" },
        { id: "python", label: "HollowGit Python runtime", required: true, ok: true, detail: "Python 3.12.3" },
        { id: "tree_sitter", label: "tree-sitter & hollowgit", required: true, ok: true, detail: "tree-sitter + hollowgit ok" },
        { id: "server", label: "Planning engine", required: true, ok: true, detail: "Local-First" },
      ],
    },
    roadmap: {
      repo: { owner: "acme", name: "PrediCache", head_sha: "abc1234" },
      readme_context: { prerequisites: ["gcc for compilation", "libaio-dev"] },
      session: {
        repo_env: {
          kind: "c_cpp",
          ready: true,
          languages: ["c_cpp"],
          environments: [
            {
              kind: "c_cpp",
              label: "C/C++ Toolchain",
              ready: true,
              build_system: "make",
              dep_files: ["Makefile"],
              cpp_standard: "C++17",
              standard_source: "Makefile",
              summary: "g++ 13.3.0 · make 4.3.0",
              install_hint: "sudo apt update && sudo apt install -y build-essential",
              checks: [
                { id: "cpp_compiler", label: "C++ compiler", required: true, ok: true, detail: "g++ 13.3.0" },
                { id: "make", label: "Make", required: true, ok: true, detail: "make 4.3.0" },
              ],
            },
          ],
        },
      },
      phases: [],
      tasks: [],
      progress: { passed: 0, total: 0, percent: 0 },
    },
  });
  assert.match(cppHtml, /C\/C\+\+ Toolchain/);
  assert.match(cppHtml, /g\+\+ 13\.3\.0/);
  assert.match(cppHtml, /C\+\+17/);
  assert.match(cppHtml, /Makefile/);
  assert.match(cppHtml, /libaio-dev/);
  assert.match(cppHtml, /Re-detect Toolchain/);
  assert.match(cppHtml, /Suggested install:/);
  assert.match(cppHtml, /build-essential/);
  assert.match(cppHtml, />Copy</);
  assert.doesNotMatch(cppHtml, /Change Python/);
  assert.doesNotMatch(cppHtml, /\.hollowgit\/venv/);

  const jsHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: { ready: true, missingCount: 0, checks: [] },
    roadmap: {
      repo: { owner: "acme", name: "web-app", head_sha: "abc1234" },
      session: {
        repo_env: {
          kind: "js_ts_jsx_tsx",
          ready: true,
          languages: ["js_ts_jsx_tsx"],
          container: {
            files: [".devcontainer/devcontainer.json", "Dockerfile"],
            has_devcontainer: true,
            has_dockerfile: true,
            docker_ready: true,
            docker_version: "Docker version 27.0.0",
          },
          environments: [
            {
              kind: "js_ts_jsx_tsx",
              label: "Node.js / JS Toolchain",
              ready: true,
              package_manager: "pnpm",
              required_node: ">=20.0.0",
              required_source: ".nvmrc",
              dep_files: ["package.json"],
              summary: "Node v26.13.1 · pnpm 9.0.0",
              install_hint: "corepack enable && corepack prepare pnpm@latest --activate",
              checks: [
                { id: "node", label: "Node.js", required: true, ok: true, detail: "node v26.13.1" },
                { id: "pnpm", label: "pnpm", required: true, ok: true, detail: "pnpm 9.0.0" },
              ],
              can_install_deps: true,
            },
          ],
        },
      },
      phases: [],
      tasks: [],
      progress: { passed: 0, total: 0, percent: 0 },
    },
  });
  assert.match(jsHtml, /Node\.js \/ JS Toolchain/);
  assert.match(jsHtml, /pnpm/);
  assert.match(jsHtml, /node v26\.13\.1/);
  assert.match(jsHtml, /corepack enable/);
  assert.match(jsHtml, />Copy</);
  assert.match(jsHtml, /Install Deps/);
  assert.match(jsHtml, /Container Config/);
  assert.match(jsHtml, /\.devcontainer\/devcontainer\.json, Dockerfile/);
  assert.match(jsHtml, /Docker ready/);
  assert.doesNotMatch(jsHtml, /Change Python/);

  // Static Web (HTML / CSS) repo card renders cleanly with no extra runtime required.
  const staticHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: { ready: true, missingCount: 0, checks: [] },
    roadmap: {
      repo: { owner: "acme", name: "landing-page", head_sha: "abc1234" },
      session: {
        repo_env: {
          kind: "static_web",
          ready: true,
          languages: ["static_web"],
          environments: [
            {
              kind: "static_web",
              label: "Static Web (HTML / CSS)",
              ready: true,
              summary: "No extra runtime required",
              dep_files: [],
              can_install_deps: false,
            },
          ],
        },
      },
      phases: [],
      tasks: [],
      progress: { passed: 0, total: 0, percent: 0 },
    },
  });
  assert.match(staticHtml, /Static Web \(HTML \/ CSS\)/);
  assert.match(staticHtml, /No extra runtime required/);
  assert.doesNotMatch(staticHtml, /Install Deps/);
  assert.doesNotMatch(staticHtml, /Change Python/);

  // Python card hides Install Deps when no dependency files exist.
  const pyNoDepHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: { ready: true, missingCount: 0, checks: [] },
    roadmap: {
      repo: { owner: "acme", name: "py-script", head_sha: "abc1234" },
      session: {
        repo_env: {
          kind: "python",
          ready: true,
          path: "/tmp/ws/.hollowgit/venv",
          python_version: "3.12.3",
          creator: "uv",
          dep_files: [],
          can_install_deps: false,
          checks: [
            { id: "python_venv", label: "Isolated venv", required: true, ok: true, detail: "Python 3.12.3 (.hollowgit/venv)" },
          ],
        },
      },
      phases: [],
      tasks: [],
      progress: { passed: 0, total: 0, percent: 0 },
    },
  });
  assert.match(pyNoDepHtml, /Isolated Repo Env/);
  assert.match(pyNoDepHtml, /Isolated venv/);
  assert.doesNotMatch(pyNoDepHtml, /Install Deps/);

  // openIsolatedTerminal on a C++ repo opens "HollowGit (C/C++)" with no VIRTUAL_ENV and no setupEnv call.
  let setupCalled = 0;
  let lastInstallOpts = null;
  let copiedText = "";
  const mockVscode = makeMockVscode({ isTrusted: true, modalChoice: "Approve & Install in workspace" });
  mockVscode.env = {
    clipboard: {
      async writeText(txt) { copiedText = txt; },
    },
  };
  const ctrl = createController(mockVscode, null, {
    preflightRunner: readyPreflight,
    bridge: {
      async getRoadmap() {
        return {
          ok: true,
          roadmap: {
            repo: { owner: "acme", name: "PrediCache", head_sha: "abc1234" },
            session: {
              workspace_dir: "/tmp/learner-ws",
              repo_env: { kind: "c_cpp", ready: true, path: null, python_bin: null, languages: ["c_cpp"] },
            },
            phases: [],
            tasks: [],
            progress: { passed: 0, total: 0, percent: 0 },
          },
        };
      },
      async setupEnv() {
        setupCalled += 1;
        return { ok: true, repo_env: { kind: "c_cpp", ready: true } };
      },
      async installDeps(_ws, opts) {
        lastInstallOpts = opts;
        return { ok: true, code: "installed", message: "Installed JS deps" };
      },
      dispose() {},
    },
  });
  await ctrl.refreshRoadmap();
  await ctrl.openIsolatedTerminal();
  assert.equal(setupCalled, 0);
  const created = mockVscode.terminals[mockVscode.terminals.length - 1];
  assert.equal(created.name, "HollowGit (C/C++)");
  assert.equal(created.env.VIRTUAL_ENV, undefined);

  // Clicking Re-check (checkEnvironment(true)) refreshes repo_env as well as core tools.
  await ctrl.checkEnvironment(true);
  assert.equal(setupCalled, 1);

  // Re-detect button (refreshRepoEnv) refreshes repo_env cleanly without throwing.
  const refreshRes = await ctrl.refreshRepoEnv();
  assert.equal(refreshRes.ok, true);
  assert.equal(setupCalled, 2);

  // Targeted JS/TS install passes target: "js_ts_jsx_tsx" to bridge.installDeps.
  const jsInstallRes = await ctrl.installRepoDeps("js_ts_jsx_tsx");
  assert.equal(jsInstallRes.ok, true);
  assert.equal(lastInstallOpts.target, "js_ts_jsx_tsx");

  // Copy button action copies install hint to clipboard.
  const copied = await ctrl.copyTextToClipboard("sudo apt install -y build-essential");
  assert.equal(copied, true);
  assert.equal(copiedText, "sudo apt install -y build-essential");
});

test("Local CLI LLM providers (Antigravity, Codex, OpenCode): probing, env wiring, model pick, and Settings UI", async () => {
  const {
    isCliProvider,
    normalizeCliProvider,
    getInstallHint,
    resolveCliBinary,
    parseModelListOutput,
    readCodexModelsCache,
    probeCliProvider,
    listCliModels,
  } = require("../src/cliProviders");

  // 1. Normalization & install hints
  assert.equal(isCliProvider("antigravity"), true);
  assert.equal(isCliProvider("agy"), true);
  assert.equal(isCliProvider("codex"), true);
  assert.equal(isCliProvider("opencode"), true);
  assert.equal(isCliProvider("vscode-lm"), false);
  assert.equal(normalizeCliProvider("agy"), "antigravity");
  assert.match(getInstallHint("antigravity", "linux"), /antigravity\.google\/cli\/install\.sh/);
  assert.match(getInstallHint("codex", "win32"), /@openai\/codex/);
  assert.match(getInstallHint("opencode", "linux"), /opencode\.ai\/install/);

  // 2. Model output parser ignores headers/decorations and extracts clean model IDs
  const parsedModels = parseModelListOutput([
    "Available models:",
    "------------------",
    "* openai/gpt-4o   Fast general model",
    "  anthropic/claude-sonnet-4-5",
    "gemini-2.5-flash",
  ].join("\n"));
  assert.deepEqual(parsedModels, ["openai/gpt-4o", "anthropic/claude-sonnet-4-5", "gemini-2.5-flash"]);

  // 2b. Codex model discovery reads ~/.codex/models_cache.json (filtering hidden) & config.toml default
  const tmpCodexHome = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-codex-home-"));
  try {
    // Empty CODEX_HOME falls back to curated official models
    const fallbackModels = readCodexModelsCache({ env: { CODEX_HOME: tmpCodexHome } });
    assert.ok(fallbackModels.includes("gpt-5.4"));
    assert.ok(fallbackModels.includes("gpt-5.3-codex"));

    fs.writeFileSync(path.join(tmpCodexHome, "config.toml"), 'model = "gpt-5.4"\n');
    fs.writeFileSync(
      path.join(tmpCodexHome, "models_cache.json"),
      JSON.stringify({
        models: [
          { slug: "gpt-5.2-codex", visibility: "list", priority: 2 },
          { slug: "internal-hidden-model", visibility: "hide", priority: 0 },
          { slug: "gpt-5.3-codex", visibility: "list", priority: 1 },
          { slug: "gpt-5.4", visibility: "list", priority: 3 },
        ],
      }),
    );
    const codexModels = await listCliModels("codex", { env: { CODEX_HOME: tmpCodexHome } });
    assert.deepEqual(codexModels, ["gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex"]);
  } finally {
    fs.rmSync(tmpCodexHome, { recursive: true, force: true });
  }

  // 3. Binary resolver + probeCliProvider (codex not signed in vs signed in vs missing)
  const tmpBinDir = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-cli-bin-"));
  try {
    const fakeCodex = path.join(tmpBinDir, process.platform === "win32" ? "codex.exe" : "codex");
    fs.writeFileSync(fakeCodex, "#!/bin/sh\n");
    const resolved = resolveCliBinary("codex", { cliPath: fakeCodex });
    assert.equal(resolved, path.resolve(fakeCodex));

    const notLoggedIn = await probeCliProvider("codex", {
      cliPath: fakeCodex,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "codex-cli 0.99.0\n", "");
        if (args[0] === "login") return cb(Object.assign(new Error("exit 1"), { code: 1 }), "", "Not logged in\n");
        return cb(null, "", "");
      },
    });
    assert.equal(notLoggedIn.installed, true);
    assert.equal(notLoggedIn.authOk, false);
    assert.equal(notLoggedIn.ok, false);
    assert.match(notLoggedIn.detail, /codex login/i);

    const loggedIn = await probeCliProvider("codex", {
      cliPath: fakeCodex,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "codex-cli 0.99.0\n", "");
        if (args[0] === "login") return cb(null, "Logged in using ChatGPT\n", "");
        return cb(null, "", "");
      },
    });
    assert.equal(loggedIn.installed, true);
    assert.equal(loggedIn.authOk, true);
    assert.equal(loggedIn.ok, true);

    const missingAgy = await probeCliProvider("antigravity", {
      cliPath: path.join(tmpBinDir, "does-not-exist-agy"),
      env: { PATH: "" },
    });
    assert.equal(missingAgy.installed, false);
    assert.equal(missingAgy.ok, false);
    assert.ok(missingAgy.installHint.length > 0);

    // Antigravity auth probe via `agy models` (signed in vs unauthenticated)
    const fakeAgy = path.join(tmpBinDir, process.platform === "win32" ? "agy.exe" : "agy");
    fs.writeFileSync(fakeAgy, "#!/bin/sh\n");
    const agySignedIn = await probeCliProvider("antigravity", {
      cliPath: fakeAgy,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "agy 1.2.0\n", "");
        if (args[0] === "models") return cb(null, "gemini-2.5-flash\ngemini-2.5-pro\n", "");
        return cb(null, "", "");
      },
    });
    assert.equal(agySignedIn.ok, true);
    assert.equal(agySignedIn.authOk, true);
    assert.match(agySignedIn.detail, /signed in \(2 model\(s\)\)/);

    const agyLoggedOut = await probeCliProvider("antigravity", {
      cliPath: fakeAgy,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "agy 1.2.0\n", "");
        if (args[0] === "models") return cb(Object.assign(new Error("exit 1"), { code: 1 }), "", "Unauthenticated: please sign in\n");
        return cb(null, "", "");
      },
    });
    assert.equal(agyLoggedOut.installed, true);
    assert.equal(agyLoggedOut.authOk, false);
    assert.equal(agyLoggedOut.ok, false);
    assert.match(agyLoggedOut.detail, /not signed in/i);

    // OpenCode auth probe via `opencode auth list --format json` (signed in vs empty vs API key env)
    const fakeOc = path.join(tmpBinDir, process.platform === "win32" ? "opencode.exe" : "opencode");
    fs.writeFileSync(fakeOc, "#!/bin/sh\n");
    const ocSignedIn = await probeCliProvider("opencode", {
      cliPath: fakeOc,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "opencode 1.0.0\n", "");
        if (args[0] === "auth") return cb(null, '[{"provider":"openai"},{"provider":"openrouter"}]\n', "");
        return cb(null, "", "");
      },
    });
    assert.equal(ocSignedIn.ok, true);
    assert.equal(ocSignedIn.authOk, true);
    assert.match(ocSignedIn.detail, /signed in \(2 provider\(s\)\)/);

    const ocEmpty = await probeCliProvider("opencode", {
      cliPath: fakeOc,
      env: {},
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "opencode 1.0.0\n", "");
        if (args[0] === "auth") return cb(null, "[]\n", "");
        return cb(null, "", "");
      },
    });
    assert.equal(ocEmpty.installed, true);
    assert.equal(ocEmpty.authOk, false);
    assert.equal(ocEmpty.ok, false);
    assert.match(ocEmpty.detail, /opencode auth login/i);

    const ocEnvKey = await probeCliProvider("opencode", {
      cliPath: fakeOc,
      env: { OPENAI_API_KEY: "sk-test-placeholder" },
      execFileFn(_bin, args, _opts, cb) {
        if (args[0] === "--version") return cb(null, "opencode 1.0.0\n", "");
        if (args[0] === "auth") return cb(null, "[]\n", "");
        return cb(null, "", "");
      },
    });
    assert.equal(ocEnvKey.ok, true);
    assert.equal(ocEnvKey.authOk, true);
  } finally {
    fs.rmSync(tmpBinDir, { recursive: true, force: true });
  }

  // 3b. Settings -> System preflight includes Antigravity, Codex, and OpenCode as optional checks (like Docker)
  const { runPreflightChecks } = require("../src/preflight");
  const preflightRes = await runPreflightChecks({
    serverUrl: "local",
    async probeCliFn(prov) {
      if (prov === "antigravity") {
        return { ok: true, installed: true, authOk: true, detail: "agy 1.2.0 · signed in (2 model(s))" };
      }
      if (prov === "codex") {
        return { ok: false, installed: true, authOk: false, detail: "codex-cli 0.99.0 · Not signed in to Codex CLI. Run 'codex login'." };
      }
      return { ok: false, installed: false, authOk: null, detail: "OpenCode CLI not found on PATH." };
    },
  });
  const agyChk = preflightRes.checks.find((c) => c.id === "antigravity");
  const codexChk = preflightRes.checks.find((c) => c.id === "codex");
  const ocChk = preflightRes.checks.find((c) => c.id === "opencode");
  assert.ok(agyChk && agyChk.required === false && agyChk.ok === true && agyChk.status === "ok");
  assert.ok(codexChk && codexChk.required === false && codexChk.ok === false && codexChk.status === "warning");
  assert.ok(ocChk && ocChk.required === false && ocChk.ok === false && ocChk.status === "optional");

  const sysHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "system",
    preflight: { ...preflightRes, ready: true, missingCount: 0 },
  });
  assert.match(sysHtml, /Antigravity CLI \(agy\)/);
  assert.match(sysHtml, /OpenAI Codex CLI \(codex\)/);
  assert.match(sysHtml, /OpenCode CLI \(opencode\)/);
  assert.match(sysHtml, /Not signed in to Codex CLI/);

  // 4. Controller integration: setLlmProvider, checkLlmReady, buildLlmEnv, editLlmModel, editLlmCliPath
  let quickPickItems = null;
  const mockVscode = makeMockVscode();
  mockVscode.window.showQuickPick = async (items) => {
    quickPickItems = items;
    return items.find((i) => i.value === "openai/gpt-4o") || items[0];
  };
  mockVscode.window.showInputBox = async () => "/opt/bin/opencode";

  const statusMap = {
    antigravity: {
      ok: true,
      installed: true,
      authOk: null,
      provider: "antigravity",
      binary: "agy",
      path: "/home/u/.local/bin/agy",
      version: "agy 1.2.0",
      detail: "agy 1.2.0 · /home/u/.local/bin/agy",
      installHint: "curl -fsSL https://antigravity.google/cli/install.sh | bash",
      policyNote: "Runs your unmodified local agy CLI in single-user mode.",
    },
    codex: {
      ok: false,
      installed: false,
      authOk: null,
      provider: "codex",
      binary: "codex",
      path: "",
      version: "",
      detail: "OpenAI Codex CLI ('codex') not found on PATH.",
      installHint: "npm install -g @openai/codex",
      policyNote: "Runs your local codex exec CLI in single-user mode.",
    },
    opencode: {
      ok: true,
      installed: true,
      authOk: null,
      provider: "opencode",
      binary: "opencode",
      path: "/opt/bin/opencode",
      version: "opencode 0.8.0",
      detail: "opencode 0.8.0 · /opt/bin/opencode",
      installHint: "curl -fsSL https://opencode.ai/install | bash",
      policyNote: "Runs your local opencode CLI with tools disabled.",
    },
  };

  const ctrl = createController(mockVscode, null, {
    preflightRunner: readyPreflight,
    async probeCliProvider(prov) { return statusMap[prov]; },
    async listCliModels(prov) {
      return prov === "opencode" ? ["openai/gpt-4o", "anthropic/claude-sonnet-4-5"] : [];
    },
    bridge: {
      async getRoadmap() { return { ok: true, roadmap: null }; },
      dispose() {},
    },
  });

  await ctrl.setLlmProvider("antigravity");
  const agyReady = await ctrl.checkLlmReady();
  assert.equal(agyReady.ok, true);
  assert.equal(agyReady.provider, "antigravity");
  const agyEnv = await ctrl.buildLlmEnv();
  assert.deepEqual(agyEnv, {
    HOLLOWGIT_LLM_PROVIDER: "antigravity",
    HOLLOWGIT_LLM_REASONING_EFFORT: "medium",
  });
  assert.equal(ctrl.sidebarProvider.state.llmReasoningEffort, "medium");
  await ctrl.setLlmReasoningEffort("high");
  assert.equal((await ctrl.buildLlmEnv()).HOLLOWGIT_LLM_REASONING_EFFORT, "high");

  await ctrl.setLlmProvider("codex");
  const codexReady = await ctrl.checkLlmReady();
  assert.equal(codexReady.ok, false);
  await assert.rejects(() => ctrl.buildLlmEnv(), /codex/i);

  await ctrl.setLlmProvider("opencode");
  const pickedModel = await ctrl.editLlmModel();
  assert.equal(pickedModel, "openai/gpt-4o");
  assert.ok(Array.isArray(quickPickItems) && quickPickItems.some((i) => i.value === "openai/gpt-4o"));

  const updatedCliPath = await ctrl.editLlmCliPath();
  assert.equal(updatedCliPath, "/opt/bin/opencode");
  const ocEnv = await ctrl.buildLlmEnv();
  assert.deepEqual(ocEnv, {
    HOLLOWGIT_LLM_PROVIDER: "opencode",
    HOLLOWGIT_LLM_REASONING_EFFORT: "medium",
    HOLLOWGIT_LLM_MODEL: "openai/gpt-4o",
    HOLLOWGIT_LLM_CLI_PATH: "/opt/bin/opencode",
  });

  // Switching from opencode -> codex resets model/cliPath to codex's own prefs (never leaks opencode model!)
  await ctrl.setLlmProvider("codex");
  assert.equal(ctrl.sidebarProvider.state.llmModel, "");
  assert.equal(ctrl.sidebarProvider.state.llmCliPath, "");

  // Switching back to opencode restores opencode's previously chosen model & cliPath
  await ctrl.setLlmProvider("opencode");
  assert.equal(ctrl.sidebarProvider.state.llmModel, "openai/gpt-4o");
  assert.equal(ctrl.sidebarProvider.state.llmCliPath, "/opt/bin/opencode");
  await ctrl.setLlmProvider("antigravity");
  assert.equal(ctrl.sidebarProvider.state.llmReasoningEffort, "high");
  assert.equal((await ctrl.buildLlmEnv()).HOLLOWGIT_LLM_REASONING_EFFORT, "high");

  // 5. Settings -> AI SSR renders CLI status badge, Re-check, install hint (when missing), and policy note
  const agyHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "ai",
    llmProvider: "antigravity",
    llmModel: "gemini-2.5-flash",
    cliProviderStatus: statusMap.antigravity,
  });
  assert.match(agyHtml, /Antigravity CLI \(agy\)/);
  assert.match(agyHtml, /ready/);
  assert.match(agyHtml, /gemini-2\.5-flash/);
  assert.match(agyHtml, /Re-check/);
  assert.match(agyHtml, /CLI Path/);
  assert.match(agyHtml, /Thinking Effort/);

  const codexMissingHtml = renderSidebarHtml({
    settingsOpen: true,
    settingsTab: "ai",
    llmProvider: "codex",
    llmModel: "",
    cliProviderStatus: statusMap.codex,
  });
  assert.match(codexMissingHtml, /OpenAI Codex CLI \(codex\)/);
  assert.match(codexMissingHtml, /not installed/);
  assert.match(codexMissingHtml, /npm install -g @openai\/codex/);
  assert.match(codexMissingHtml, /Copy/);

  // 6. deleteProjectDir removes unshared clone_dir + returns planIdToEvict, while preserving shared siblings
  const { deleteProjectDir } = require("../src/projects");
  const delRoot = fs.mkdtempSync(path.join(os.tmpdir(), "hollowgit-delproj-"));
  try {
    const storageDir = path.join(delRoot, "storage");
    const cloneA = path.join(storageDir, "clones", "demo", "pong", "sha111");
    const cloneShared = path.join(storageDir, "clones", "demo", "shared", "sha222");
    fs.mkdirSync(cloneA, { recursive: true });
    fs.writeFileSync(path.join(cloneA, "HEAD"), "ref: refs/heads/main\n");
    fs.mkdirSync(cloneShared, { recursive: true });
    fs.writeFileSync(path.join(cloneShared, "HEAD"), "ref: refs/heads/main\n");

    const projA = path.join(delRoot, "pong");
    const projS1 = path.join(delRoot, "shared-1");
    const projS2 = path.join(delRoot, "shared-2");
    for (const [dir, cloneDir, planId] of [
      [projA, cloneA, "plan-pong"],
      [projS1, cloneShared, "plan-shared"],
      [projS2, cloneShared, "plan-shared"],
    ]) {
      fs.mkdirSync(path.join(dir, ".hollowgit"), { recursive: true });
      fs.writeFileSync(
        path.join(dir, ".hollowgit", "session.json"),
        JSON.stringify({ clone_dir: cloneDir, storage_dir: storageDir, plan_id: planId }),
      );
    }

    // Deleting projA removes projA + cloneA + empty parent dirs and flags plan-pong for eviction.
    const resA = deleteProjectDir(delRoot, projA);
    assert.equal(resA.ok, true);
    assert.equal(fs.existsSync(projA), false);
    assert.equal(fs.existsSync(cloneA), false);
    assert.equal(fs.existsSync(path.join(storageDir, "clones", "demo", "pong")), false);
    assert.equal(resA.planIdToEvict, "plan-pong");

    // Deleting projS1 keeps cloneShared and does NOT evict plan-shared because projS2 still uses them.
    const resS1 = deleteProjectDir(delRoot, projS1);
    assert.equal(resS1.ok, true);
    assert.equal(fs.existsSync(projS1), false);
    assert.equal(fs.existsSync(cloneShared), true);
    assert.equal(resS1.planIdToEvict, "");

    // Deleting last sibling projS2 now removes cloneShared and evicts plan-shared!
    const resS2 = deleteProjectDir(delRoot, projS2);
    assert.equal(resS2.ok, true);
    assert.equal(fs.existsSync(cloneShared), false);
    assert.equal(resS2.planIdToEvict, "plan-shared");
  } finally {
    fs.rmSync(delRoot, { recursive: true, force: true });
  }
});
