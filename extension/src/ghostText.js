"use strict";

function looseNormalise(line) {
  return String(line || "")
    .trim()
    .replace(/'/g, '"')
    .replace(/[;,]$/, "")
    .replace(/\s+/g, " ");
}

const AUTO_CLOSED_TRAILING_RE = /^["'`)}\]:,;]+$/;

function containsCharsInOrder(haystack, needle) {
  let j = 0;
  for (let i = 0; i < haystack.length && j < needle.length; i++) {
    if (haystack[i] === needle[j]) j += 1;
  }
  return j === needle.length;
}

/**
 * Format a compact, editor-width-friendly inline hint for a diverging line.
 * VS Code `after` decorations do not word-wrap, so we strip the already-matched
 * prefix and anchor right at the first differing character.
 */
function formatCompactHint(currentLine, targetLine, targetLineNumber, maxHintChars = 48) {
  const cur = String(currentLine || "");
  const tgt = String(targetLine || "");
  const prefix = `↳ L${targetLineNumber}: `;
  const budget = Math.max(16, maxHintChars - prefix.length);

  let diffIdx = 0;
  while (diffIdx < cur.length && diffIdx < tgt.length && cur[diffIdx] === tgt[diffIdx]) {
    diffIdx += 1;
  }

  let body;
  if (diffIdx >= 8 && diffIdx < tgt.length) {
    const anchorStart = Math.max(0, diffIdx - 6);
    const anchor = tgt.slice(anchorStart, diffIdx);
    const rest = tgt.slice(diffIdx);
    body = `…${anchor}▸${rest}`;
  } else {
    body = tgt;
  }

  if (body.length > budget) {
    body = body.slice(0, budget - 1) + "…";
  }
  return prefix + body;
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
  // Allow cursor either at line end OR immediately before VS Code auto-closed
  // delimiters/quotes (e.g. `ENDPOINT = "https://sear|"` or `def foo(a, |)`).
  const trailingAfterCursor = currentDocLine.slice(cursorCol);
  const trailingTrimmed = trailingAfterCursor.trim();
  const hasAutoClosedTrailing = trailingTrimmed !== "" && AUTO_CLOSED_TRAILING_RE.test(trailingTrimmed);
  if (trailingTrimmed !== "" && !hasAutoClosedTrailing) {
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
  if (typedPrefix.trim() === "" && targetLine.trim() === "") {
    firstLineRest = "";
  } else if (targetLine.startsWith(typedPrefix)) {
    firstLineRest = targetLine.slice(typedPrefix.length);
  } else if (
    typedPrefix.trim() !== ""
    && targetLine.trimStart().startsWith(typedPrefix.trimStart())
  ) {
    firstLineRest = targetLine.trimStart().slice(typedPrefix.trimStart().length);
  }

  if (firstLineRest !== null) {
    let replaceEndCol = cursorCol;
    let allowMultiLine = restBelowIsEmpty && clampedMax > 1;
    if (hasAutoClosedTrailing) {
      if (containsCharsInOrder(firstLineRest, trailingTrimmed)) {
        // Replace through end-of-line so Tab accepts the full rest of the line cleanly
        // without leaving duplicate closing quotes/parens/brackets.
        replaceEndCol = currentDocLine.length;
      } else {
        // Auto-closed delimiter closes on a later line (e.g. `data = {|}`);
        // only complete the remainder of this line if any, never swallow the closer.
        allowMultiLine = false;
      }
    }

    let text = firstLineRest;
    if (allowMultiLine) {
      const extra = targetLines.slice(tPtr + 1, tPtr + clampedMax);
      if (extra.length) {
        text += "\n" + extra.join("\n");
      }
    }
    if (!text && !hasAutoClosedTrailing && tPtr + 1 < targetLines.length && restBelowIsEmpty) {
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
      replaceEndCol,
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

/**
 * Decide what pressing Tab should do when HollowGit inline ghost text is visible.
 *
 * - In leading whitespace (before reaching the target line's indent), Tab jumps smoothly
 *   to the exact target indentation column without auto-filling any code.
 * - Otherwise dispatches according to `tabBehavior`:
 *   "word"   -> acceptNextWord (default: smooth token-by-token typing, never dumps a whole block)
 *   "indent" -> nativeTab (100% manual typing; ghost code is visual guide only)
 *   "line"   -> acceptNextLine (accept remainder of current line only)
 *   "block"  -> commit (accept entire multi-line preview)
 */
function computeSmartTabAction(docLines, cursorLine, cursorCol, expectedPrefix, tabBehavior = "word") {
  const behavior = ["word", "indent", "line", "block"].includes(tabBehavior) ? tabBehavior : "word";
  if (behavior === "block") {
    return { action: "commit" };
  }
  const safeLine = Math.max(0, Math.min(cursorLine, Math.max(0, docLines.length - 1)));
  const lineText = docLines[safeLine] || "";
  const beforeCursor = lineText.slice(0, cursorCol);
  const isInLeadingWhitespace = beforeCursor.trim() === "";

  if (isInLeadingWhitespace) {
    const suggestion = computeGhostSuggestion(docLines, cursorLine, cursorCol, expectedPrefix, 1);
    if (suggestion && suggestion.kind === "inline" && suggestion.targetLine) {
      const indentMatch = suggestion.targetLine.match(/^([ \t]+)/);
      const targetIndent = indentMatch ? indentMatch[1] : "";
      if (targetIndent && beforeCursor.length < targetIndent.length && targetIndent.startsWith(beforeCursor)) {
        return { action: "insertIndent", text: targetIndent.slice(beforeCursor.length) };
      }
    }
    if (behavior === "indent") {
      return { action: "nativeTab" };
    }
  }

  if (behavior === "indent") {
    return { action: "nativeTab" };
  }
  if (behavior === "line") {
    return { action: "acceptLine" };
  }
  return { action: "acceptWord" };
}

class GhostTextController {
  constructor(vscode, getWorkspaceRoot) {
    this.vscode = vscode;
    this.getWorkspaceRoot = getWorkspaceRoot;
    this.activeTarget = null; // { relPath, taskId, expectedPrefix, status }
    this.targetsByPath = new Map();
    this.lastInlineKey = null;
    this._lastTriggerKey = null;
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
        margin: "0 0 0 12px",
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

  getTabBehavior() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    const val = cfg.get("ghostTabBehavior", "word");
    return ["word", "indent", "line", "block"].includes(val) ? val : "word";
  }

  isCustomTabActiveForEditor(editor) {
    if (!editor || !editor.document) return false;
    if (this.getMode() !== "inline") return false;
    if (this.getTabBehavior() === "block") return false;
    const target = this._targetForDocument(editor.document);
    return Boolean(target && target.status !== "passed");
  }

  async handleSmartTab(editor) {
    const ed = editor || (this.vscode.window && this.vscode.window.activeTextEditor);
    const exec = this.vscode.commands && typeof this.vscode.commands.executeCommand === "function"
      ? (cmd) => this.vscode.commands.executeCommand(cmd)
      : async () => {};

    if (!ed || !ed.document) {
      await exec("tab");
      return { action: "nativeTab" };
    }
    const target = this._targetForDocument(ed.document);
    if (!target || target.status === "passed" || this.getMode() !== "inline") {
      await exec("tab");
      return { action: "nativeTab" };
    }

    const pos = ed.selection ? ed.selection.active : new this.vscode.Position(0, 0);
    const plan = computeSmartTabAction(
      this._docLines(ed.document),
      pos.line,
      pos.character,
      target.expectedPrefix,
      this.getTabBehavior(),
    );

    if (plan.action === "insertIndent" && plan.text && typeof ed.edit === "function") {
      await ed.edit((eb) => {
        eb.insert(pos, plan.text);
      });
      this.scheduleInlineTrigger(ed, 40, { force: true });
      return plan;
    }
    if (plan.action === "acceptWord") {
      await exec("editor.action.inlineSuggest.acceptNextWord");
      return plan;
    }
    if (plan.action === "acceptLine") {
      await exec("editor.action.inlineSuggest.acceptNextLine");
      return plan;
    }
    if (plan.action === "commit") {
      await exec("editor.action.inlineSuggest.commit");
      return plan;
    }
    await exec("tab");
    return plan;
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

  scheduleInlineTrigger(editor, delayMs = 80, { onlyIfEmptyLine = false, force = false } = {}) {
    if (this.getMode() !== "inline" || !editor || !editor.document) return;
    if (!this.vscode.commands || typeof this.vscode.commands.executeCommand !== "function") return;
    const target = this._targetForDocument(editor.document);
    if (!target || target.status === "passed") return;

    const pos = editor.selection ? editor.selection.active : { line: 0, character: 0 };
    const lineText = editor.document.lineAt(pos.line).text;
    if (onlyIfEmptyLine && lineText.trim() !== "") return;

    const triggerKey = this._posKey(editor.document, pos);
    if (!force && this._lastTriggerKey === triggerKey) return;
    this._lastTriggerKey = triggerKey;

    if (this._triggerTimer) {
      clearTimeout(this._triggerTimer);
      this._triggerTimer = null;
    }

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

  provideInlineCompletionItems(document, position, context) {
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
    const lineIsEmpty = document.lineAt(position.line).text.trim() === "";
    const invokeKind = this.vscode.InlineCompletionTriggerKind
      ? this.vscode.InlineCompletionTriggerKind.Invoke
      : 0;
    const isExplicitInvoke = !context || context.triggerKind === invokeKind;
    // On empty lines (e.g. right after Enter or opening a blank file), VS Code may dismiss
    // Automatic inline suggestions; keep our empty-line decoration fallback until an explicit
    // Invoke trigger (from scheduleInlineTrigger or user shortcut) takes over cleanly.
    if (!lineIsEmpty || isExplicitInvoke) {
      this.lastInlineKey = this._posKey(document, position);
      const active = this.vscode.window.activeTextEditor;
      if (active && active.document === document && typeof active.setDecorations === "function") {
        active.setDecorations(this.overlayDecoration, []);
      }
    }
    const endCol = typeof suggestion.replaceEndCol === "number"
      ? suggestion.replaceEndCol
      : position.character;
    const range = new this.vscode.Range(
      position,
      new this.vscode.Position(position.line, endCol),
    );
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
      const compact = formatCompactHint(currentLineText, suggestion.targetLine, suggestion.targetLineNumber, 48);
      const lineRange = new this.vscode.Range(new this.vscode.Position(pos.line, 0), endPos);
      const hoverRaw = `**HollowGit Target (Line ${suggestion.targetLineNumber})**\n\n\`\`\`\n${suggestion.targetLine}\n\`\`\``;
      const hoverMessage = this.vscode.MarkdownString
        ? new this.vscode.MarkdownString(hoverRaw)
        : hoverRaw;
      editor.setDecorations(this.hintDecoration, [{
        range: lineRange,
        hoverMessage,
        renderOptions: {
          after: { contentText: compact },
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

module.exports = { computeGhostSuggestion, computeSmartTabAction, formatCompactHint, GhostTextController };
