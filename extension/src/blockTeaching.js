"use strict";

const path = require("path");
const { parseErrorLine } = require("./editorUX");
const { findLineMismatches, formatCompactHint } = require("./ghostText");
const { markdownFenceFor, pathsEqual } = require("./pathUtils");

/**
 * Extract ordered 1-based teaching blocks for the active task.
 * Uses LLM walkthrough sub-ranges when available, otherwise falls back
 * to a single block covering the full task slice.
 */
function extractTeachingBlocks(detail) {
  if (!detail || !detail.task) return [];
  const task = detail.task;
  const tf = task.target && Array.isArray(task.target.files) ? task.target.files[0] : null;
  if (!tf || !tf.source_ref) return [];
  const targetPath = tf.path;
  const sliceStart = Math.max(1, Number(tf.source_ref.start_line) || 1);
  const sliceEnd = Math.max(sliceStart, Number(tf.source_ref.end_line) || sliceStart);
  const teaching = task.teaching || {};
  const walkthrough = Array.isArray(teaching.walkthrough) ? teaching.walkthrough : [];

  const sorted = walkthrough
    .filter((w) => w && (!w.path || w.path === targetPath) && Number(w.start_line) > 0 && w.text)
    .map((w) => ({
      startLine: Math.max(sliceStart, Number(w.start_line)),
      endLine: Math.min(sliceEnd, Math.max(Number(w.start_line), Number(w.end_line) || Number(w.start_line))),
      stepTitle: String(w.title || "").trim(),
      text: String(w.text).trim(),
      lineNotes: Array.isArray(w.line_notes)
        ? w.line_notes
          .filter((n) => n && typeof n === "object" && String(n.meaning || "").trim())
          .map((n) => ({
            line: Number.isInteger(n.line) ? n.line : null,
            symbol: String(n.symbol || "").trim(),
            meaning: String(n.meaning || "").trim(),
          }))
        : [],
    }))
    .sort((a, b) => a.startLine - b.startLine || a.endLine - b.endLine);

  // Defence-in-depth de-overlap so even previously cached plans with overshooting end_line
  // (e.g. L1-5 overlapping L4-15) render as crisp non-overlapping blocks.
  const matching = [];
  for (let i = 0; i < sorted.length; i += 1) {
    const item = { ...sorted[i] };
    let clamped = false;
    if (matching.length > 0 && item.startLine <= matching[matching.length - 1].endLine) {
      item.startLine = matching[matching.length - 1].endLine + 1;
      if (item.startLine > item.endLine) continue;
      clamped = true;
    }
    const nextGreater = sorted.slice(i + 1).find((n) => n.startLine > item.startLine);
    if (nextGreater && item.endLine >= nextGreater.startLine) {
      item.endLine = Math.max(item.startLine, nextGreater.startLine - 1);
      clamped = true;
    }
    if (clamped && item.lineNotes.length > 0) {
      const noteLines = item.lineNotes
        .map((n) => n.line)
        .filter((ln) => Number.isInteger(ln) && ln >= item.startLine && ln <= item.endLine);
      if (noteLines.length > 0) {
        item.endLine = Math.max(...noteLines);
      }
    }
    matching.push(item);
  }

  const tradeoffs = Array.isArray(teaching.senior_tradeoffs) ? teaching.senior_tradeoffs : [];
  const goal = String(teaching.goal || "").trim();
  const whyHere = String(teaching.why_here || "").trim();

  if (matching.length > 0) {
    return matching.map((item, idx) => ({
      index: idx,
      total: matching.length,
      id: `blk_${idx}`,
      path: targetPath,
      startLine: item.startLine,
      endLine: item.endLine,
      title: task.title || targetPath,
      stepTitle: item.stepTitle,
      explanation: item.text,
      lineNotes: item.lineNotes,
      goal,
      whyHere,
      tradeoffs,
      isWalkthrough: true,
    }));
  }

  return [{
    index: 0,
    total: 1,
    id: "blk_0",
    path: targetPath,
    startLine: sliceStart,
    endLine: sliceEnd,
    title: task.title || targetPath,
    stepTitle: "",
    explanation: goal || whyHere || `Reconstruct ${targetPath} (L${sliceStart}-${sliceEnd}).`,
    lineNotes: [],
    goal,
    whyHere,
    tradeoffs,
    isWalkthrough: false,
  }];
}

/**
 * Determine the active block for the current 1-based cursor line and compute the
 * growing visible range clamped to the actual lines present in the editor buffer.
 */
function resolveActiveBlock(blocks, cursorLine1Based, docLineCount, pinnedIndex = null) {
  if (!Array.isArray(blocks) || !blocks.length) return null;
  const line = Math.max(1, Number(cursorLine1Based) || 1);
  const maxDocLine = Math.max(1, Number(docLineCount) || 1);

  let active = (pinnedIndex !== null && pinnedIndex >= 0 && pinnedIndex < blocks.length)
    ? blocks[pinnedIndex]
    : blocks.find((b) => line >= b.startLine && line <= b.endLine);
  if (!active) {
    if (line < blocks[0].startLine) {
      active = blocks[0];
    } else if (line > blocks[blocks.length - 1].endLine) {
      active = blocks[blocks.length - 1];
    } else {
      // Cursor is in a blank gap between two blocks: snap forward to the upcoming block.
      active = blocks.find((b) => b.startLine >= line) || blocks[blocks.length - 1];
    }
  }

  // Growing Wrapper: clamp to lines actually existing in the document so brand-new/empty
  // files wrap cleanly starting from line 1 and grow downwards as the learner types!
  const visibleStartLine0 = Math.min(Math.max(0, active.startLine - 1), maxDocLine - 1);
  const targetEndLine0 = Math.max(visibleStartLine0, active.endLine - 1);
  const visibleEndLine0 = Math.min(targetEndLine0, maxDocLine - 1);

  const completedBlocks = blocks
    .filter((b) => b.index < active.index && b.startLine <= maxDocLine)
    .map((b) => ({
      block: b,
      startLine0: Math.max(0, b.startLine - 1),
      endLine0: Math.min(Math.max(0, b.endLine - 1), maxDocLine - 1),
    }));

  return {
    block: active,
    visibleStartLine0,
    visibleEndLine0,
    completedBlocks,
  };
}

function formatInlinePill(block, maxChars = 54) {
  if (!block) return "";
  const compactTag = block.total > 1 ? `💡 [${block.index + 1}/${block.total}]` : "💡";
  if (maxChars < compactTag.length + 10) {
    return compactTag;
  }
  const prefix = `${compactTag} `;
  const preferred = String(block.stepTitle || block.explanation || "").replace(/\s+/g, " ").trim();
  const budget = Math.max(10, maxChars - prefix.length);
  const body = preferred.length > budget ? preferred.slice(0, budget - 1) + "…" : preferred;
  return prefix + body;
}

function buildBlockMarkdown(block, taskOrder) {
  const lines = [];
  const stepLabel = block.stepTitle ? ` — ${block.stepTitle}` : "";
  const header = block.total > 1
    ? `**💡 HollowGit #${taskOrder || ""} · Block ${block.index + 1}/${block.total}${stepLabel}** (\`L${block.startLine}–${block.endLine}\`)`
    : `**💡 HollowGit #${taskOrder || ""} · ${block.stepTitle || block.title}** (\`L${block.startLine}–${block.endLine}\`)`;
  lines.push(header);
  lines.push("");
  if (block.explanation) {
    lines.push(block.explanation);
  }
  if (Array.isArray(block.lineNotes) && block.lineNotes.length > 0) {
    lines.push("");
    lines.push("**Key Lines & Symbols:**");
    for (const note of block.lineNotes) {
      const lineTag = note.line ? `\`L${note.line}\` ` : "";
      const symTag = note.symbol ? `**\`${note.symbol}\`** — ` : "";
      lines.push(`- ${lineTag}${symTag}${note.meaning}`);
    }
  }
  if (block.isWalkthrough && block.goal) {
    lines.push("");
    lines.push(`**Goal:** ${block.goal}`);
  }
  if (block.whyHere) {
    lines.push("");
    lines.push(`**Why here:** ${block.whyHere}`);
  }
  if (Array.isArray(block.tradeoffs) && block.tradeoffs.length > 0) {
    lines.push("");
    lines.push("**Senior Tradeoffs:**");
    for (const note of block.tradeoffs) {
      lines.push(`- ${note}`);
    }
  }
  return lines.join("\n");
}

function makeBorderPalette(vscode, { border, bg }) {
  const create = (opts) => (vscode.window && typeof vscode.window.createTextEditorDecorationType === "function"
    ? vscode.window.createTextEditorDecorationType(opts)
    : { opts, dispose() {} });

  // Monaco renders `isWholeLine: true` overlays with inline `left:0;width:100%;` and content-box sizing,
  // which causes border widths (3px left + 1px right) to overflow and clip the right rounded corners.
  // Adding `box-sizing: border-box; max-width: calc(100% - 14px);` keeps all 4 rounded corners strictly
  // inside the visible editor width (including when editor.wordWrap is enabled or panes resize).
  const fitBox = "box-sizing: border-box; max-width: calc(100% - 14px);";

  return {
    single: create({
      isWholeLine: true,
      backgroundColor: bg,
      borderWidth: "1px 1px 1px 3px",
      borderStyle: "solid",
      borderColor: border,
      borderRadius: `6px; ${fitBox}`,
    }),
    top: create({
      isWholeLine: true,
      backgroundColor: bg,
      borderWidth: "1px 1px 0 3px",
      borderStyle: "solid",
      borderColor: border,
      borderRadius: `6px 6px 0 0; ${fitBox}`,
    }),
    mid: create({
      isWholeLine: true,
      backgroundColor: bg,
      borderWidth: "0 1px 0 3px",
      borderStyle: "solid",
      borderColor: border,
      borderRadius: `0; ${fitBox}`,
    }),
    bot: create({
      isWholeLine: true,
      backgroundColor: bg,
      borderWidth: "0 1px 1px 3px",
      borderStyle: "solid",
      borderColor: border,
      borderRadius: `0 0 6px 6px; ${fitBox}`,
    }),
  };
}

/**
 * 3-Layer Editor Block Teaching Controller:
 *  - Layer 1: Seamless 3-part rounded growing block wrapper + state transitions (active/pulse/error/pass)
 *  - Layer 2: Compact inline header pill + Rich Markdown Hover, plus optional vscode.comments Inline Teaching Card
 *  - Layer 3: Two-way active block synchronization with the Astryx sidebar
 */
class BlockTeachingController {
  constructor(vscode, getWorkspaceRoot, onActiveBlockChanged = null) {
    this.vscode = vscode;
    this.getWorkspaceRoot = getWorkspaceRoot;
    this.onActiveBlockChanged = typeof onActiveBlockChanged === "function" ? onActiveBlockChanged : null;

    this.activeDetail = null;
    this.blocks = [];
    this.activeBlockIndex = 0;
    this.visualState = "active"; // "active" | "pulse" | "pass"
    this.saveErrorLines = new Map(); // 0-based line -> diagnostic message from last save/check
    this._stateTimer = null;
    this._lastTargetKey = "";
    this._pinnedBlockIndex = null;
    this._pinnedCursorLine0 = null;
    this._mismatchCacheKey = "";
    this._mismatchCacheVal = [];

    this.palettes = {
      active: makeBorderPalette(vscode, {
        border: "rgba(59, 130, 246, 0.48)",
        bg: "rgba(59, 130, 246, 0.06)",
      }),
      pulse: makeBorderPalette(vscode, {
        border: "rgba(96, 165, 250, 0.88)",
        bg: "rgba(59, 130, 246, 0.14)",
      }),
      error: makeBorderPalette(vscode, {
        border: "rgba(239, 68, 68, 0.72)",
        bg: "rgba(239, 68, 68, 0.08)",
      }),
      pass: makeBorderPalette(vscode, {
        border: "rgba(34, 197, 94, 0.82)",
        bg: "rgba(34, 197, 94, 0.13)",
      }),
    };

    const createDec = (opts) => (vscode.window && typeof vscode.window.createTextEditorDecorationType === "function"
      ? vscode.window.createTextEditorDecorationType(opts)
      : { opts, dispose() {} });

    const fitBox = "box-sizing: border-box; max-width: calc(100% - 14px);";

    this.errorLineDecoration = createDec({
      isWholeLine: true,
      backgroundColor: "rgba(239, 68, 68, 0.16)",
      borderWidth: "0 0 0 3px",
      borderStyle: "solid",
      borderColor: "rgba(239, 68, 68, 0.92)",
      borderRadius: `2px; ${fitBox}`,
      overviewRulerColor: "rgba(239, 68, 68, 0.9)",
      overviewRulerLane: vscode.OverviewRulerLane ? vscode.OverviewRulerLane.Right : 4,
    });

    this.errorLineHintDecoration = createDec({
      after: {
        color: new vscode.ThemeColor("editorError.foreground"),
        fontStyle: "italic",
        margin: "0 0 0 14px",
      },
      rangeBehavior: vscode.DecorationRangeBehavior ? vscode.DecorationRangeBehavior.ClosedClosed : 1,
    });

    this.completedRail = createDec({
      isWholeLine: true,
      borderWidth: "0 0 0 2px",
      borderStyle: "solid",
      borderColor: "rgba(34, 197, 94, 0.45)",
    });

    this.pillDecoration = createDec({
      after: {
        color: new vscode.ThemeColor("editorCodeLens.foreground"),
        margin: "0 0 0 18px",
        fontStyle: "italic",
      },
      rangeBehavior: vscode.DecorationRangeBehavior ? vscode.DecorationRangeBehavior.ClosedClosed : 1,
    });

    this.commentController = null;
    this.activeThread = null;
    this._threadKey = "";
  }

  getMode() {
    const conf = this.vscode.workspace.getConfiguration("hollowgit");
    const mode = conf.get("blockTeachingMode", "compact");
    return ["compact", "card", "off"].includes(mode) ? mode : "compact";
  }

  setTaskTarget(detail, { editor = null, pulse = false, preserveState = false } = {}) {
    this.activeDetail = detail || null;
    this.blocks = extractTeachingBlocks(detail);
    const nextKey = detail && detail.task ? `${detail.task.id}:${this.blocks.length}` : "";
    const changedTask = nextKey !== this._lastTargetKey;
    this._lastTargetKey = nextKey;

    if (changedTask || !preserveState) {
      this.activeBlockIndex = 0;
      this.visualState = "active";
      this.saveErrorLines.clear();
      this._pinnedBlockIndex = null;
      this._pinnedCursorLine0 = null;
      this._clearStateTimer();
    }

    if (!detail) {
      this._disposeThread();
      this._clearEditorDecorations(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
      return;
    }

    if (pulse || changedTask) {
      this.triggerPulse(editor || (this.vscode.window && this.vscode.window.activeTextEditor), "pulse", 360);
    } else {
      this.refresh(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
    }
  }

  focusBlock(editor, blockIndex, durationMs = 420) {
    const idx = Math.max(0, Math.min(Number(blockIndex) || 0, Math.max(0, this.blocks.length - 1)));
    const ed = editor || (this.vscode.window && this.vscode.window.activeTextEditor);
    const cursorLine0 = ed && ed.selection && ed.selection.active ? ed.selection.active.line : 0;
    const block = this.blocks[idx];
    if (block && ed && ed.document && ed.document.lineCount < block.startLine) {
      this._pinnedBlockIndex = idx;
      this._pinnedCursorLine0 = cursorLine0;
    } else {
      this._pinnedBlockIndex = null;
      this._pinnedCursorLine0 = null;
    }
    this.activeBlockIndex = idx;
    this.triggerPulse(ed, "pulse", durationMs);
  }

  _clearStateTimer() {
    if (this._stateTimer) {
      clearTimeout(this._stateTimer);
      this._stateTimer = null;
    }
  }

  triggerPulse(editor, state = "pulse", durationMs = 360) {
    this._clearStateTimer();
    this.visualState = state;
    if (state === "pass") {
      this.saveErrorLines.clear();
    }
    this.refresh(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
    if (durationMs > 0) {
      this._stateTimer = setTimeout(() => {
        this._stateTimer = null;
        if (this.visualState === state) {
          this.visualState = "active";
          this.refresh(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
        }
      }, durationMs);
      if (typeof this._stateTimer.unref === "function") {
        this._stateTimer.unref();
      }
    }
  }

  setErrorState(editor, checks = [], directives = []) {
    this._clearStateTimer();
    // Keep the outer block wrapper calm blue; highlight ONLY the exact failing line(s) in red.
    this.visualState = "active";
    this.saveErrorLines.clear();
    const failed = Array.isArray(checks) ? checks.filter((c) => c && !c.ok && c.type !== "exec") : [];
    for (const chk of failed) {
      let line0 = null;
      if (/line\s+\d+/i.test(String(chk.detail || ""))) {
        line0 = parseErrorLine(chk.detail, 0);
      } else if (chk.type === "directive_match" && Array.isArray(directives) && directives.length) {
        line0 = Math.max(0, (directives[0].line || 1) - 1);
      }
      if (line0 !== null) {
        this.saveErrorLines.set(line0, `[${chk.type}] ${chk.detail}`);
      }
    }
    this.refresh(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
  }

  clearErrorOnEdit(editor) {
    this._pinnedBlockIndex = null;
    this._pinnedCursorLine0 = null;
    this.saveErrorLines.clear();
    if (this.visualState === "error") {
      this.visualState = "active";
    }
    this.refresh(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
  }

  triggerPassFlash(editor) {
    this.triggerPulse(editor || (this.vscode.window && this.vscode.window.activeTextEditor), "pass", 850);
  }

  _isTargetEditor(editor) {
    if (!editor || !editor.document || !editor.document.uri || !this.activeDetail || !this.activeDetail.task) {
      return false;
    }
    const ws = this.getWorkspaceRoot();
    if (!ws) return false;
    const tf = this.activeDetail.task.target && this.activeDetail.task.target.files
      ? this.activeDetail.task.target.files[0]
      : null;
    if (!tf) return false;
    const expected = path.join(ws, ...tf.path.split("/"));
    return pathsEqual(editor.document.uri.fsPath, expected);
  }

  _clearEditorDecorations(editor) {
    if (!editor || typeof editor.setDecorations !== "function") return;
    for (const palette of Object.values(this.palettes)) {
      editor.setDecorations(palette.single, []);
      editor.setDecorations(palette.top, []);
      editor.setDecorations(palette.mid, []);
      editor.setDecorations(palette.bot, []);
    }
    editor.setDecorations(this.errorLineDecoration, []);
    editor.setDecorations(this.errorLineHintDecoration, []);
    editor.setDecorations(this.completedRail, []);
    editor.setDecorations(this.pillDecoration, []);
  }

  _ensureCommentController() {
    if (this.commentController) return this.commentController;
    if (this.vscode.comments && typeof this.vscode.comments.createCommentController === "function") {
      this.commentController = this.vscode.comments.createCommentController(
        "hollowgit.blockTeaching",
        "HollowGit Teaching Note",
      );
    }
    return this.commentController;
  }

  _disposeThread() {
    if (this.activeThread) {
      try {
        this.activeThread.dispose();
      } catch {
        // Ignore dispose errors on already-closed editors.
      }
      this.activeThread = null;
      this._threadKey = "";
    }
  }

  _syncInlineCard(editor, block, startLine0) {
    const mode = this.getMode();
    if (mode !== "card" || !editor || !editor.document || !block) {
      this._disposeThread();
      return;
    }
    const ctrl = this._ensureCommentController();
    if (!ctrl || typeof ctrl.createCommentThread !== "function") return;

    const taskId = this.activeDetail && this.activeDetail.task ? this.activeDetail.task.id : "";
    const taskOrder = this.activeDetail && this.activeDetail.task ? this.activeDetail.task.order : "";
    const key = `${editor.document.uri.fsPath}:${taskId}:${block.index}:${startLine0}`;
    if (this._threadKey === key && this.activeThread) return;

    this._disposeThread();
    const mdText = buildBlockMarkdown(block, taskOrder);
    const body = typeof this.vscode.MarkdownString === "function"
      ? new this.vscode.MarkdownString(mdText)
      : mdText;
    const range = new this.vscode.Range(
      new this.vscode.Position(startLine0, 0),
      new this.vscode.Position(startLine0, 0),
    );
    const label = block.total > 1
      ? `HollowGit · Block ${block.index + 1}/${block.total} (L${block.startLine}–${block.endLine})`
      : `HollowGit · Task #${taskOrder} (L${block.startLine}–${block.endLine})`;

    const commentMode = this.vscode.CommentMode ? this.vscode.CommentMode.Preview : 1;
    const thread = ctrl.createCommentThread(editor.document.uri, range, [
      {
        body,
        mode: commentMode,
        author: { name: "HollowGit Guide" },
      },
    ]);
    thread.label = label;
    thread.canReply = false;
    thread.collapsibleState = this.vscode.CommentThreadCollapsibleState
      ? this.vscode.CommentThreadCollapsibleState.Expanded
      : 1;
    this.activeThread = thread;
    this._threadKey = key;
  }

  refresh(editor) {
    if (!editor || typeof editor.setDecorations !== "function") return null;
    const mode = this.getMode();
    if (mode === "off" || !this._isTargetEditor(editor) || !this.blocks.length) {
      this._clearEditorDecorations(editor);
      this._disposeThread();
      return null;
    }

    const doc = editor.document;
    const cursorLine0 = editor.selection && editor.selection.active ? editor.selection.active.line : 0;
    if (this._pinnedBlockIndex !== null && cursorLine0 !== this._pinnedCursorLine0) {
      this._pinnedBlockIndex = null;
      this._pinnedCursorLine0 = null;
    }
    const resolved = resolveActiveBlock(this.blocks, cursorLine0 + 1, doc.lineCount, this._pinnedBlockIndex);
    if (!resolved) {
      this._clearEditorDecorations(editor);
      this._disposeThread();
      return null;
    }

    const { block, visibleStartLine0, visibleEndLine0, completedBlocks } = resolved;
    const prevBlockIdx = this.activeBlockIndex;
    this.activeBlockIndex = block.index;

    // Trigger a subtle entrance pulse when the learner smoothly transitions to a new block.
    if (prevBlockIdx !== block.index && this.visualState === "active") {
      this.triggerPulse(editor, "pulse", 320);
      if (this.onActiveBlockChanged) {
        this.onActiveBlockChanged(block.index);
      }
      return resolved;
    }

    if (prevBlockIdx !== block.index && this.onActiveBlockChanged) {
      this.onActiveBlockChanged(block.index);
    }

    // Clear all palettes first, then paint the active state's seamless rounded wrapper.
    for (const [key, palette] of Object.entries(this.palettes)) {
      if (key !== this.visualState) {
        editor.setDecorations(palette.single, []);
        editor.setDecorations(palette.top, []);
        editor.setDecorations(palette.mid, []);
        editor.setDecorations(palette.bot, []);
      }
    }

    const taskOrder = this.activeDetail && this.activeDetail.task ? this.activeDetail.task.order : "";
    const hoverMdText = buildBlockMarkdown(block, taskOrder);
    const hoverMessage = typeof this.vscode.MarkdownString === "function"
      ? new this.vscode.MarkdownString(hoverMdText)
      : hoverMdText;

    const mkLineRange = (ln0) => {
      const text = ln0 < doc.lineCount ? doc.lineAt(ln0).text : "";
      return new this.vscode.Range(
        new this.vscode.Position(ln0, 0),
        new this.vscode.Position(ln0, text.length),
      );
    };

    const activePalette = this.palettes[this.visualState] || this.palettes.active;
    if (visibleStartLine0 === visibleEndLine0) {
      editor.setDecorations(activePalette.single, [{ range: mkLineRange(visibleStartLine0), hoverMessage }]);
      editor.setDecorations(activePalette.top, []);
      editor.setDecorations(activePalette.mid, []);
      editor.setDecorations(activePalette.bot, []);
    } else {
      editor.setDecorations(activePalette.single, []);
      editor.setDecorations(activePalette.top, [{ range: mkLineRange(visibleStartLine0), hoverMessage }]);
      const mids = [];
      for (let ln = visibleStartLine0 + 1; ln < visibleEndLine0; ln += 1) {
        mids.push({ range: mkLineRange(ln), hoverMessage });
      }
      editor.setDecorations(activePalette.mid, mids);
      editor.setDecorations(activePalette.bot, [{ range: mkLineRange(visibleEndLine0), hoverMessage }]);
    }

    // Subtle green left rail on earlier walkthrough blocks already completed above.
    const completedOpts = [];
    for (const c of completedBlocks) {
      for (let ln = c.startLine0; ln <= c.endLine0; ln += 1) {
        completedOpts.push({ range: mkLineRange(ln) });
      }
    }
    editor.setDecorations(this.completedRail, completedOpts);

    // Per-line red highlight ONLY on lines that actually have a typo or failed save check,
    // keeping the surrounding teaching block wrapper calm blue!
    const errorLinesMap = new Map(); // line0 -> { hoverText, hintText }
    const taskStatus = this.activeDetail && this.activeDetail.status;
    if (this.visualState !== "pass" && taskStatus !== "passed") {
      const expectedPrefix = this.activeDetail && this.activeDetail.expected_prefix;
      if (expectedPrefix) {
        const docVer = typeof doc.version === "number" ? doc.version : -1;
        const cacheKey = docVer >= 0
          ? `${doc.uri ? doc.uri.fsPath : ""}:${docVer}:${cursorLine0}:${this._lastTargetKey}`
          : "";
        let liveMismatches;
        if (cacheKey && cacheKey === this._mismatchCacheKey) {
          liveMismatches = this._mismatchCacheVal;
        } else {
          const docLines = [];
          for (let i = 0; i < doc.lineCount; i += 1) {
            docLines.push(doc.lineAt(i).text);
          }
          liveMismatches = findLineMismatches(docLines, expectedPrefix, cursorLine0);
          this._mismatchCacheKey = cacheKey;
          this._mismatchCacheVal = liveMismatches;
        }
        for (const m of liveMismatches) {
          if (m.docLine0 < 0 || m.docLine0 >= doc.lineCount) continue;
          const fence = m.targetLine ? markdownFenceFor(m.targetLine) : "```";
          const hoverText = m.targetLine
            ? `**HollowGit · Line ${m.docLine0 + 1} differs from target (L${m.targetLineNumber})**\n\n${fence}\n${m.targetLine}\n${fence}`
            : `**HollowGit · Unexpected line ${m.docLine0 + 1}**`;
          const hintText = m.targetLine
            ? formatCompactHint(m.typedLine, m.targetLine, m.targetLineNumber, 46)
            : "";
          errorLinesMap.set(m.docLine0, { hoverText, hintText });
        }
      }
      for (const [ln0, msg] of this.saveErrorLines.entries()) {
        if (ln0 < 0 || ln0 >= doc.lineCount) continue;
        const existing = errorLinesMap.get(ln0);
        if (existing) {
          existing.hoverText = `${existing.hoverText}\n\n${msg}`;
        } else {
          errorLinesMap.set(ln0, {
            hoverText: `**HollowGit · Line ${ln0 + 1} check failed**\n\n${msg}`,
            hintText: "",
          });
        }
      }
    }

    const errorLineOpts = [];
    const errorHintOpts = [];
    const pillLine0 = visibleStartLine0 !== cursorLine0 ? visibleStartLine0 : -1;
    for (const [ln0, info] of errorLinesMap.entries()) {
      const errHover = typeof this.vscode.MarkdownString === "function"
        ? new this.vscode.MarkdownString(info.hoverText)
        : info.hoverText;
      errorLineOpts.push({ range: mkLineRange(ln0), hoverMessage: errHover });
      // Show a compact inline hint on non-cursor wrong lines (never collide with Ghost Text
      // on cursorLine0 or the block header pill on visibleStartLine0).
      if (info.hintText && ln0 !== cursorLine0 && ln0 !== pillLine0) {
        const lineText = doc.lineAt(ln0).text;
        const endPos = new this.vscode.Position(ln0, lineText.length);
        errorHintOpts.push({
          range: new this.vscode.Range(endPos, endPos),
          hoverMessage: errHover,
          renderOptions: {
            after: { contentText: info.hintText },
          },
        });
      }
    }
    editor.setDecorations(this.errorLineDecoration, errorLineOpts);
    editor.setDecorations(this.errorLineHintDecoration, errorHintOpts);

    // Compact inline pill on the block header line ONLY when cursor is on a different line,
    // so Ghost Text on the cursor line stays 100% unobstructed!
    // Budget pill length dynamically based on header line length & editor.wordWrap so it never
    // stretches horizontal scrollWidth beyond the editor viewport or forces awkward line wraps.
    if (visibleStartLine0 !== cursorLine0) {
      const headerText = doc.lineAt(visibleStartLine0).text;
      const editorConf = this.vscode.workspace && typeof this.vscode.workspace.getConfiguration === "function"
        ? this.vscode.workspace.getConfiguration("editor", doc.uri)
        : null;
      const wordWrap = editorConf ? String(editorConf.get("wordWrap", "off") || "off") : "off";
      const lineBudget = wordWrap !== "off" ? 56 : 74;
      const pillBudget = Math.max(0, Math.min(54, lineBudget - headerText.length));
      const endPos = new this.vscode.Position(visibleStartLine0, headerText.length);
      editor.setDecorations(this.pillDecoration, [{
        range: new this.vscode.Range(endPos, endPos),
        hoverMessage,
        renderOptions: {
          after: {
            contentText: formatInlinePill(block, pillBudget),
          },
        },
      }]);
    } else {
      editor.setDecorations(this.pillDecoration, []);
    }

    // Layer 2 optional Expanded Inline Teaching Card (vscode.comments).
    this._syncInlineCard(editor, block, visibleStartLine0);
    return resolved;
  }

  clear(editor) {
    this._clearStateTimer();
    this.activeDetail = null;
    this.blocks = [];
    this.activeBlockIndex = 0;
    this.visualState = "active";
    this.saveErrorLines.clear();
    this._lastTargetKey = "";
    this._pinnedBlockIndex = null;
    this._pinnedCursorLine0 = null;
    this._mismatchCacheKey = "";
    this._mismatchCacheVal = [];
    this._disposeThread();
    this._clearEditorDecorations(editor || (this.vscode.window && this.vscode.window.activeTextEditor));
  }

  dispose() {
    this._clearStateTimer();
    this._disposeThread();
    if (this.commentController && typeof this.commentController.dispose === "function") {
      this.commentController.dispose();
      this.commentController = null;
    }
    for (const palette of Object.values(this.palettes)) {
      palette.single.dispose();
      palette.top.dispose();
      palette.mid.dispose();
      palette.bot.dispose();
    }
    this.errorLineDecoration.dispose();
    this.errorLineHintDecoration.dispose();
    this.completedRail.dispose();
    this.pillDecoration.dispose();
  }
}

module.exports = {
  BlockTeachingController,
  buildBlockMarkdown,
  extractTeachingBlocks,
  formatInlinePill,
  resolveActiveBlock,
};
