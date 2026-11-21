"use strict";

const state = {
  info: null,
  roadmap: null,
  selectedTaskId: null,
  taskDetail: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(text) {
  return String(text)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

async function apiGet(url) {
  const resp = await fetch(url);
  return resp.json();
}

async function apiPost(url, body) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return resp.json();
}

function showFeedback(kind, message) {
  const bar = $("feedbackBar");
  bar.className = "feedback-bar " + kind;
  bar.textContent = message;
  bar.hidden = false;
}

function clearFeedback() {
  $("feedbackBar").hidden = true;
}

function renderTopbar() {
  const health = state.info && state.info.server_health;
  const pill = $("serverHealth");
  if (health && health.ok) {
    pill.textContent = "Server OK" + (health.llm_enabled ? " · LLM" : " · Deterministic");
    pill.className = "server-pill up";
  } else {
    pill.textContent = "Server Offline";
    pill.className = "server-pill down";
  }

  const badges = $("statusBadges");
  badges.innerHTML = "";
  if (!state.roadmap) {
    $("repoMeta").textContent = "No repository loaded";
    $("progressWrap").hidden = true;
    return;
  }

  const r = state.roadmap;
  $("repoMeta").textContent = `${r.repo.owner}/${r.repo.name} @ ${r.repo.head_sha.slice(0, 7)}`;
  const items = [
    { text: `history: ${r.history_trust}`, cls: r.history_trust === "verified" ? "ok" : "warn" },
    { text: `teaching: ${r.teaching_status}`, cls: r.teaching_status === "enriched" ? "ok" : "" },
    { text: r.session.cached_from_server ? "plan: cache hit" : "plan: fresh", cls: r.session.cached_from_server ? "ok" : "" },
  ];
  for (const item of items) {
    const span = document.createElement("span");
    span.className = "badge " + item.cls;
    span.textContent = item.text;
    badges.appendChild(span);
  }

  $("progressWrap").hidden = false;
  $("progressText").textContent = `${r.progress.passed} / ${r.progress.total} (${r.progress.percent}%)`;
  $("progressFill").style.width = `${r.progress.percent}%`;
}

function renderSidebar() {
  const pane = $("roadmapPane");
  const provPane = $("provisioningPane");
  pane.innerHTML = "";
  provPane.innerHTML = "";

  if (!state.roadmap) {
    $("provCount").textContent = "0";
    return;
  }

  const r = state.roadmap;
  $("provCount").textContent = String(r.provisioning.length);

  const tasksByPhase = new Map();
  for (const task of r.tasks) {
    const pid = task.phase.id;
    if (!tasksByPhase.has(pid)) tasksByPhase.set(pid, []);
    tasksByPhase.get(pid).push(task);
  }

  for (const phase of r.phases) {
    const list = tasksByPhase.get(phase.id) || [];
    if (!list.length) continue;
    const group = document.createElement("div");
    group.className = "phase-group";

    const header = document.createElement("div");
    header.className = "phase-title";
    header.textContent = `${phase.order}. ${phase.name} (${list.length})`;
    group.appendChild(header);

    for (const task of list) {
      const btn = document.createElement("button");
      btn.className = "task-item " + task.status + (task.id === state.selectedTaskId ? " selected" : "");
      btn.innerHTML = `
        <div class="task-item-main">
          <div class="task-item-title">${task.order}. ${escapeHtml(task.title)}</div>
          <div class="task-item-sub">${escapeHtml(task.path)} · L${task.start_line}-${task.end_line}${task.tier === "milestone" ? " · MILESTONE" : ""}</div>
        </div>
        <span class="dot ${task.status}" title="${task.status}"></span>
      `;
      btn.addEventListener("click", () => selectTask(task.id));
      group.appendChild(btn);
    }
    pane.appendChild(group);
  }

  for (const entry of r.provisioning) {
    const div = document.createElement("div");
    div.className = "prov-item";
    div.innerHTML = `
      <div class="prov-path">${escapeHtml(entry.path)}</div>
      <div class="prov-meta">${escapeHtml(entry.reason)} · not_retyped · sha256:${escapeHtml(entry.sha256.slice(0, 10))}</div>
    `;
    provPane.appendChild(div);
  }
}

function renderTaskDetail() {
  if (!state.taskDetail) {
    $("emptyState").hidden = false;
    $("taskView").hidden = true;
    $("saveCheckBtn").disabled = true;
    $("reloadDiskBtn").disabled = true;
    $("fillTargetBtn").disabled = true;
    $("milestoneBar").hidden = true;
    return;
  }

  $("emptyState").hidden = true;
  $("taskView").hidden = false;

  const d = state.taskDetail;
  const task = d.task;
  const tf = task.target.files[0];
  const ref = tf.source_ref;

  $("taskKicker").textContent = `Task #${task.order} · Phase ${task.phase.name} · ${tf.mode} · ${d.language}`;
  $("taskTitle").textContent = task.title;
  const pill = $("taskStatusPill");
  pill.textContent = d.status.replace("_", " ");
  pill.className = "status-pill " + d.status;

  // Teaching
  const t = task.teaching || {};
  let teachingHtml = `
    <div class="teaching-row"><strong>Goal:</strong> ${escapeHtml(t.goal || "")}</div>
    <div class="teaching-row"><strong>Why here:</strong> ${escapeHtml(t.why_here || "")}</div>
    <div class="teaching-row"><strong>History:</strong> ${escapeHtml(t.history_note || "")}</div>
  `;
  if (t.walkthrough && t.walkthrough.length) {
    teachingHtml += `<div class="teaching-row"><strong>Walkthrough:</strong><ul>` +
      t.walkthrough.map((w) => `<li><code>L${w.start_line}-${w.end_line}</code> ${escapeHtml(w.text)}</li>`).join("") +
      `</ul></div>`;
  }
  if (t.senior_tradeoffs && t.senior_tradeoffs.length) {
    teachingHtml += `<div class="teaching-row"><strong>Tradeoffs:</strong><ul>` +
      t.senior_tradeoffs.map((x) => `<li>${escapeHtml(x)}</li>`).join("") +
      `</ul></div>`;
  }
  $("teachingBody").innerHTML = teachingHtml;

  // Checks
  const lastByType = new Map();
  for (const res of d.last_checks || []) {
    lastByType.set(res.type, res);
  }
  const checksHtml = task.pass.checks.map((chk) => {
    const res = lastByType.get(chk.type);
    let badge = `<span class="check-pending">PENDING</span>`;
    let detail = chk.type === "exec" ? `milestone ${chk.milestone_id}` : (chk.normalizer || chk.path || "");
    if (res) {
      badge = res.ok ? `<span class="check-ok">PASS</span>` : `<span class="check-fail">FAIL</span>`;
      detail = res.detail || detail;
    } else if (chk.type === "exec" && d.milestone_result) {
      badge = d.milestone_result.ok ? `<span class="check-ok">PASS</span>` : `<span class="check-fail">${escapeHtml(d.milestone_result.code)}</span>`;
      detail = d.milestone_result.command;
    }
    return `<div class="check-row"><span><code>${escapeHtml(chk.type)}</code> · ${escapeHtml(detail)}</span>${badge}</div>`;
  }).join("");
  $("checksBody").innerHTML = checksHtml;

  // Target reference code with directive badges
  const dirLines = new Set((d.directives || []).map((x) => x.line));
  const lines = d.target_code.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  const startLine = Math.max(1, ref.start_line || 1);
  $("targetRangeMeta").textContent = `${tf.path} · lines ${ref.start_line}-${ref.end_line} (${ref.end_byte - ref.start_byte} B)`;
  $("targetCode").innerHTML = lines.map((line, i) => {
    const ln = startLine + i;
    const dirMark = dirLines.has(ln) ? "D" : "";
    return `<div class="code-line"><span class="code-ln">${ln}</span><span class="code-dir" title="Directive comment">${dirMark}</span><span class="code-txt">${escapeHtml(line)}</span></div>`;
  }).join("");

  // Editor pane
  $("editorFilePath").textContent = tf.path + (d.learner_exists ? "" : " (new file)");
  $("workspacePathHint").textContent = state.roadmap.session.workspace_dir;
  $("codeEditor").value = d.learner_code;
  $("saveCheckBtn").disabled = false;
  $("reloadDiskBtn").disabled = false;
  $("fillTargetBtn").disabled = false;

  // Milestone bar
  if (d.milestone) {
    $("milestoneBar").hidden = false;
    $("milestoneBarTitle").textContent = `Milestone ${d.milestone.id} (${d.milestone.detected_from})`;
    $("milestoneBarCmd").textContent = d.milestone.commands.map((c) => c.command).join(" && ");
    $("openMilestoneModalBtn").disabled = d.status === "locked";
  } else {
    $("milestoneBar").hidden = true;
  }
}

async function selectTask(taskId) {
  state.selectedTaskId = taskId;
  clearFeedback();
  renderSidebar();
  const data = await apiGet(`/api/session/task?id=${encodeURIComponent(taskId)}`);
  if (!data.ok) {
    showFeedback("err", data.message || "Failed to load task");
    return;
  }
  state.taskDetail = data.detail;
  renderTaskDetail();
}

async function refreshAll(preferredTaskId) {
  state.info = await apiGet("/api/info");
  const r = await apiGet("/api/session/roadmap");
  if (r.ok && r.active) {
    state.roadmap = r.roadmap;
    renderTopbar();
    renderSidebar();
    const tid = preferredTaskId || state.selectedTaskId || r.roadmap.progress.active_task_id;
    if (tid) {
      await selectTask(tid);
    }
  } else {
    state.roadmap = null;
    state.taskDetail = null;
    renderTopbar();
    renderSidebar();
    renderTaskDetail();
  }
}

async function saveAndCheck() {
  if (!state.taskDetail) return;
  const tf = state.taskDetail.task.target.files[0];
  $("saveCheckBtn").disabled = true;
  try {
    const res = await apiPost("/api/session/save", {
      path: tf.path,
      content: $("codeEditor").value,
      task_id: state.taskDetail.task.id,
    });
    if (res.roadmap) state.roadmap = res.roadmap;
    renderTopbar();
    renderSidebar();

    if (res.regressed && res.regressed.length) {
      showFeedback("warn", `Regression detected: ${res.regressed.join(", ")} broke. Relocked ${res.relocked.length} dependent task(s).`);
    } else if (res.task_passed) {
      showFeedback("ok", `Task passed! Next unlocked task ready.`);
      const nextId = res.roadmap.progress.active_task_id;
      await selectTask(nextId || state.taskDetail.task.id);
      return;
    } else if (res.milestone_ready) {
      showFeedback("warn", `Code checks passed! Click "Run Milestone Tests..." to approve and execute the test suite.`);
    } else if (!res.deps_satisfied) {
      showFeedback("warn", res.error || "Task is locked until its dependencies pass.");
    } else {
      const failed = (res.checks || []).filter((c) => !c.ok).map((c) => `${c.type}: ${c.detail}`);
      showFeedback("err", "Check failed — " + (failed.join("; ") || res.error || "code differs"));
    }
    await selectTask(state.taskDetail.task.id);
  } finally {
    $("saveCheckBtn").disabled = false;
  }
}

async function reloadFromDisk() {
  if (!state.taskDetail) return;
  const tf = state.taskDetail.task.target.files[0];
  const res = await apiPost("/api/session/check", {
    path: tf.path,
    task_id: state.taskDetail.task.id,
  });
  if (res.roadmap) state.roadmap = res.roadmap;
  renderTopbar();
  renderSidebar();
  await selectTask(state.taskDetail.task.id);
  showFeedback(res.ok ? "ok" : "warn", res.ok ? "Reloaded from disk: checks PASS" : "Reloaded from disk: checks did not pass yet");
}

function openNewModal() {
  $("initError").hidden = true;
  const grid = $("quickSources");
  grid.innerHTML = "";
  for (const item of (state.info && state.info.quick_sources) || []) {
    const btn = document.createElement("button");
    btn.className = "quick-btn";
    btn.type = "button";
    btn.innerHTML = `<span>${escapeHtml(item.label)}</span><span class="badge">${escapeHtml(item.badge)}</span>`;
    btn.addEventListener("click", () => {
      $("sourceInput").value = item.source;
    });
    grid.appendChild(btn);
  }
  $("newSessionModal").hidden = false;
  $("sourceInput").focus();
}

function closeNewModal() {
  $("newSessionModal").hidden = true;
}

async function startSession() {
  const source = $("sourceInput").value.trim();
  if (!source) {
    $("initError").textContent = "Please enter a GitHub URL or choose a quick-start repo.";
    $("initError").hidden = false;
    return;
  }
  $("confirmInitBtn").disabled = true;
  $("confirmInitBtn").textContent = "Cloning & planning...";
  $("initError").hidden = true;
  try {
    const res = await apiPost("/api/session/init", {
      source,
      include_excerpts: $("excerptsCheck").checked,
    });
    if (!res.ok) {
      $("initError").textContent = `${res.error || "Error"}: ${res.message || "Failed to initialize session"}`;
      $("initError").hidden = false;
      return;
    }
    state.roadmap = res.roadmap;
    state.selectedTaskId = res.roadmap.progress.active_task_id;
    closeNewModal();
    renderTopbar();
    renderSidebar();
    if (state.selectedTaskId) {
      await selectTask(state.selectedTaskId);
    }
    showFeedback("ok", `Session ready at ${res.workspace} (${res.roadmap.progress.total} tasks, ${res.roadmap.provisioning.length} provisioned files).`);
  } finally {
    $("confirmInitBtn").disabled = false;
    $("confirmInitBtn").textContent = "Clone & Build Plan";
  }
}

function openMilestoneModal() {
  if (!state.taskDetail || !state.taskDetail.milestone) return;
  const m = state.taskDetail.milestone;
  $("modalMileCmd").textContent = m.commands.map((c) => c.command).join(" && ");
  $("modalMileCwd").textContent = state.roadmap.session.workspace_dir;
  $("consentCheck").checked = false;
  $("trustCheck").checked = false;
  $("milestoneOutput").hidden = true;
  $("milestoneOutput").textContent = "";
  $("milestoneModal").hidden = false;
}

async function executeMilestone() {
  if (!state.taskDetail) return;
  $("confirmMilestoneBtn").disabled = true;
  $("confirmMilestoneBtn").textContent = "Running tests...";
  try {
    const res = await apiPost("/api/session/milestone", {
      task_id: state.taskDetail.task.id,
      consent: $("consentCheck").checked,
      workspace_trust: $("trustCheck").checked,
    });
    const out = $("milestoneOutput");
    out.hidden = false;
    if (res.result) {
      out.textContent = `[${res.result.code}] exit=${res.result.exit_code} (${res.result.duration_s}s)\n${res.result.output_tail || res.result.error || ""}`;
    } else {
      out.textContent = res.error || res.message || JSON.stringify(res, null, 2);
    }
    if (res.roadmap) {
      state.roadmap = res.roadmap;
      renderTopbar();
      renderSidebar();
      await selectTask(res.roadmap.progress.active_task_id || state.taskDetail.task.id);
    }
    showFeedback(res.ok ? "ok" : "err", res.ok ? "Milestone tests PASSED!" : `Milestone did not pass (${res.code || "failed"}).`);
  } finally {
    $("confirmMilestoneBtn").disabled = false;
    $("confirmMilestoneBtn").textContent = "Run Tests Locally";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("openNewModalBtn").addEventListener("click", openNewModal);
  $("emptyStartBtn").addEventListener("click", openNewModal);
  $("closeNewModalBtn").addEventListener("click", closeNewModal);
  $("cancelNewModalBtn").addEventListener("click", closeNewModal);
  $("confirmInitBtn").addEventListener("click", startSession);
  $("saveCheckBtn").addEventListener("click", saveAndCheck);
  $("reloadDiskBtn").addEventListener("click", reloadFromDisk);
  $("fillTargetBtn").addEventListener("click", () => {
    if (state.taskDetail) {
      $("codeEditor").value = state.taskDetail.expected_prefix;
      showFeedback("warn", "Filled expected prefix into editor. Press Save & Check (Ctrl+S) or modify it to test AST/directive checks.");
    }
  });
  $("openMilestoneModalBtn").addEventListener("click", openMilestoneModal);
  $("closeMilestoneModalBtn").addEventListener("click", () => { $("milestoneModal").hidden = true; });
  $("cancelMilestoneBtn").addEventListener("click", () => { $("milestoneModal").hidden = true; });
  $("confirmMilestoneBtn").addEventListener("click", executeMilestone);

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      const which = tab.dataset.tab;
      $("roadmapPane").hidden = which !== "roadmap";
      $("provisioningPane").hidden = which !== "provisioning";
    });
  });

  $("codeEditor").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      saveAndCheck();
    } else if (event.key === "Tab") {
      event.preventDefault();
      const el = event.target;
      const start = el.selectionStart;
      const end = el.selectionEnd;
      el.value = el.value.slice(0, start) + "    " + el.value.slice(end);
      el.selectionStart = el.selectionEnd = start + 4;
    }
  });

  refreshAll();
});
