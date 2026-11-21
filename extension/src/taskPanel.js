"use strict";

function escapeHtml(text) {
  return String(text || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function renderTaskHtml(detail) {
  const task = detail.task;
  const tf = task.target.files[0];
  const ref = tf.source_ref;
  const t = task.teaching || {};
  const dirLines = new Set((detail.directives || []).map((d) => d.line));
  const lines = String(detail.target_code || "").split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  const startLine = Math.max(1, ref.start_line || 1);

  const codeHtml = lines.map((line, i) => {
    const ln = startLine + i;
    const mark = dirLines.has(ln) ? "D" : " ";
    return `<div class="line"><span class="ln">${ln}</span><span class="dir">${mark}</span><code>${escapeHtml(line)}</code></div>`;
  }).join("");

  const checksHtml = (detail.last_checks || []).map((c) => (
    `<div class="chk ${c.ok ? "ok" : "fail"}"><b>${escapeHtml(c.type)}</b>: ${escapeHtml(c.detail)}</div>`
  )).join("") || `<div class="muted">Save ${escapeHtml(tf.path)} in your workspace to run AST+closure checks.</div>`;

  const milestoneResultHtml = detail.milestone_result
    ? `<div class="mile-res ${detail.milestone_result.ok ? "ok" : "fail"}">
         <div><b>Last run:</b> ${escapeHtml(detail.milestone_result.code)} (exit ${escapeHtml(detail.milestone_result.exit_code)}, ${escapeHtml(detail.milestone_result.duration_s)}s)</div>
         ${detail.milestone_result.output_tail ? `<pre class="mile-out">${escapeHtml(detail.milestone_result.output_tail)}</pre>` : ""}
       </div>`
    : "";

  const milestoneHintHtml = detail.milestone && !["milestone_pending", "passed"].includes(detail.status)
    ? `<div class="muted" style="margin-top:6px;">Complete and save <code>${escapeHtml(tf.path)}</code> first — AST checks must pass before milestone tests can run.</div>`
    : "";

  const milestoneHtml = detail.milestone
    ? `<div class="card warn">
         <h3>Milestone ${escapeHtml(detail.milestone.id)}</h3>
         <p>Command: <code>${escapeHtml(detail.milestone.commands.map((c) => c.command).join(" && "))}</code></p>
         <button id="runMilestoneBtn">Run Milestone Tests (Consent Required)</button>
         ${milestoneHintHtml}
         ${milestoneResultHtml}
       </div>`
    : "";

  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  body { font-family: var(--vscode-font-family, sans-serif); padding: 14px; color: var(--vscode-foreground); background: var(--vscode-editor-background); }
  h1 { font-size: 18px; margin: 0 0 6px; }
  .kicker { font-size: 12px; opacity: 0.75; margin-bottom: 4px; }
  .card { border: 1px solid var(--vscode-panel-border, #333); border-radius: 6px; padding: 10px 12px; margin: 12px 0; }
  .warn { border-color: #d97706; }
  .chk.ok { color: #22c55e; }
  .chk.fail { color: #ef4444; }
  .mile-res { margin-top: 10px; font-size: 12px; }
  .mile-res.ok { color: #22c55e; }
  .mile-res.fail { color: #ef4444; }
  .mile-out { background: rgba(0,0,0,0.3); padding: 8px; border-radius: 4px; overflow-x: auto; max-height: 220px; color: var(--vscode-foreground); white-space: pre-wrap; }
  .muted { opacity: 0.75; font-size: 12px; }
  .code { font-family: var(--vscode-editor-font-family, monospace); font-size: 12.5px; overflow-x: auto; background: rgba(0,0,0,0.2); padding: 10px; border-radius: 6px; }
  .line { display: flex; gap: 10px; white-space: pre; }
  .ln { min-width: 32px; text-align: right; opacity: 0.5; user-select: none; }
  .dir { min-width: 12px; color: #f59e0b; font-weight: bold; user-select: none; }
  button { padding: 6px 12px; cursor: pointer; background: var(--vscode-button-background, #2563eb); color: var(--vscode-button-foreground, #fff); border: none; border-radius: 4px; }
  button.secondary { background: var(--vscode-button-secondaryBackground, #334155); color: var(--vscode-button-secondaryForeground, #fff); }
  .actions { display: flex; gap: 8px; flex-wrap: wrap; margin: 10px 0 4px; }
</style>
</head>
<body>
  <div class="kicker">Task #${task.order} · ${escapeHtml(task.phase.name)} · ${escapeHtml(tf.mode)} · Status: ${escapeHtml(detail.status)}</div>
  <h1>${escapeHtml(task.title)}</h1>
  <div class="actions">
    <button id="openTaskFileBtn">Open ${escapeHtml(tf.path)} in Editor (Ghost Guide)</button>
    <button id="toggleGhostBtn" class="secondary">Toggle Inline Ghost Mode</button>
  </div>
  <div class="card">
    <div><b>File:</b> <code>${escapeHtml(tf.path)}</code> (lines ${ref.start_line}-${ref.end_line})</div>
    <div><b>Goal:</b> ${escapeHtml(t.goal)}</div>
    <div><b>Why here:</b> ${escapeHtml(t.why_here)}</div>
    <div><b>History:</b> ${escapeHtml(t.history_note)}</div>
  </div>
  <div class="card">
    <h3>Checks (AST+closure)</h3>
    ${checksHtml}
  </div>
  ${milestoneHtml}
  <div class="card">
    <h3>Target Reference (from local clone blob)</h3>
    <div class="code">${codeHtml}</div>
  </div>
  <script>
    const vscode = acquireVsCodeApi();
    const openBtn = document.getElementById("openTaskFileBtn");
    if (openBtn) {
      openBtn.addEventListener("click", () => vscode.postMessage({ type: "openTaskFile", taskId: ${JSON.stringify(task.id)} }));
    }
    const toggleBtn = document.getElementById("toggleGhostBtn");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => vscode.postMessage({ type: "toggleGhostText" }));
    }
    const btn = document.getElementById("runMilestoneBtn");
    if (btn) {
      btn.addEventListener("click", () => vscode.postMessage({ type: "runMilestone", taskId: ${JSON.stringify(task.id)} }));
    }
  </script>
</body>
</html>`;
}

module.exports = { renderTaskHtml };
