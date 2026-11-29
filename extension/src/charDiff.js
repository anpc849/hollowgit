"use strict";

const { markdownFenceFor } = require("./pathUtils");

const MAX_DIFF_CHARS = 240;
const AUTO_CLOSED_TRAILING_RE = /^["'`)}\]:,;]+$/;

function charClass(ch) {
  if (!ch) return "none";
  if (/\s/.test(ch)) return "space";
  if (/[A-Za-z_]/.test(ch)) return "alpha";
  if (/[0-9]/.test(ch)) return "digit";
  return "punct";
}

function formatVisibleChar(text, maxLen = 14) {
  const raw = String(text || "");
  if (!raw) return "";
  const visible = raw
    .replace(/\t/g, "⇥")
    .replace(/ /g, "␣");
  if (visible.length > maxLen) {
    return visible.slice(0, maxLen - 1) + "…";
  }
  return visible;
}

/**
 * Compute character-level edit operations between `typedLine` and `targetLine`.
 *
 * Operation types:
 * - "extra":   typed characters that should be deleted (`startCol..endCol` in typedLine)
 * - "missing": target characters omitted at `startCol` (zero-width insertion point in typedLine)
 * - "wrong":   typed characters that should be replaced (`startCol..endCol` in typedLine)
 *
 * When `isActiveLine` is true (learner is still typing mid-line), aligns `typedLine`
 * against the best-matching prefix of `targetLine` so untyped tail characters are not
 * falsely flagged as missing.
 */
function computeLineCharDiff(typedLine, targetLine, { isActiveLine = false, cursorCol = null } = {}) {
  const fullTyped = String(typedLine || "");
  const fullTarget = String(targetLine || "");

  let effectiveTyped = fullTyped;
  if (
    isActiveLine
    && typeof cursorCol === "number"
    && cursorCol >= 0
    && cursorCol < fullTyped.length
  ) {
    const trailing = fullTyped.slice(cursorCol);
    if (trailing.trim() !== "" && AUTO_CLOSED_TRAILING_RE.test(trailing.trim())) {
      effectiveTyped = fullTyped.slice(0, cursorCol);
    }
  }

  const typed = effectiveTyped.slice(0, MAX_DIFF_CHARS);
  const target = fullTarget.slice(0, MAX_DIFF_CHARS);
  const m = typed.length;
  const n = target.length;

  if (!m && !n) {
    return {
      ops: [],
      primaryKind: "none",
      tooDivergent: false,
      matchedTargetLen: 0,
      remainingTarget: "",
    };
  }
  if (!m) {
    if (isActiveLine) {
      return {
        ops: [],
        primaryKind: "none",
        tooDivergent: false,
        matchedTargetLen: 0,
        remainingTarget: fullTarget,
      };
    }
    return {
      ops: [{ type: "missing", startCol: 0, endCol: 0, typed: "", expected: target }],
      primaryKind: "missing",
      tooDivergent: target.length > 16,
      matchedTargetLen: n,
      remainingTarget: "",
    };
  }
  if (!n) {
    return {
      ops: [{ type: "extra", startCol: 0, endCol: m, typed, expected: "" }],
      primaryKind: "extra",
      tooDivergent: m > 16,
      matchedTargetLen: 0,
      remainingTarget: "",
    };
  }

  // Optimal String Alignment (Damerau-Levenshtein) DP table (m+1) x (n+1)
  // so adjacent character swaps like `itmes` -> `items` are cleanly reported
  // as a single wrong span (`"me" -> "em"`) instead of separate extra + missing ops.
  const dp = Array.from({ length: m + 1 }, () => new Uint16Array(n + 1));
  for (let i = 0; i <= m; i += 1) dp[i][0] = i;
  for (let j = 0; j <= n; j += 1) dp[0][j] = j;

  for (let i = 1; i <= m; i += 1) {
    const c1 = typed.charCodeAt(i - 1);
    const row = dp[i];
    const prev = dp[i - 1];
    for (let j = 1; j <= n; j += 1) {
      const c2 = target.charCodeAt(j - 1);
      const subCost = c1 === c2 ? 0 : 1;
      let best = prev[j - 1] + subCost;
      const delCost = prev[j] + 1;
      if (delCost < best) best = delCost;
      const insCost = row[j - 1] + 1;
      if (insCost < best) best = insCost;
      if (
        i > 1
        && j > 1
        && c1 === target.charCodeAt(j - 2)
        && typed.charCodeAt(i - 2) === c2
        && c1 !== typed.charCodeAt(i - 2)
      ) {
        const transCost = dp[i - 2][j - 2] + 1;
        if (transCost < best) best = transCost;
      }
      row[j] = best;
    }
  }

  let bestJ = n;
  if (isActiveLine) {
    let minDist = Infinity;
    for (let j = 0; j <= n; j += 1) {
      if (dp[m][j] < minDist) {
        minDist = dp[m][j];
      }
    }
    const candidates = [];
    for (let j = 0; j <= n; j += 1) {
      if (dp[m][j] === minDist) candidates.push(j);
    }

    const lastTyped = typed[m - 1];
    const isDoubledKeystroke = m >= 2 && typed[m - 1] === typed[m - 2];

    const scoreCandidate = (j) => {
      // Lower score wins.
      const endMatches = j > 0 && lastTyped === target[j - 1];
      if (endMatches) {
        // Strong preference for aligning the last typed character to a matching target char
        // (e.g. `item(` -> `items(` detects missing `s` cleanly).
        return -100 + Math.abs(j - m) * 0.1;
      }
      // Mistake is at the very last typed char: disambiguate extra vs wrong.
      if (j === m) {
        const expectedAtEnd = j > 0 ? target[j - 1] : "";
        const classMismatch = charClass(lastTyped) !== charClass(expectedAtEnd);
        if (isDoubledKeystroke && lastTyped !== expectedAtEnd) {
          return 20; // Prefer j = m - 1 (extra repeated keystroke like `itemss`).
        }
        if (classMismatch) {
          return 15; // Prefer j = m - 1 (extra letter before `(` like `itemsx` vs `items()`).
        }
        return -10; // Same class & not doubled (e.g. `itemz` vs `items`) -> wrong char.
      }
      if (j < m) {
        // Pure trailing extra characters (e.g. `itemss`, `itemsss`, `itemsxyz` before `()`):
        // prefer the prefix `j` with the cleanest preceding match (`dp[j][j]`).
        return dp[j][j] * 10 + (m - j) * 0.5;
      }
      return 30 + Math.abs(j - m);
    };

    candidates.sort((a, b) => scoreCandidate(a) - scoreCandidate(b) || a - b);
    bestJ = candidates[0];
  }

  // Backtrack from (m, bestJ) to (0, 0).
  // When tied on duplicate characters (e.g. `itemss` vs `items` or `pas` vs `pass`),
  // prefer attributing the extra/missing edit to the rightmost duplicate character.
  const rawOps = [];
  let i = m;
  let j = bestJ;
  while (i > 0 || j > 0) {
    const cur = dp[i][j];
    const canDel = i > 0 && dp[i - 1][j] + 1 === cur;
    const canIns = j > 0 && dp[i][j - 1] + 1 === cur;
    const isMatch = i > 0 && j > 0 && typed[i - 1] === target[j - 1] && dp[i - 1][j - 1] === cur;
    const canSub = i > 0 && j > 0 && typed[i - 1] !== target[j - 1] && dp[i - 1][j - 1] + 1 === cur;
    const canTrans = (
      i > 1
      && j > 1
      && typed[i - 1] === target[j - 2]
      && typed[i - 2] === target[j - 1]
      && typed[i - 1] !== typed[i - 2]
      && dp[i - 2][j - 2] + 1 === cur
    );

    if (canDel && (!isMatch || dp[i - 1][j] < dp[i - 1][j - 1])) {
      rawOps.push({ type: "extra", startCol: i - 1, endCol: i, typed: typed[i - 1], expected: "" });
      i -= 1;
    } else if (canIns && (!isMatch || dp[i][j - 1] < dp[i - 1][j - 1])) {
      rawOps.push({ type: "missing", startCol: i, endCol: i, typed: "", expected: target[j - 1] });
      j -= 1;
    } else if (isMatch) {
      i -= 1;
      j -= 1;
    } else if (canTrans) {
      rawOps.push({
        type: "wrong",
        startCol: i - 2,
        endCol: i,
        typed: typed.slice(i - 2, i),
        expected: target.slice(j - 2, j),
      });
      i -= 2;
      j -= 2;
    } else if (canSub) {
      rawOps.push({ type: "wrong", startCol: i - 1, endCol: i, typed: typed[i - 1], expected: target[j - 1] });
      i -= 1;
      j -= 1;
    } else if (i > 0) {
      rawOps.push({ type: "extra", startCol: i - 1, endCol: i, typed: typed[i - 1], expected: "" });
      i -= 1;
    } else {
      rawOps.push({ type: "missing", startCol: i, endCol: i, typed: "", expected: target[j - 1] });
      j -= 1;
    }
  }

  rawOps.reverse();

  // Pass 1: Merge contiguous ops of the same type.
  const mergedSame = [];
  for (const op of rawOps) {
    const prev = mergedSame[mergedSame.length - 1];
    if (prev && prev.type === op.type && prev.endCol === op.startCol) {
      prev.endCol = op.endCol;
      prev.typed += op.typed;
      prev.expected += op.expected;
    } else {
      mergedSame.push({ ...op });
    }
  }

  // Pass 2: Merge adjacent extra+missing or missing+extra touching the same boundary into "wrong"
  // (e.g. transposition `itmes` -> `items` becomes wrong `"me" -> "em"` instead of extra + missing).
  const ops = [];
  for (const op of mergedSame) {
    const prev = ops[ops.length - 1];
    if (
      prev
      && prev.endCol === op.startCol
      && (
        (prev.type === "extra" && op.type === "missing")
        || (prev.type === "missing" && op.type === "extra")
        || (prev.type === "wrong" && (op.type === "extra" || op.type === "missing"))
        || ((prev.type === "extra" || prev.type === "missing") && op.type === "wrong")
      )
    ) {
      prev.type = "wrong";
      prev.endCol = op.endCol;
      prev.typed += op.typed;
      prev.expected += op.expected;
    } else {
      ops.push(op);
    }
  }

  // Classify dominant mistake type.
  const types = new Set(ops.map((o) => o.type));
  let primaryKind = "none";
  if (types.size === 1) {
    primaryKind = ops[0].type;
  } else if (types.size > 1) {
    primaryKind = "mixed";
  }

  const changedChars = ops.reduce(
    (sum, op) => sum + Math.max(op.typed.length, op.expected.length),
    0,
  );
  const denom = Math.max(1, m, bestJ);
  const tooDivergent = ops.length > 4 || (changedChars > 4 && (changedChars / denom) > 0.55);

  return {
    ops,
    primaryKind,
    tooDivergent,
    matchedTargetLen: bestJ,
    remainingTarget: fullTarget.slice(bestJ),
  };
}

function formatSingleOpCompact(op) {
  if (!op) return "";
  if (op.type === "extra") {
    return `✕ Extra "${formatVisibleChar(op.typed, 10)}"`;
  }
  if (op.type === "missing") {
    return `+ Missing "${formatVisibleChar(op.expected, 10)}"`;
  }
  return `≠ "${formatVisibleChar(op.typed, 8)}" → "${formatVisibleChar(op.expected, 8)}"`;
}

/**
 * Format a compact, distinct inline badge describing the exact typo category
 * (Extra / Missing / Wrong) for the right-side editor hint.
 */
function formatCharDiffBadge(diff, targetLineNumber, maxChars = 48) {
  if (!diff || !Array.isArray(diff.ops) || !diff.ops.length || diff.tooDivergent) {
    return "";
  }
  if (diff.ops.length === 1) {
    let text = formatSingleOpCompact(diff.ops[0]);
    const rem = String(diff.remainingTarget || "");
    if (diff.ops[0].type === "extra" && rem && text.length + rem.length + 8 <= maxChars) {
      text += ` · next ${formatVisibleChar(rem, 12)}`;
    }
    if (text.length > maxChars) {
      text = text.slice(0, maxChars - 1) + "…";
    }
    return text;
  }

  const parts = diff.ops.slice(0, 2).map((op) => {
    if (op.type === "extra") return `✕"${formatVisibleChar(op.typed, 6)}"`;
    if (op.type === "missing") return `+"${formatVisibleChar(op.expected, 6)}"`;
    return `≠"${formatVisibleChar(op.typed, 5)}"→"${formatVisibleChar(op.expected, 5)}"`;
  });
  if (diff.ops.length > 2) {
    parts.push(`+${diff.ops.length - 2} more`);
  }
  let text = parts.join(" · ");
  if (text.length > maxChars) {
    text = text.slice(0, maxChars - 1) + "…";
  }
  return text || `L${targetLineNumber}`;
}

/**
 * Build a rich Markdown hover explaining every character-level difference on a line.
 */
function buildCharDiffHover(diff, docLineNumber, targetLineNumber, targetLine) {
  const lines = [`**HollowGit · Line ${docLineNumber} (Target L${targetLineNumber})**`];
  if (diff && Array.isArray(diff.ops) && diff.ops.length && !diff.tooDivergent) {
    lines.push("");
    for (const op of diff.ops.slice(0, 6)) {
      if (op.type === "extra") {
        lines.push(`- **Extra** at col ${op.startCol + 1}: remove \`${formatVisibleChar(op.typed, 20)}\``);
      } else if (op.type === "missing") {
        lines.push(`- **Missing** at col ${op.startCol + 1}: insert \`${formatVisibleChar(op.expected, 20)}\``);
      } else {
        lines.push(`- **Wrong** at col ${op.startCol + 1}: \`${formatVisibleChar(op.typed, 16)}\` → expected \`${formatVisibleChar(op.expected, 16)}\``);
      }
    }
  }
  if (targetLine) {
    const fence = markdownFenceFor(targetLine);
    lines.push("", `${fence}\n${targetLine}\n${fence}`);
  }
  return lines.join("\n");
}

module.exports = {
  buildCharDiffHover,
  computeLineCharDiff,
  formatCharDiffBadge,
  formatVisibleChar,
};
