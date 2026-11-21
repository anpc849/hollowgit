"use strict";

const fs = require("fs");
const path = require("path");
const { ClientBridge } = require("./bridge");
const { GhostTextController } = require("./ghostText");
const { RoadmapTreeProvider } = require("./roadmapView");
const { renderTaskHtml } = require("./taskPanel");
const { validateSourceInput } = require("./urlValidator");

function createController(vscode, context, bridgeOverride) {
  const cfg = vscode.workspace.getConfiguration("hollowgit");
  const storageDir = context && context.globalStorageUri ? context.globalStorageUri.fsPath : "";
  const bridge = bridgeOverride || new ClientBridge({
    pythonPath: cfg.get("pythonPath", "python3"),
    projectRoot: cfg.get("projectRoot", "") || path.resolve(__dirname, "..", ".."),
    storageDir,
  });

  function workspaceRoot() {
    const folders = vscode.workspace.workspaceFolders;
    if (!folders || !folders.length) return null;
    return folders[0].uri.fsPath;
  }

  const treeProvider = new RoadmapTreeProvider(vscode);
  const ghostController = new GhostTextController(vscode, workspaceRoot);
  const outputChannel = vscode.window.createOutputChannel
    ? vscode.window.createOutputChannel("HollowGit")
    : { appendLine() {}, show() {}, dispose() {} };
  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  statusBar.command = "hollowgit.showTask";
  statusBar.text = "HollowGit: Ready";
  statusBar.show();

  let currentTaskId = null;
  let taskPanel = null;
  let lastRoadmap = null;

  function updateStatusBar(roadmap) {
    if (!roadmap || !roadmap.progress) {
      statusBar.text = "HollowGit: No session";
      return;
    }
    const p = roadmap.progress;
    const mode = ghostController.getMode();
    const ghostTag = mode === "off" ? "" : ` · Ghost:${mode}`;
    statusBar.text = `HollowGit: ${p.passed}/${p.total} (${p.percent}%)${ghostTag}`;
  }

  async function syncGhostTarget(taskId) {
    const ws = workspaceRoot();
    if (!ws || !taskId) return null;
    try {
      const res = await bridge.getTaskDetail(ws, taskId);
      if (res && res.detail) {
        ghostController.setTaskTarget(res.detail);
        return res.detail;
      }
    } catch {
      // Ignore if session is not initialized yet.
    }
    return null;
  }

  async function refreshRoadmap() {
    const ws = workspaceRoot();
    if (!ws) return null;
    try {
      const res = await bridge.getRoadmap(ws);
      lastRoadmap = res.roadmap;
      treeProvider.setRoadmap(res.roadmap);
      updateStatusBar(res.roadmap);
      if (!currentTaskId && res.roadmap.progress) {
        currentTaskId = res.roadmap.progress.active_task_id;
      }
      if (currentTaskId) {
        await syncGhostTarget(currentTaskId);
      }
      return res.roadmap;
    } catch {
      return null;
    }
  }

  async function openTaskFile(taskId) {
    const ws = workspaceRoot();
    if (!ws) return null;
    const tid = taskId || currentTaskId;
    if (!tid) return null;
    const res = await bridge.getTaskDetail(ws, tid);
    const detail = res.detail;
    currentTaskId = detail.task.id;
    ghostController.setTaskTarget(detail);

    const relPath = detail.task.target.files[0].path;
    const fullPath = path.join(ws, ...relPath.split("/"));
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
    if (ghostController.getMode() === "inline" && vscode.commands && vscode.commands.executeCommand) {
      Promise.resolve(vscode.commands.executeCommand("editor.action.inlineSuggest.trigger")).catch(() => {});
    }
    return editor;
  }

  async function openRepo() {
    const ws = workspaceRoot();
    if (!ws) {
      vscode.window.showErrorMessage("Open an empty learner folder in VS Code before starting a HollowGit session.");
      return;
    }
    const input = await vscode.window.showInputBox({
      prompt: "Enter a public GitHub URL (https://github.com/owner/repo) or sample:good",
      placeHolder: "https://github.com/owner/repo",
      validateInput: (val) => {
        const res = validateSourceInput(val);
        return res.ok ? null : res.error;
      },
    });
    if (!input) return;
    const checked = validateSourceInput(input);
    if (!checked.ok) {
      vscode.window.showErrorMessage(checked.error);
      return;
    }
    const serverUrl = vscode.workspace.getConfiguration("hollowgit").get("serverUrl", "http://127.0.0.1:8787");
    const uploadExcerpts = vscode.workspace.getConfiguration("hollowgit").get("uploadExcerpts", true);
    const res = await bridge.initSession({
      source: checked.canonical,
      workspace: ws,
      serverUrl,
      uploadExcerpts,
    });
    lastRoadmap = res.roadmap;
    treeProvider.setRoadmap(res.roadmap);
    updateStatusBar(res.roadmap);
    currentTaskId = res.roadmap.progress.active_task_id;
    vscode.window.showInformationMessage(
      `HollowGit plan ready: ${res.roadmap.progress.total} tasks (${res.roadmap.provisioning.length} provisioned).`,
    );
    if (currentTaskId) {
      await showTask(currentTaskId);
    }
  }

  async function showTask(taskId) {
    const ws = workspaceRoot();
    if (!ws) return;
    const tid = taskId || currentTaskId;
    const res = await bridge.getTaskDetail(ws, tid);
    currentTaskId = res.detail.task.id;
    ghostController.setTaskTarget(res.detail);
    if (!taskPanel) {
      taskPanel = vscode.window.createWebviewPanel(
        "hollowgitTask",
        `HollowGit: ${res.detail.task.title}`,
        vscode.ViewColumn.Beside,
        { enableScripts: true },
      );
      taskPanel.onDidDispose(() => { taskPanel = null; });
      taskPanel.webview.onDidReceiveMessage(async (msg) => {
        if (!msg) return;
        try {
          if (msg.type === "runMilestone") {
            await runMilestone(msg.taskId);
          } else if (msg.type === "openTaskFile") {
            await openTaskFile(msg.taskId);
          } else if (msg.type === "toggleGhostText") {
            await toggleGhostText();
          }
        } catch (err) {
          vscode.window.showErrorMessage(`HollowGit: ${err && err.message ? err.message : String(err)}`);
        }
      });
    } else {
      taskPanel.title = `HollowGit: ${res.detail.task.title}`;
    }
    taskPanel.webview.html = renderTaskHtml(res.detail);
  }

  async function handleActiveEditorChanged(editor) {
    if (!editor || !editor.document) return;
    const ws = workspaceRoot();
    if (!ws) return;
    const rel = ghostController._relPathForDocument(editor.document);
    if (rel && lastRoadmap && lastRoadmap.tasks) {
      const match = lastRoadmap.tasks.find(
        (t) => t.path === rel && ["unlocked", "regressed", "milestone_pending"].includes(t.status),
      );
      if (match && (!ghostController.activeTarget || ghostController.activeTarget.taskId !== match.id)) {
        await syncGhostTarget(match.id);
      }
    }
    ghostController.refreshDecorations(editor);
  }

  async function toggleGhostText() {
    const conf = vscode.workspace.getConfiguration("hollowgit");
    const order = ["inline", "overlay", "off"];
    const current = conf.get("ghostTextMode", "inline");
    const next = order[(order.indexOf(current) + 1) % order.length];
    if (typeof conf.update === "function") {
      await conf.update("ghostTextMode", next, true);
    }
    updateStatusBar(lastRoadmap);
    ghostController.refreshDecorations(vscode.window.activeTextEditor);
    vscode.window.showInformationMessage(`HollowGit inline ghost code mode: ${next}`);
    return next;
  }

  async function handleDocumentSaved(doc) {
    const ws = workspaceRoot();
    if (!ws || !doc || !doc.uri) return null;
    const fsPath = doc.uri.fsPath;
    if (!fsPath.startsWith(ws + path.sep)) return null;
    const rel = path.relative(ws, fsPath).split(path.sep).join("/");
    if (rel.startsWith(".hollowgit/")) return null;
    try {
      const res = await bridge.onSave(ws, rel, null);
      if (res.roadmap) {
        lastRoadmap = res.roadmap;
        treeProvider.setRoadmap(res.roadmap);
        updateStatusBar(res.roadmap);
      }
      if (res.regressed && res.regressed.length) {
        vscode.window.showWarningMessage(
          `HollowGit: edit regressed ${res.regressed.join(", ")}; relocked ${res.relocked.length} dependent task(s).`,
        );
      } else if (res.task_passed) {
        vscode.window.showInformationMessage("HollowGit: task passed! Next task unlocked.");
        currentTaskId = res.roadmap.progress.active_task_id;
      } else if (res.milestone_ready) {
        vscode.window.showInformationMessage(
          `HollowGit: code checks passed for ${res.task_id}. Run milestone tests when ready.`,
        );
      }
      if (currentTaskId) {
        await syncGhostTarget(currentTaskId);
      }
      if (taskPanel && currentTaskId) {
        await showTask(currentTaskId);
      }
      return res;
    } catch {
      return null;
    }
  }

  async function runMilestone(taskId) {
    const ws = workspaceRoot();
    if (!ws) return null;
    if (!vscode.workspace.isTrusted) {
      vscode.window.showErrorMessage("HollowGit refuses to run milestone tests in an untrusted VS Code workspace.");
      return { ok: false, code: "workspace_trust_required" };
    }
    try {
      const tid = taskId || currentTaskId;
      const detailRes = await bridge.getTaskDetail(ws, tid);
      const detail = detailRes.detail;
      const milestone = detail.milestone;
      if (!milestone) {
        vscode.window.showInformationMessage("Selected task has no milestone test command.");
        return { ok: false, code: "no_milestone" };
      }
      const cmds = milestone.commands.map((c) => c.command).join(" && ");
      const choice = await vscode.window.showWarningMessage(
        `Run repository tests locally in ${ws}?\nCommand: ${cmds}\n(Not a sandbox; runs in your learner workspace only.)`,
        { modal: true },
        "Approve & Run Tests",
      );
      if (choice !== "Approve & Run Tests") {
        return { ok: false, code: "consent_required" };
      }
      const execTask = () => bridge.runMilestone(ws, tid, { consent: true, workspaceTrust: true });
      const res = vscode.window.withProgress
        ? await vscode.window.withProgress(
            { location: vscode.ProgressLocation ? vscode.ProgressLocation.Notification : 15, title: `HollowGit: Running milestone ${milestone.id}...` },
            execTask,
          )
        : await execTask();

      if (res.roadmap) {
        lastRoadmap = res.roadmap;
        treeProvider.setRoadmap(res.roadmap);
        updateStatusBar(res.roadmap);
      }
      if (res.result) {
        outputChannel.appendLine(`=== Milestone ${milestone.id}: ${res.result.command} ===`);
        outputChannel.appendLine(`status=${res.result.code} exit=${res.result.exit_code} duration=${res.result.duration_s}s`);
        if (res.result.output_tail) {
          outputChannel.appendLine(res.result.output_tail);
        }
        outputChannel.show(true);
      }
      if (res.ok) {
        vscode.window.showInformationMessage(`HollowGit milestone ${milestone.id} PASSED!`);
      } else if (res.code === "code_check_failed") {
        const targetPath = detail.task.target.files[0].path;
        vscode.window.showWarningMessage(
          `HollowGit: Finish and save ${targetPath} so AST checks pass before running milestone tests.`,
        );
      } else {
        vscode.window.showErrorMessage(`HollowGit milestone failed (${res.code || "failed"}): ${res.error || "see HollowGit Output panel"}`);
      }
      if (taskPanel) {
        await showTask(tid);
      }
      return res;
    } catch (err) {
      vscode.window.showErrorMessage(`HollowGit milestone error: ${err && err.message ? err.message : String(err)}`);
      return { ok: false, code: err.code || "error", error: err.message };
    }
  }

  async function checkCurrentTask() {
    const ws = workspaceRoot();
    if (!ws || !currentTaskId) return null;
    const detail = await bridge.getTaskDetail(ws, currentTaskId);
    const relPath = detail.detail.task.target.files[0].path;
    const res = await bridge.onSave(ws, relPath, currentTaskId);
    if (res.roadmap) {
      lastRoadmap = res.roadmap;
      treeProvider.setRoadmap(res.roadmap);
      updateStatusBar(res.roadmap);
    }
    return res;
  }

  async function materializeProvisioning() {
    const ws = workspaceRoot();
    if (!ws) return null;
    const res = await bridge.materialize(ws);
    vscode.window.showInformationMessage(`HollowGit materialized ${res.written} non-authorable file(s).`);
    return res;
  }

  return {
    treeProvider,
    ghostController,
    outputChannel,
    statusBar,
    refreshRoadmap,
    openRepo,
    openTaskFile,
    showTask,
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
    ctrl.ghostController,
    ctrl.outputChannel,
    vscode.window.registerTreeDataProvider("hollowgit.roadmap", ctrl.treeProvider),
    vscode.languages.registerInlineCompletionItemProvider(
      { pattern: "**" },
      ctrl.ghostController,
    ),
    vscode.commands.registerCommand("hollowgit.openRepo", () => ctrl.openRepo()),
    vscode.commands.registerCommand("hollowgit.refreshRoadmap", () => ctrl.refreshRoadmap()),
    vscode.commands.registerCommand("hollowgit.showTask", (tid) => ctrl.showTask(tid)),
    vscode.commands.registerCommand("hollowgit.openTaskFile", (tid) => ctrl.openTaskFile(tid)),
    vscode.commands.registerCommand("hollowgit.toggleGhostText", () => ctrl.toggleGhostText()),
    vscode.commands.registerCommand("hollowgit.checkCurrentTask", () => ctrl.checkCurrentTask()),
    vscode.commands.registerCommand("hollowgit.runMilestone", (tid) => ctrl.runMilestone(tid)),
    vscode.commands.registerCommand("hollowgit.materializeProvisioning", () => ctrl.materializeProvisioning()),
    vscode.workspace.onDidSaveTextDocument((doc) => ctrl.handleDocumentSaved(doc)),
    vscode.window.onDidChangeActiveTextEditor((ed) => ctrl.handleActiveEditorChanged(ed)),
    vscode.window.onDidChangeTextEditorSelection((ev) => ctrl.ghostController.refreshDecorations(ev.textEditor)),
    vscode.workspace.onDidChangeTextDocument((ev) => {
      const active = vscode.window.activeTextEditor;
      if (active && active.document === ev.document) {
        ctrl.ghostController.refreshDecorations(active);
      }
    }),
  );
  ctrl.refreshRoadmap();
}

function deactivate() {}

module.exports = { activate, deactivate, createController };
