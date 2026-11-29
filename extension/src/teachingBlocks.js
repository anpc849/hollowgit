"use strict";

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

module.exports = {
  extractTeachingBlocks,
};
