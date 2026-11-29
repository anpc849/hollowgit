"use strict";

const { buildCharDiffHover, computeLineCharDiff, formatCharDiffBadge } = require("./charDiff");
const { markdownFenceFor, relativePosixIfInside } = require("./pathUtils");
const { extractTeachingBlocks } = require("./teachingBlocks");

function looseNormalise(line) {
  return String(line || "")
    .trim()
    .replace(/'/g, '"')
    .replace(/[;,]$/, "")
    .replace(/\s+/g, " ");
}

const DIRECTIVE_COMMENT_RE = /^#\s*(?:noqa|type:|pragma:|pylint:|fmt:|isort:|ruff:|pyright:)/i;

function isCommentOnlyLine(trimmed) {
  if (!trimmed) return false;
  if (trimmed.startsWith("#")) {
    return !DIRECTIVE_COMMENT_RE.test(trimmed);
  }
  return trimmed.startsWith("//") || trimmed.startsWith("/*") || trimmed.startsWith("* ");
}

function stripTrailingComment(line) {
  const s = String(line || "");
  let quote = null;
  let escaped = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (quote) {
      if (ch === "\\") {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
    } else if (ch === "#") {
      const before = s.slice(0, i);
      return before.trim() ? before : s;
    } else if (ch === "/" && s[i + 1] === "/") {
      const before = s.slice(0, i);
      return before.trim() ? before : s;
    }
  }
  return s;
}

function canonicalTokenNorm(line) {
  const base = looseNormalise(stripTrailingComment(line));
  if (!base) return "";
  return base
    .replace(/\s*([=+\-*/%<>!&|^~:,()[\]{}])\s*/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

function levenshteinDistance(a, b) {
  const s1 = String(a || "").slice(0, 200);
  const s2 = String(b || "").slice(0, 200);
  const m = s1.length;
  const n = s2.length;
  if (m === 0) return n;
  if (n === 0) return m;
  let prev = new Array(n + 1);
  let curr = new Array(n + 1);
  for (let j = 0; j <= n; j++) prev[j] = j;
  for (let i = 1; i <= m; i++) {
    curr[0] = i;
    const c1 = s1.charCodeAt(i - 1);
    for (let j = 1; j <= n; j++) {
      const cost = c1 === s2.charCodeAt(j - 1) ? 0 : 1;
      curr[j] = Math.min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost);
    }
    const tmp = prev;
    prev = curr;
    curr = tmp;
  }
  return prev[n];
}

function leadingAnchor(normLine) {
  const s = String(normLine || "");
  const assign = s.match(/^([A-Za-z_][\w.]*)\s*(?:=|\+=|-=|\*=|\/=)/);
  if (assign) return `assign:${assign[1]}`;
  const decl = s.match(/^(?:async\s+)?(def|class|function)\s+([A-Za-z_]\w*)/);
  if (decl) return `${decl[1]}:${decl[2]}`;
  const imp = s.match(/^(from\s+[A-Za-z_][\w.]*\s+import|import\s+[A-Za-z_][\w.]*)/);
  if (imp) return `imp:${imp[1]}`;
  return "";
}

function linesMatchExactlyOrLoosely(typedRaw, targetRaw) {
  const trimmed = String(typedRaw || "").trim();
  const targetTrimmed = String(targetRaw || "").trim();
  if (targetTrimmed === trimmed) return true;
  const normTyped = looseNormalise(typedRaw);
  const normTarget = looseNormalise(targetRaw);
  if (normTarget === normTyped) return true;
  const canonTyped = canonicalTokenNorm(typedRaw);
  const canonTarget = canonicalTokenNorm(targetRaw);
  return Boolean(canonTyped && canonTarget && canonTyped === canonTarget);
}

function fuzzyLineSimilarity(typedRaw, targetRaw) {
  const normTyped = looseNormalise(typedRaw);
  const normTarget = looseNormalise(targetRaw);
  if (!normTyped || !normTarget) return 0;
  if (isCommentOnlyLine(normTyped) !== isCommentOnlyLine(normTarget)) return 0;

  const maxLen = Math.max(normTyped.length, normTarget.length);
  let score = 1 - (levenshteinDistance(normTyped, normTarget) / maxLen);

  // Incomplete prefix attempt (e.g. user pressed Enter halfway through a line).
  if (normTyped.length >= 6 && normTarget.startsWith(normTyped)) {
    score = Math.max(score, 0.78);
  }
  // Same assignment variable / function or class declaration / import statement.
  const a1 = leadingAnchor(normTyped);
  const a2 = leadingAnchor(normTarget);
  if (a1 && a1 === a2) {
    score = Math.max(score, 0.72);
  }
  return score;
}

function isPrefixOfTarget(typedRaw, targetRaw) {
  const t = String(typedRaw || "");
  const tgt = String(targetRaw || "");
  if (!t.trim()) return true;
  if (tgt.startsWith(t)) return true;
  if (tgt.trimStart().startsWith(t.trimStart())) return true;
  const normT = looseNormalise(t);
  const normTgt = looseNormalise(tgt);
  return Boolean(normT && normTgt.startsWith(normT));
}

/**
 * Align typed document lines against target lines.
 *
 * - Exact / AST-loose matches advance `tPtr` with zero mismatch.
 * - Extra user comments and blank lines are ignored cleanly.
 * - Fuzzy typo attempts (e.g. `LANGUAGES.item()` vs `LANGUAGES.items()`) advance `tPtr`
 *   past that target line (so the next line does NOT repeat the same suggestion!) while
 *   recording the exact document line in `mismatches` for per-line red highlighting.
 */
function alignLinesWithTarget(docLines, targetLines, upToLineExclusive, { activeCursorLine0 = -1 } = {}) {
  let tPtr = 0;
  const mismatches = [];
  const limitDoc = Math.max(0, Math.min(upToLineExclusive, docLines.length));

  const nextNonBlankTarget = (fromIdx, maxSpan = 4) => {
    const end = Math.min(targetLines.length, fromIdx + maxSpan);
    for (let k = fromIdx; k < end; k++) {
      if (targetLines[k].trim() !== "") return k;
    }
    return -1;
  };

  for (let i = 0; i < limitDoc && tPtr < targetLines.length; i++) {
    const raw = docLines[i] || "";
    const trimmed = raw.trim();
    if (!trimmed) {
      if (targetLines[tPtr].trim() === "") {
        tPtr += 1;
      }
      continue;
    }

    // 1. Exact or AST-equivalent loose match within lookahead window.
    let matchedAt = -1;
    const exactLimit = Math.min(targetLines.length, tPtr + 6);
    for (let k = tPtr; k < exactLimit; k++) {
      if (linesMatchExactlyOrLoosely(raw, targetLines[k])) {
        matchedAt = k;
        break;
      }
    }
    if (matchedAt >= 0) {
      tPtr = matchedAt + 1;
      continue;
    }

    // 2. User-added ordinary comment when upcoming target line is code -> ignore gracefully.
    const nextCodeK = nextNonBlankTarget(tPtr, 4);
    if (isCommentOnlyLine(trimmed) && (nextCodeK < 0 || !isCommentOnlyLine(targetLines[nextCodeK].trim()))) {
      continue;
    }

    // 3. If this is the active line currently being typed and it is still a valid prefix
    //    of the next target code line, do NOT mark it as a mismatch!
    if (i === activeCursorLine0 && nextCodeK >= 0 && isPrefixOfTarget(raw, targetLines[nextCodeK])) {
      tPtr = nextCodeK + 1;
      continue;
    }

    // 4. Fuzzy match for a typo'd attempt at an upcoming target line so we advance past it
    //    instead of repeating the same suggestion on the following line.
    let bestK = -1;
    let bestScore = 0;
    const fuzzyStart = nextCodeK >= 0 ? nextCodeK : tPtr;
    const fuzzyLimit = Math.min(targetLines.length, fuzzyStart + 3);
    for (let k = fuzzyStart; k < fuzzyLimit; k++) {
      if (targetLines[k].trim() === "") continue;
      const sc = fuzzyLineSimilarity(raw, targetLines[k]);
      if (sc > bestScore) {
        bestScore = sc;
        bestK = k;
      }
    }

    const bestTarget = bestK >= 0 ? targetLines[bestK] : "";
    const maxLen = Math.max(looseNormalise(raw).length, looseNormalise(bestTarget).length);
    const threshold = maxLen <= 8 ? 0.60 : 0.55;

    // Lookahead guard: don't steal targetLines[bestK] if a line right below already matches it cleanly.
    let matchedBelow = false;
    if (bestK >= 0 && bestScore >= threshold) {
      const lookBelowEnd = Math.min(docLines.length, i + 4);
      for (let j = i + 1; j < lookBelowEnd; j++) {
        if (docLines[j] && docLines[j].trim() && linesMatchExactlyOrLoosely(docLines[j], targetLines[bestK])) {
          matchedBelow = true;
          break;
        }
      }
    }

    if (bestK >= 0 && bestScore >= threshold && !matchedBelow) {
      mismatches.push({
        docLine0: i,
        targetLineIndex: bestK,
        targetLineNumber: bestK + 1,
        targetLine: targetLines[bestK],
        typedLine: raw,
        kind: "typo",
      });
      tPtr = bestK + 1;
    } else if (nextCodeK >= 0) {
      mismatches.push({
        docLine0: i,
        targetLineIndex: nextCodeK,
        targetLineNumber: nextCodeK + 1,
        targetLine: targetLines[nextCodeK],
        typedLine: raw,
        kind: "mismatch",
      });
    }
  }

  return { tPtr, mismatches };
}

/**
 * Find specific 0-based document lines that diverge from `expectedPrefix` (for per-line red error highlighting).
 */
function findLineMismatches(docLines, expectedPrefix, activeCursorLine0 = -1) {
  const targetLines = splitTargetLines(expectedPrefix);
  if (!targetLines.length || (targetLines.length === 1 && targetLines[0] === "")) {
    return [];
  }
  const { mismatches } = alignLinesWithTarget(docLines, targetLines, docLines.length, { activeCursorLine0 });
  return mismatches;
}

/**
 * Resolve the target line aligned to a specific 0-based document line.
 */
function findTargetLineForDocLine(docLines, expectedPrefix, docLine0) {
  const targetLines = splitTargetLines(expectedPrefix);
  if (!targetLines.length || (targetLines.length === 1 && targetLines[0] === "")) {
    return null;
  }
  if (!Array.isArray(docLines) || docLine0 < 0 || docLine0 >= docLines.length) {
    return null;
  }
  const { tPtr } = alignLinesWithTarget(docLines, targetLines, docLine0);
  let idx = tPtr;
  if (String(docLines[docLine0] || "").trim() !== "") {
    while (idx < targetLines.length && targetLines[idx].trim() === "") {
      idx += 1;
    }
  }
  if (idx >= targetLines.length) return null;
  return {
    targetLineIndex: idx,
    targetLineNumber: idx + 1,
    targetLine: targetLines[idx],
  };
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
 * Resolve the exclusive 0-based end index in `targetLines` for multi-line ghost text.
 *
 * When the active task has LLM walkthrough blocks (`isWalkthrough: true`), ghost text
 * aligns strictly to the active walkthrough block (e.g. L1-2, then L4-6) instead of
 * bleeding across block boundaries into the next section.
 */
function resolveGhostSliceEnd(targetLines, tPtr, teachingBlocks, maxLines = 6, maxBlockLines = 20) {
  const clampedFallback = Math.max(1, Math.min(20, Number(maxLines) || 6));
  const defaultEnd = Math.min(targetLines.length, tPtr + clampedFallback);

  if (clampedFallback <= 1) {
    return Math.min(targetLines.length, tPtr + 1);
  }
  if (!Array.isArray(teachingBlocks) || !teachingBlocks.length) {
    return defaultEnd;
  }
  const walkthroughBlocks = teachingBlocks.filter(
    (b) => b && b.isWalkthrough && Number(b.startLine) > 0 && Number(b.endLine) >= Number(b.startLine),
  );
  if (!walkthroughBlocks.length) {
    return defaultEnd;
  }

  // Anchor to the first upcoming non-blank target line at/after tPtr so sitting on a
  // blank separator line between Block N and Block N+1 smoothly previews Block N+1.
  let anchorIdx = tPtr;
  while (anchorIdx < targetLines.length && targetLines[anchorIdx].trim() === "") {
    anchorIdx += 1;
  }
  if (anchorIdx >= targetLines.length) {
    return tPtr;
  }
  const anchorLine1 = anchorIdx + 1;

  const exact = walkthroughBlocks.find((b) => anchorLine1 >= b.startLine && anchorLine1 <= b.endLine);
  const blockCap = Math.max(1, Math.min(20, Number(maxBlockLines) || 20));
  if (exact) {
    return Math.min(targetLines.length, exact.endLine, tPtr + blockCap);
  }

  // Gap before an upcoming walkthrough block: stop right before that block so we
  // never bleed into it while still allowing uncovered prefix lines to be typed.
  const upcoming = walkthroughBlocks.find((b) => b.startLine > anchorLine1);
  if (upcoming) {
    return Math.min(targetLines.length, upcoming.startLine - 1, defaultEnd);
  }

  // Past the last walkthrough block: fall back safely to standard line window.
  return defaultEnd;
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
 * @param {number} [maxLines=6] Maximum lines of ghost text to show (fallback / cap).
 * @param {object} [options] Optional sync settings (`teachingBlocks`, `maxBlockLines`).
 * @returns {{ kind: "inline" | "hint" | "done", text: string, targetLine: string, targetLineNumber: number } | null}
 */
function computeGhostSuggestion(docLines, cursorLine, cursorCol, expectedPrefix, maxLines = 6, options = {}) {
  const targetLines = splitTargetLines(expectedPrefix);
  if (!targetLines.length || (targetLines.length === 1 && targetLines[0] === "")) {
    return null;
  }

  // Advance target pointer across lines already typed above the cursor (including typo'd
  // near-matches so the next line advances instead of repeating the same suggestion).
  const safeCursorLine = Math.max(0, Math.min(cursorLine, docLines.length - 1));
  let { tPtr } = alignLinesWithTarget(docLines, targetLines, safeCursorLine);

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
  const teachingBlocks = options && Array.isArray(options.teachingBlocks) ? options.teachingBlocks : null;
  const maxBlockLines = options && options.maxBlockLines ? options.maxBlockLines : 20;
  const hasWalkthroughBlocks = Boolean(
    teachingBlocks && teachingBlocks.some((b) => b && b.isWalkthrough),
  );
  const sliceEnd = resolveGhostSliceEnd(targetLines, tPtr, teachingBlocks, clampedMax, maxBlockLines);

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

    const computeExtra = () => {
      if (sliceEnd <= tPtr + 1) return [];
      const slice = targetLines.slice(tPtr + 1, sliceEnd);
      if (hasWalkthroughBlocks) {
        // Trim any trailing blank line included at the tail of an LLM block range.
        while (slice.length > 0 && slice[slice.length - 1].trim() === "") {
          slice.pop();
        }
      }
      return slice;
    };

    let text = firstLineRest;
    if (allowMultiLine) {
      const extra = computeExtra();
      if (extra.length) {
        text += "\n" + extra.join("\n");
      }
    }
    if (!text && !hasAutoClosedTrailing && restBelowIsEmpty) {
      // Current line is complete; preview next line(s) within the active block/window.
      const extra = computeExtra();
      if (extra.length) {
        text = "\n" + extra.join("\n");
      }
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

    const closedClosed = vscode.DecorationRangeBehavior
      ? vscode.DecorationRangeBehavior.ClosedClosed
      : undefined;

    this.hintDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: new vscode.ThemeColor("editorWarning.foreground"),
        fontStyle: "italic",
        margin: "0 0 0 12px",
      },
      rangeBehavior: closedClosed,
    });

    this.hintExtraDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: "#fca5a5",
        backgroundColor: "rgba(239, 68, 68, 0.16)",
        border: "1px solid rgba(248, 113, 113, 0.45)",
        fontStyle: "normal",
        fontWeight: "600",
        margin: "0 0 0 12px",
        textDecoration: "none; padding: 0 6px; border-radius: 4px;",
      },
      light: {
        after: {
          color: "#b91c1c",
          backgroundColor: "rgba(239, 68, 68, 0.12)",
          border: "1px solid rgba(220, 38, 38, 0.45)",
        },
      },
      rangeBehavior: closedClosed,
    });

    this.hintMissingDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: "#7dd3fc",
        backgroundColor: "rgba(56, 189, 248, 0.16)",
        border: "1px dashed rgba(56, 189, 248, 0.55)",
        fontStyle: "normal",
        fontWeight: "600",
        margin: "0 0 0 12px",
        textDecoration: "none; padding: 0 6px; border-radius: 4px;",
      },
      light: {
        after: {
          color: "#0369a1",
          backgroundColor: "rgba(14, 165, 233, 0.12)",
          border: "1px dashed rgba(2, 132, 199, 0.60)",
        },
      },
      rangeBehavior: closedClosed,
    });

    this.hintWrongDecoration = vscode.window.createTextEditorDecorationType({
      after: {
        color: "#fcd34d",
        backgroundColor: "rgba(245, 158, 11, 0.16)",
        border: "1px solid rgba(251, 191, 36, 0.45)",
        fontStyle: "normal",
        fontWeight: "600",
        margin: "0 0 0 12px",
        textDecoration: "none; padding: 0 6px; border-radius: 4px;",
      },
      light: {
        after: {
          color: "#b45309",
          backgroundColor: "rgba(245, 158, 11, 0.14)",
          border: "1px solid rgba(217, 119, 6, 0.50)",
        },
      },
      rangeBehavior: closedClosed,
    });
  }

  _clearHintDecorations(editor) {
    if (!editor || typeof editor.setDecorations !== "function") return;
    editor.setDecorations(this.hintDecoration, []);
    editor.setDecorations(this.hintExtraDecoration, []);
    editor.setDecorations(this.hintMissingDecoration, []);
    editor.setDecorations(this.hintWrongDecoration, []);
  }

  getMode() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    return cfg.get("ghostTextMode", "inline");
  }

  getMaxLines() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    return cfg.get("ghostTextLines", 6);
  }

  getMaxLinesInfo() {
    const cfg = this.vscode.workspace.getConfiguration("hollowgit");
    const maxLines = cfg.get("ghostTextLines", 6);
    let isExplicit = false;
    if (cfg && typeof cfg.inspect === "function") {
      const info = cfg.inspect("ghostTextLines");
      if (info && (
        info.globalValue !== undefined
        || info.workspaceValue !== undefined
        || info.workspaceFolderValue !== undefined
      )) {
        isExplicit = true;
      }
    }
    return { maxLines, isExplicit };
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
      blocks: extractTeachingBlocks(detail),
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
    return relativePosixIfInside(ws, fsPath);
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
    const { maxLines, isExplicit } = this.getMaxLinesInfo();
    const suggestion = computeGhostSuggestion(
      this._docLines(document),
      position.line,
      position.character,
      target.expectedPrefix,
      maxLines,
      {
        teachingBlocks: target.blocks,
        maxBlockLines: isExplicit ? maxLines : 20,
      },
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
      this._clearHintDecorations(editor);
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
      this._clearHintDecorations(editor);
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
      this._clearHintDecorations(editor);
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
        this._clearHintDecorations(editor);
        return;
      }
      editor.setDecorations(this.overlayDecoration, []);
      this._clearHintDecorations(editor);
      return;
    }

    // Use color-coded typo badge when the learner's current line diverges from target.
    editor.setDecorations(this.overlayDecoration, []);
    this._clearHintDecorations(editor);
    if (suggestion.kind === "hint" && suggestion.targetLine) {
      const diff = computeLineCharDiff(currentLineText, suggestion.targetLine, {
        isActiveLine: true,
        cursorCol: pos.character,
      });
      const badge = formatCharDiffBadge(diff, suggestion.targetLineNumber, 48);
      const compact = badge || formatCompactHint(currentLineText, suggestion.targetLine, suggestion.targetLineNumber, 48);
      const lineRange = new this.vscode.Range(new this.vscode.Position(pos.line, 0), endPos);
      const hoverRaw = badge
        ? buildCharDiffHover(diff, pos.line + 1, suggestion.targetLineNumber, suggestion.targetLine)
        : `**HollowGit Target (Line ${suggestion.targetLineNumber})**\n\n${markdownFenceFor(suggestion.targetLine)}\n${suggestion.targetLine}\n${markdownFenceFor(suggestion.targetLine)}`;
      const hoverMessage = this.vscode.MarkdownString
        ? new this.vscode.MarkdownString(hoverRaw)
        : hoverRaw;

      let targetDec = this.hintDecoration;
      if (badge) {
        if (diff.primaryKind === "extra") targetDec = this.hintExtraDecoration;
        else if (diff.primaryKind === "missing") targetDec = this.hintMissingDecoration;
        else if (diff.primaryKind === "wrong") targetDec = this.hintWrongDecoration;
      }

      editor.setDecorations(targetDec, [{
        range: lineRange,
        hoverMessage,
        renderOptions: {
          after: { contentText: compact },
        },
      }]);
    }
  }

  dispose() {
    if (this._triggerTimer) {
      clearTimeout(this._triggerTimer);
      this._triggerTimer = null;
    }
    this.overlayDecoration.dispose();
    this.hintDecoration.dispose();
    this.hintExtraDecoration.dispose();
    this.hintMissingDecoration.dispose();
    this.hintWrongDecoration.dispose();
  }
}

module.exports = {
  alignLinesWithTarget,
  computeGhostSuggestion,
  computeSmartTabAction,
  findLineMismatches,
  findTargetLineForDocLine,
  formatCompactHint,
  GhostTextController,
  resolveGhostSliceEnd,
};
