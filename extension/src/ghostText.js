"use strict";

function looseNormalise(line) {
  return String(line || "")
    .trim()
    .replace(/'/g, '"')
    .replace(/[;,]$/, "")
    .replace(/\s+/g, " ");
}

function splitTargetLines(expectedPrefix) {
  const lines = String(expectedPrefix || "")
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n")
    .split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  return lines;
}

/**
 * Compute inline ghost-text suggestion for a learner typing along with target code.
 *
 * Pure function (no vscode dependency) so it can be unit-tested exhaustively.
 *
 * @param {string[]} docLines Current editor document lines (without CR).
 * @param {number} cursorLine 0-based cursor line.
 * @param {number} cursorCol 0-based cursor column.
 * @param {string} expectedPrefix Cumulative target prefix for the active task.
 * @param {number} [maxLines=6] Maximum lines of ghost text to show.
 * @returns {{ kind: "inline" | "hint" | "done", text: string, targetLine: string, targetLineNumber: number } | null}
 */
function computeGhostSuggestion(docLines, cursorLine, cursorCol, expectedPrefix, maxLines = 6) {
  const targetLines = splitTargetLines(expectedPrefix);
  if (!targetLines.length || (targetLines.length === 1 && targetLines[0] === "")) {
    return null;
  }

  // Advance target pointer across lines already typed above the cursor.
  let tPtr = 0;
  const safeCursorLine = Math.max(0, Math.min(cursorLine, docLines.length - 1));
  for (let i = 0; i < safeCursorLine && tPtr < targetLines.length; i++) {
    const raw = docLines[i] || "";
    const trimmed = raw.trim();
    if (!trimmed) {
      if (targetLines[tPtr].trim() === "") {
        tPtr += 1;
      }
      continue;
    }
    const normTyped = looseNormalise(raw);
    let matchedAt = -1;
    const limit = Math.min(targetLines.length, tPtr + 6);
    for (let k = tPtr; k < limit; k++) {
      if (targetLines[k].trim() === trimmed || looseNormalise(targetLines[k]) === normTyped) {
        matchedAt = k;
        break;
      }
    }
    if (matchedAt >= 0) {
      tPtr = matchedAt + 1;
    }
  }

  const currentDocLine = docLines[safeCursorLine] || "";
  // Only show inline completion when cursor is at (or past only trailing spaces of) the line end.
  const trailingAfterCursor = currentDocLine.slice(cursorCol);
  if (trailingAfterCursor.trim() !== "") {
    return null;
  }

  // If the learner started typing non-blank code while tPtr points at blank target lines,
  // advance past those blank lines so the ghost text locks onto the next real code line.
  if (currentDocLine.trim() !== "") {
    while (tPtr < targetLines.length && targetLines[tPtr].trim() === "") {
      tPtr += 1;
    }
  }

  if (tPtr >= targetLines.length) {
    return { kind: "done", text: "", targetLine: "", targetLineNumber: targetLines.length };
  }

  const targetLine = targetLines[tPtr];
  const typedPrefix = currentDocLine.slice(0, cursorCol);
  const restBelowIsEmpty = docLines.slice(safeCursorLine + 1).every((line) => !line || !line.trim());
  const clampedMax = Math.max(1, Math.min(20, Number(maxLines) || 6));

  let firstLineRest = null;
  if (targetLine.startsWith(typedPrefix)) {
    firstLineRest = targetLine.slice(typedPrefix.length);
  } else if (
    typedPrefix.trim() !== ""
    && targetLine.trimStart().startsWith(typedPrefix.trimStart())
  ) {
    firstLineRest = targetLine.trimStart().slice(typedPrefix.trimStart().length);
  }

  if (firstLineRest !== null) {
    let text = firstLineRest;
    if (restBelowIsEmpty && clampedMax > 1) {
      const extra = targetLines.slice(tPtr + 1, tPtr + clampedMax);
      if (extra.length) {
        text += "\n" + extra.join("\n");
      }
    }
    if (!text && tPtr + 1 < targetLines.length && restBelowIsEmpty) {
      // Current line is complete; preview next line(s) starting with newline.
      const extra = targetLines.slice(tPtr + 1, tPtr + clampedMax);
      text = "\n" + extra.join("\n");
    }
    if (!text) {
      return { kind: "done", text: "", targetLine, targetLineNumber: tPtr + 1 };
    }
    return {
      kind: "inline",
      text,
      targetLine,
      targetLineNumber: tPtr + 1,
    };
  }

  // Learner typed something that does not prefix-match targetLine: show a non-intrusive hint.
  return {
    kind: "hint",
    text: "",
    targetLine,
    targetLineNumber: tPtr + 1,
  };
}

class GhostTextController {
  constructor(vscode, getWorkspaceRoot) {
    this.vscode = vscode;
    this.getWorkspaceRoot = getWorkspaceRoot;
    this.activeTarget = null; // { relPath, taskId, expectedPrefix, status }
    this.targetsByPath = new Map();
    this.lastInlineKey = null;
    this._triggerTimer = null;

    this.overlayDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: new vscode.ThemeColor("editorGhostText.foreground"),
        fontStyle: "italic",
      },
      rangeBehavior: vscode.DecorationRangeBehavior
        ? vscode.DecorationRangeBehavior.ClosedClosed
        : undefined,
    });

    this.hintDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: new vscode.ThemeColor("editorWarning.foreground"),
        fontStyle: "italic",
        margin: "0 0 0 18px",
      },
    });
  }

  getMode() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    return cfg.get("ghostTextMode", "inline");
  }

  getMaxLines() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    return cfg.get("ghostTextLines", 6);
  }

  setTaskTarget(detail) {
    if (!detail || !detail.task) return;
    const tf = detail.task.target && detail.task.target.files && detail.task.target.files[0];
    if (!tf) return;
    const entry = {
      relPath: tf.path,
      taskId: detail.task.id,
      expectedPrefix: detail.expected_prefix || "",
      status: detail.status || "unlocked",
    };
    this.activeTarget = entry;
    this.targetsByPath.set(tf.path, entry);
    this.refreshDecorations(this.vscode.window.activeTextEditor);
  }

  clear() {
    this.activeTarget = null;
    this.targetsByPath.clear();
    this.refreshDecorations(this.vscode.window.activeTextEditor);
  }

  _relPathForDocument(document) {
    const ws = this.getWorkspaceRoot();
    if (!ws || !document || !document.uri) return null;
    const fsPath = document.uri.fsPath;
    if (!fsPath) return null;
    const sep = fsPath.includes("\\") ? "\\" : "/";
    const prefix = ws.endsWith(sep) ? ws : ws + sep;
    if (!fsPath.startsWith(prefix)) return null;
    return fsPath.slice(prefix.length).replace(/\\/g, "/");
  }

  _targetForDocument(document) {
    const rel = this._relPathForDocument(document);
    if (!rel) return null;
    if (this.activeTarget && this.activeTarget.relPath === rel) {
      return this.activeTarget;
    }
    return this.targetsByPath.get(rel) || null;
  }

  _docLines(document) {
    const lines = [];
    for (let i = 0; i < document.lineCount; i++) {
      lines.push(document.lineAt(i).text);
    }
    return lines;
  }

  _posKey(document, pos) {
    const fsPath = document && document.uri ? document.uri.fsPath : "";
    const ver = document && typeof document.version === "number" ? document.version : 0;
    return `${fsPath}:${ver}:${pos.line}:${pos.character}`;
  }

  scheduleInlineTrigger(editor, delayMs = 120) {
    if (this._triggerTimer) {
      clearTimeout(this._triggerTimer);
      this._triggerTimer = null;
    }
    if (this.getMode() !== "inline" || !editor || !editor.document) return;
    if (!this.vscode.commands || typeof this.vscode.commands.executeCommand !== "function") return;
    const target = this._targetForDocument(editor.document);
    if (!target || target.status === "passed") return;

    this._triggerTimer = setTimeout(() => {
      this._triggerTimer = null;
      if (this.getMode() !== "inline") return;
      const active = this.vscode.window.activeTextEditor;
      if (!active || active.document !== editor.document) return;
      Promise.resolve(
        this.vscode.commands.executeCommand("editor.action.inlineSuggest.trigger"),
      ).catch(() => {});
    }, delayMs);
    if (typeof this._triggerTimer.unref === "function") {
      this._triggerTimer.unref();
    }
  }

  provideInlineCompletionItems(document, position) {
    if (this.getMode() !== "inline") return [];
    const target = this._targetForDocument(document);
    if (!target || target.status === "passed") return [];
    const suggestion = computeGhostSuggestion(
      this._docLines(document),
      position.line,
      position.character,
      target.expectedPrefix,
      this.getMaxLines(),
    );
    if (!suggestion || suggestion.kind !== "inline" || !suggestion.text) {
      return [];
    }
    this.lastInlineKey = this._posKey(document, position);
    const active = this.vscode.window.activeTextEditor;
    if (active && active.document === document && typeof active.setDecorations === "function") {
      active.setDecorations(this.overlayDecoration, []);
    }
    const range = new this.vscode.Range(position, position);
    return [new this.vscode.InlineCompletionItem(suggestion.text, range)];
  }

  refreshDecorations(editor) {
    if (!editor || !editor.document || typeof editor.setDecorations !== "function") {
      return;
    }
    const mode = this.getMode();
    const target = this._targetForDocument(editor.document);
    if (mode === "off" || !target || target.status === "passed") {
      editor.setDecorations(this.overlayDecoration, []);
      editor.setDecorations(this.hintDecoration, []);
      return;
    }

    const pos = editor.selection ? editor.selection.active : { line: 0, character: 0 };
    const suggestion = computeGhostSuggestion(
      this._docLines(editor.document),
      pos.line,
      pos.character,
      target.expectedPrefix,
      1,
    );

    if (!suggestion || suggestion.kind === "done") {
      editor.setDecorations(this.overlayDecoration, []);
      editor.setDecorations(this.hintDecoration, []);
      return;
    }

    const currentLineText = editor.document.lineAt(pos.line).text;
    const lineLen = currentLineText.length;
    const endPos = new this.vscode.Position(pos.line, lineLen);
    const range = new this.vscode.Range(endPos, endPos);

    if (mode === "overlay" && suggestion.kind === "inline") {
      const singleLine = suggestion.text.split("\n")[0];
      editor.setDecorations(this.overlayDecoration, singleLine
        ? [{ range, renderOptions: { after: { contentText: singleLine } } }]
        : []);
      editor.setDecorations(this.hintDecoration, []);
      return;
    }

    // In "inline" mode, VS Code's native InlineCompletionItemProvider does not auto-trigger
    // on a freshly opened empty file or blank line until the user types a character.
    // Paint an immediate single-line ghost decoration on empty lines until native inlineSuggest
    // serves this exact (doc, version, pos), at which point provideInlineCompletionItems clears it.
    if (mode === "inline" && suggestion.kind === "inline") {
      const lineIsEmpty = currentLineText.trim() === "";
      const posKey = this._posKey(editor.document, pos);
      if (lineIsEmpty && this.lastInlineKey !== posKey) {
        const firstLine = suggestion.text.split("\n")[0];
        editor.setDecorations(this.overlayDecoration, firstLine
          ? [{ range, renderOptions: { after: { contentText: firstLine } } }]
          : []);
        editor.setDecorations(this.hintDecoration, []);
        return;
      }
      editor.setDecorations(this.overlayDecoration, []);
      editor.setDecorations(this.hintDecoration, []);
      return;
    }

    // Use hintDecoration when the learner's current line diverges from target.
    editor.setDecorations(this.overlayDecoration, []);
    if (suggestion.kind === "hint" && suggestion.targetLine) {
      const preview = suggestion.targetLine.length > 90
        ? suggestion.targetLine.slice(0, 87) + "..."
        : suggestion.targetLine;
      editor.setDecorations(this.hintDecoration, [{
        range,
        renderOptions: {
          after: { contentText: `↳ target L${suggestion.targetLineNumber}: ${preview}` },
        },
      }]);
    } else {
      editor.setDecorations(this.hintDecoration, []);
    }
  }

  dispose() {
    if (this._triggerTimer) {
      clearTimeout(this._triggerTimer);
      this._triggerTimer = null;
    }
    this.overlayDecoration.dispose();
    this.hintDecoration.dispose();
  }
}

module.exports = { computeGhostSuggestion, GhostTextController };
