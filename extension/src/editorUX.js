"use strict";

const path = require("path");
const { computeLineCharDiff, formatCharDiffBadge } = require("./charDiff");
const { findTargetLineForDocLine } = require("./ghostText");
const { pathsEqual } = require("./pathUtils");

function parseErrorLine(detail, fallbackLine = 0) {
  const match = String(detail || "").match(/line\s+(\d+)/i);
  if (match) {
    return Math.max(0, Number(match[1]) - 1);
  }
  return Math.max(0, fallbackLine);
}

/**
 * Native VS Code CodeLens bar at line 0 of the active task file so learners
 * can see task status, toggle ghost mode, check code, or run milestones
 * without leaving the editor.
 */
class HollowGitCodeLensProvider {
  constructor(vscode, getState) {
    this.vscode = vscode;
    this.getState = getState;
    this._onDidChangeCodeLenses = new vscode.EventEmitter();
    this.onDidChangeCodeLenses = this._onDidChangeCodeLenses.event;
  }

  refresh() {
    this._onDidChangeCodeLenses.fire();
  }

  dispose() {
    if (this._onDidChangeCodeLenses && typeof this._onDidChangeCodeLenses.dispose === "function") {
      this._onDidChangeCodeLenses.dispose();
    }
  }

  provideCodeLenses(document) {
    const { workspaceRoot, activeDetail, roadmap, ghostMode } = this.getState();
    if (!workspaceRoot || !document || !document.uri) {
      return [];
    }
    if (roadmap && roadmap.progress && roadmap.progress.graduated) {
      return [];
    }
    const topRange = new this.vscode.Range(
      new this.vscode.Position(0, 0),
      new this.vscode.Position(0, 0),
    );
    const docPath = document.uri.fsPath;

    const tf = activeDetail && activeDetail.task && activeDetail.task.target && activeDetail.task.target.files
      ? activeDetail.task.target.files[0]
      : null;
    if (tf) {
      const expectedPath = path.join(workspaceRoot, ...tf.path.split("/"));
      if (pathsEqual(docPath, expectedPath)) {
        const task = activeDetail.task;
        const lenses = [
          new this.vscode.CodeLens(topRange, {
            title: `$(book) HollowGit #${task.order}: ${task.title} [${activeDetail.status}]`,
            command: "hollowgit.focusPanel",
          }),
          new this.vscode.CodeLens(topRange, {
            title: `$(sparkle) Ghost: ${ghostMode}`,
            command: "hollowgit.toggleGhostText",
          }),
          new this.vscode.CodeLens(topRange, {
            title: "$(check) Check Now",
            command: "hollowgit.checkCurrentTask",
          }),
        ];
        if (activeDetail.milestone) {
          lenses.push(new this.vscode.CodeLens(topRange, {
            title: `$(beaker) Run Milestone ${activeDetail.milestone.id}`,
            command: "hollowgit.runMilestone",
            arguments: [task.id],
          }));
        }
        return lenses;
      }
    }

    // If the learner is viewing an older passed task's file while another task is active,
    // display a clear CodeLens banner so they don't accidentally keep editing the finished file.
    if (roadmap && Array.isArray(roadmap.tasks) && activeDetail && activeDetail.task) {
      const passedHere = roadmap.tasks.find(
        (t) => t.status === "passed" && pathsEqual(path.join(workspaceRoot, ...t.path.split("/")), docPath),
      );
      const activeTask = activeDetail.task;
      const activePath = tf ? tf.path : "";
      if (passedHere && activePath && activeDetail.status !== "passed") {
        return [
          new this.vscode.CodeLens(topRange, {
            title: `$(pass-filled) HollowGit #${passedHere.order} Passed (${passedHere.path})`,
            command: "hollowgit.focusPanel",
          }),
          new this.vscode.CodeLens(topRange, {
            title: `$(arrow-right) Open Active Task #${activeTask.order}: ${activePath}`,
            command: "hollowgit.openTaskFile",
            arguments: [activeTask.id],
          }),
        ];
      }
    }

    return [];
  }
}

/**
 * Native VS Code Diagnostics (squiggly underlines + Problems panel) for failed AST/directive/text checks.
 */
class HollowGitDiagnostics {
  constructor(vscode) {
    this.vscode = vscode;
    this.collection = vscode.languages && vscode.languages.createDiagnosticCollection
      ? vscode.languages.createDiagnosticCollection("hollowgit")
      : { set() {}, delete() {}, clear() {}, dispose() {} };
  }

  updateForFile(workspaceRoot, relPath, checks, directives = [], { docLines = null, expectedPrefix = "" } = {}) {
    if (!workspaceRoot || !relPath) return;
    const fullPath = path.join(workspaceRoot, ...relPath.split("/"));
    const uri = this.vscode.Uri.file(fullPath);
    const failed = (checks || []).filter((c) => !c.ok && c.type !== "exec");
    if (!failed.length) {
      this.collection.delete(uri);
      return;
    }
    const diagList = failed.map((chk) => {
      let line = parseErrorLine(chk.detail, 0);
      if (chk.type === "directive_match" && directives && directives.length) {
        line = Math.max(0, (directives[0].line || 1) - 1);
      }

      let startCol = 0;
      let endCol = 120;
      let charSummary = "";
      if (Array.isArray(docLines) && line >= 0 && line < docLines.length) {
        const lineText = docLines[line] || "";
        const lineLen = lineText.length;
        endCol = Math.max(1, lineLen);
        if (expectedPrefix) {
          const matched = findTargetLineForDocLine(docLines, expectedPrefix, line);
          if (matched && matched.targetLine && lineText !== matched.targetLine) {
            const diff = computeLineCharDiff(lineText, matched.targetLine, { isActiveLine: false });
            if (diff && !diff.tooDivergent && diff.ops.length > 0) {
              const firstOp = diff.ops[0];
              if (firstOp.type === "missing") {
                startCol = Math.max(0, Math.min(firstOp.startCol > 0 ? firstOp.startCol - 1 : 0, lineLen));
                endCol = Math.min(lineLen, Math.max(startCol + 1, firstOp.startCol + 1));
              } else {
                startCol = Math.max(0, Math.min(firstOp.startCol, lineLen));
                endCol = Math.min(lineLen, Math.max(startCol + 1, firstOp.endCol));
              }
              charSummary = formatCharDiffBadge(diff, matched.targetLineNumber, 64);
            }
          }
        }
      }

      const range = new this.vscode.Range(
        new this.vscode.Position(line, startCol),
        new this.vscode.Position(line, endCol),
      );
      const sev = this.vscode.DiagnosticSeverity ? this.vscode.DiagnosticSeverity.Error : 0;
      const msgPrefix = charSummary ? `HollowGit [${chk.type}] (${charSummary})` : `HollowGit [${chk.type}]`;
      const diag = new this.vscode.Diagnostic(
        range,
        `${msgPrefix}: ${chk.detail}`,
        sev,
      );
      diag.source = "HollowGit";
      if (chk.code) diag.code = chk.code;
      return diag;
    });
    this.collection.set(uri, diagList);
  }

  clearForUri(uri) {
    if (uri && this.collection && typeof this.collection.delete === "function") {
      this.collection.delete(uri);
    }
  }

  clear() {
    this.collection.clear();
  }

  dispose() {
    this.collection.dispose();
  }
}

module.exports = { HollowGitCodeLensProvider, HollowGitDiagnostics, parseErrorLine };
