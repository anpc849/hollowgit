"use strict";

function escapeHtml(text) {
  if (text === null || text === undefined) return "";
  return String(text)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

const STATUS_BADGE = {
  passed: { icon: "✓", cls: "passed", label: "passed" },
  unlocked: { icon: "▶", cls: "unlocked", label: "unlocked" },
  milestone_pending: { icon: "⚑", cls: "milestone", label: "tests pending" },
  regressed: { icon: "!", cls: "regressed", label: "regressed" },
  locked: { icon: "·", cls: "locked", label: "locked" },
};

const LLM_LANGUAGES = [
  { code: "en", label: "English (en)" },
  { code: "vi", label: "Tiếng Việt / Vietnamese (vi)" },
  { code: "zh", label: "中文 / Chinese (zh)" },
  { code: "ja", label: "日本語 / Japanese (ja)" },
  { code: "ko", label: "한국어 / Korean (ko)" },
  { code: "es", label: "Español / Spanish (es)" },
  { code: "fr", label: "Français / French (fr)" },
  { code: "de", label: "Deutsch / German (de)" },
  { code: "pt", label: "Português / Portuguese (pt)" },
  { code: "hi", label: "हिन्दी / Hindi (hi)" },
];

const LLM_PROVIDERS = [
  { id: "auto", label: "Auto (API key / env, else offline)", defaultModel: "", defaultBaseUrl: "", needsKey: true },
  { id: "ollama", label: "Ollama (Local, Free)", defaultModel: "qwen2.5-coder:7b", defaultBaseUrl: "http://127.0.0.1:11434/v1", needsKey: false },
  { id: "lmstudio", label: "LM Studio (Local, Free)", defaultModel: "local-model", defaultBaseUrl: "http://127.0.0.1:1234/v1", needsKey: false },
  { id: "openrouter", label: "OpenRouter (BYOK)", defaultModel: "google/gemini-2.5-flash", defaultBaseUrl: "https://openrouter.ai/api/v1", needsKey: true },
  { id: "openai", label: "OpenAI (BYOK)", defaultModel: "gpt-4o-mini", defaultBaseUrl: "https://api.openai.com/v1", needsKey: true },
  { id: "gemini", label: "Google Gemini (BYOK)", defaultModel: "gemini-2.5-flash", defaultBaseUrl: "https://generativelanguage.googleapis.com/v1beta/openai", needsKey: true },
  { id: "custom", label: "Custom OpenAI-Compatible", defaultModel: "gpt-4o-mini", defaultBaseUrl: "", needsKey: false },
  { id: "off", label: "Off (100% Deterministic Offline)", defaultModel: "", defaultBaseUrl: "", needsKey: false },
];

function renderEnvSection(preflight, repoEnv, readmeContext = null) {
  const ready = preflight ? preflight.ready : true;
  const missing = preflight ? preflight.missingCount : 0;
  const checks = (preflight && preflight.checks) || [];

  const rows = checks.map((c) => {
    const cls = c.ok ? "ok" : (c.required ? "fail" : "opt");
    const mark = c.ok ? "✓" : (c.required ? "✗" : "○");
    const reqTag = c.required ? "" : " <span class='muted'>(optional)</span>";
    return `<div class="env-row ${cls}"><span class="env-mark">${mark}</span><div><b>${escapeHtml(c.label)}</b>${reqTag}<div class="muted">${escapeHtml(c.detail)}</div></div></div>`;
  }).join("");

  let venvCard = "";
  if (repoEnv && repoEnv.kind === "python") {
    const venvOk = Boolean(repoEnv.ready && repoEnv.path);
    const deps = (repoEnv.dep_files || []).join(", ") || "none detected";
    const pyVer = repoEnv.python_version ? `Python ${repoEnv.python_version}` : "Python";
    const reqLabel = repoEnv.required_python
      ? ` · Required: <code>${escapeHtml(repoEnv.required_python)}</code> (${escapeHtml(repoEnv.required_source || "repo")})`
      : "";
    const mismatchWarn = repoEnv.required_python && repoEnv.version_match === false
      ? `<div class="env-row fail" style="margin-top:4px;"><span class="env-mark">!</span><div>Python version mismatch — click <b>Change Python</b> (with <code>uv</code> installed) to recreate venv with <code>${escapeHtml(repoEnv.required_python)}</code>.</div></div>`
      : "";
    const prereqs = readmeContext && Array.isArray(readmeContext.prerequisites) && readmeContext.prerequisites.length
      ? `<div class="muted" style="margin:4px 0;"><b>README prerequisites:</b> ${escapeHtml(readmeContext.prerequisites.join("; "))}</div>`
      : "";
    venvCard = `
      <div class="subcard">
        <div class="row-between">
          <b>Isolated Repo Env</b>
          <span class="pill ${venvOk ? (repoEnv.version_match === false ? "milestone" : "passed") : "regressed"}">${venvOk ? escapeHtml(`${pyVer} (${repoEnv.creator || "venv"})`) : "not ready"}</span>
        </div>
        <div class="muted" style="margin:4px 0;">Path: <code>.hollowgit/venv</code>${reqLabel} · Deps: ${escapeHtml(deps)}</div>
        ${prereqs}
        ${mismatchWarn}
        <div class="btn-row">
          <button class="btn secondary" data-msg="openIsolatedTerminal">Open Isolated Terminal</button>
          <button class="btn secondary" data-msg="installRepoDeps">Install Deps in venv</button>
          <button class="btn secondary" data-msg="changePythonVersion">Change Python</button>
        </div>
      </div>`;
  }

  return `
    <section class="card env-card">
      <div class="row-between" style="margin-bottom:6px;">
        <span class="section-label" style="margin:0;">Environment &amp; Isolation</span>
        <span class="pill ${ready ? "passed" : "regressed"}">${ready ? "Ready" : `${missing} missing`}</span>
      </div>
      <div class="env-body" style="margin-top:0;">
        ${rows || '<div class="muted">Click Re-check to inspect local tools.</div>'}
        ${venvCard}
        <div class="btn-row" style="margin-top:8px;">
          <button class="btn secondary" data-msg="checkEnvironment">Re-check Tools</button>
        </div>
      </div>
    </section>`;
}

function renderActiveTaskCard(detail) {
  if (!detail || !detail.task) return "";
  const task = detail.task;
  const tf = task.target.files[0];
  const ref = tf.source_ref;
  const t = task.teaching || {};
  const st = STATUS_BADGE[detail.status] || STATUS_BADGE.locked;

  const checksHtml = (detail.last_checks || []).map((c) => (
    `<div class="chk ${c.ok ? "ok" : "fail"}"><span><b>${escapeHtml(c.type)}</b>: ${escapeHtml(c.detail)}</span><span>${c.ok ? "PASS" : "FAIL"}</span></div>`
  )).join("") || `<div class="muted">Save <code>${escapeHtml(tf.path)}</code> (Ctrl+S) to run AST+closure checks.</div>`;

  const walkthroughHtml = (t.walkthrough && t.walkthrough.length)
    ? `<div class="teach-item"><b>Walkthrough:</b><ul>${t.walkthrough.map((w) => `<li><code>L${w.start_line}-${w.end_line}</code> ${escapeHtml(w.text)}</li>`).join("")}</ul></div>`
    : "";

  const tradeoffsHtml = (t.senior_tradeoffs && t.senior_tradeoffs.length)
    ? `<div class="teach-item"><b>Tradeoffs:</b><ul>${t.senior_tradeoffs.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul></div>`
    : "";

  let milestoneHtml = "";
  if (detail.milestone) {
    const m = detail.milestone;
    const cmds = m.commands.map((c) => c.command).join(" && ");
    const res = detail.milestone_result;
    const resHtml = res
      ? `<div class="mile-res ${res.ok ? "ok" : "fail"}">
           <div><b>Last run:</b> ${escapeHtml(res.code)} (exit ${escapeHtml(res.exit_code)}, ${escapeHtml(res.duration_s)}s)</div>
           ${res.output_tail ? `<pre class="mile-out">${escapeHtml(res.output_tail)}</pre>` : ""}
         </div>`
      : "";
    const hintHtml = !["milestone_pending", "passed"].includes(detail.status)
      ? `<div class="muted" style="margin-top:6px;">Complete and save <code>${escapeHtml(tf.path)}</code> first — AST checks must pass before tests run.</div>`
      : "";
    milestoneHtml = `
      <div class="milestone-box">
        <div class="row-between"><b>Milestone ${escapeHtml(m.id)}</b><span class="muted">isolated venv</span></div>
        <div class="muted" style="margin:4px 0;"><code>${escapeHtml(cmds)}</code></div>
        <button class="btn warn full" data-msg="runMilestone" data-task="${escapeHtml(task.id)}">Run Milestone Tests (Consent Required)</button>
        ${hintHtml}
        ${resHtml}
      </div>`;
  }

  return `
    <section class="card active-task">
      <div class="row-between">
        <span class="kicker">Task #${task.order} · ${escapeHtml(task.phase.name)} · ${escapeHtml(tf.mode)}</span>
        <span class="pill ${st.cls}">${escapeHtml(st.label)}</span>
      </div>
      <h2 class="task-title">${escapeHtml(task.title)}</h2>
      <div class="muted" style="margin-bottom:8px;"><code>${escapeHtml(tf.path)}</code> · lines ${ref.start_line}-${ref.end_line}</div>
      <div class="btn-row" style="margin-bottom:10px;">
        <button class="btn primary full" data-msg="openTaskFile" data-task="${escapeHtml(task.id)}">Open in Editor</button>
      </div>
      <div class="teach-box">
        <div class="teach-item"><b>Goal:</b> ${escapeHtml(t.goal)}</div>
        <div class="teach-item"><b>Why here:</b> ${escapeHtml(t.why_here)}</div>
        <div class="teach-item muted"><b>History:</b> ${escapeHtml(t.history_note)}</div>
        ${walkthroughHtml}
        ${tradeoffsHtml}
      </div>
      <div class="checks-box">
        <div class="section-label">Checks (AST+closure)</div>
        ${checksHtml}
      </div>
      ${milestoneHtml}
    </section>`;
}

function renderRoadmapSection(roadmap, selectedTaskId, projectsCount = 0) {
  if (!roadmap) {
    const projectsHint = projectsCount > 0
      ? `<button class="btn secondary full" style="margin-top:6px;" data-msg="openSettings">Open Practice Projects (${projectsCount}) in Settings</button>`
      : "";
    return `
      <section class="card empty-card">
        <h3>Start a HollowGit Session</h3>
        <p class="muted">Reconstruct any public GitHub repo task by task with inline Ghost Code, AST+closure verification, and an isolated per-repo virtualenv.</p>
        <button class="btn primary full" data-msg="openRepo">Open Repository</button>
        ${projectsHint}
      </section>`;
  }

  const byPhase = new Map();
  for (const task of roadmap.tasks || []) {
    const pid = task.phase.id;
    if (!byPhase.has(pid)) byPhase.set(pid, []);
    byPhase.get(pid).push(task);
  }

  const phaseBlocks = (roadmap.phases || [])
    .map((phase) => ({ phase, tasks: byPhase.get(phase.id) || [] }))
    .filter((g) => g.tasks.length > 0)
    .map((g, idx) => {
      const doneInPhase = g.tasks.filter((t) => t.status === "passed").length;
      const items = g.tasks.map((t) => {
        const st = STATUS_BADGE[t.status] || STATUS_BADGE.locked;
        const selected = t.id === selectedTaskId ? "selected" : "";
        const mileTag = t.tier === "milestone" ? " <span class='tag'>TEST</span>" : "";
        return `
          <div class="task-row ${st.cls} ${selected}" data-select-task="${escapeHtml(t.id)}">
            <span class="st-icon ${st.cls}">${st.icon}</span>
            <div class="task-row-main">
              <div class="task-row-title">${t.order}. ${escapeHtml(t.title)}${mileTag}</div>
              <div class="task-row-sub">${escapeHtml(t.path)} · L${t.start_line}-${t.end_line}</div>
            </div>
            <button class="mini-btn" title="Open file in editor" data-open-file="${escapeHtml(t.id)}">↗</button>
          </div>`;
      }).join("");
      return `
        <details class="phase-block" open>
          <summary class="phase-summary">
            <span>${idx + 1}. ${escapeHtml(g.phase.name)}</span>
            <span class="muted">${doneInPhase}/${g.tasks.length}</span>
          </summary>
          <div class="phase-list">${items}</div>
        </details>`;
    }).join("");

  const provList = (roadmap.provisioning || []).map((p) => (
    `<div class="prov-row"><code>${escapeHtml(p.path)}</code> <span class="muted">(${escapeHtml(p.reason)})</span></div>`
  )).join("");

  return `
    <section class="card roadmap-card">
      <div class="section-label">Roadmap (${roadmap.progress.passed}/${roadmap.progress.total})</div>
      ${phaseBlocks}
      ${provList ? `<details class="prov-details"><summary class="muted">Provisioned files (${roadmap.provisioning.length} not retyped)</summary><div class="prov-list">${provList}</div></details>` : ""}
    </section>`;
}

function renderProjectsSection(projects) {
  const rows = (projects || []).map((p) => {
    const activeCls = p.isCurrent ? "selected" : "";
    const tag = p.isCurrent ? "<span class='pill passed'>current</span>" : "<span class='muted'>open ↗</span>";
    return `
      <div class="task-row ${activeCls}" data-switch-dir="${escapeHtml(p.dir)}">
        <div class="task-row-main">
          <div class="task-row-title">${escapeHtml(p.folderName)}</div>
          <div class="task-row-sub">${escapeHtml(p.repoLabel)} · ${p.passed}/${p.total} tasks</div>
        </div>
        ${tag}
      </div>`;
  }).join("");

  return `
    <section class="card">
      <div class="row-between" style="margin-bottom:6px;">
        <span class="section-label" style="margin:0;">Practice Projects</span>
        <span class="muted">${(projects || []).length} folder(s)</span>
      </div>
      ${rows || '<div class="muted" style="margin-bottom:8px;">No HollowGit project subfolders found in this practice directory yet.</div>'}
      <div class="btn-row" style="margin-top:8px;">
        <button class="btn secondary" data-msg="openRepo">Open New Repository</button>
      </div>
    </section>`;
}

function renderSettingsView({
  roadmap,
  preflight,
  projects = [],
  ghostMode = "inline",
  ghostLines = 6,
  autoOpenNextTask = true,
  showTaskNotifications = true,
  languageLlm = "en",
  llmProvider = "auto",
  llmModel = "",
  llmBaseUrl = "",
  hasApiKey = false,
  serverUrl = "local",
}) {
  const repoEnv = roadmap && roadmap.session ? roadmap.session.repo_env : null;
  const currentRepoLang = roadmap
    ? (roadmap.teaching_language || (roadmap.session && roadmap.session.language_llm) || "en")
    : null;

  const langOptions = LLM_LANGUAGES.map((item) => (
    `<option value="${escapeHtml(item.code)}" ${item.code === languageLlm ? "selected" : ""}>${escapeHtml(item.label)}</option>`
  )).join("");

  const activeProviderMeta = LLM_PROVIDERS.find((p) => p.id === llmProvider) || LLM_PROVIDERS[0];
  const providerOptions = LLM_PROVIDERS.map((item) => (
    `<option value="${escapeHtml(item.id)}" ${item.id === llmProvider ? "selected" : ""}>${escapeHtml(item.label)}</option>`
  )).join("");
  const effectiveModel = llmModel || activeProviderMeta.defaultModel || "provider default";
  const effectiveBaseUrl = llmBaseUrl || activeProviderMeta.defaultBaseUrl || "default";
  const isLocalMode = !serverUrl || ["local", "direct", "in-process"].includes(String(serverUrl).trim().toLowerCase());
  const keyBadge = llmProvider === "off"
    ? `<span class="pill locked">disabled</span>`
    : (!activeProviderMeta.needsKey
      ? `<span class="pill passed">${hasApiKey ? "optional (set)" : "no key needed"}</span>`
      : `<span class="pill ${hasApiKey ? "passed" : "milestone"}">${hasApiKey ? "stored in SecretStorage" : "not set (uses env or offline)"}</span>`);

  const ghostOptions = [
    { value: "inline", label: "Inline Ghost Text (Copilot-style)" },
    { value: "overlay", label: "Single-line Overlay" },
    { value: "off", label: "Off" },
  ].map((item) => (
    `<option value="${item.value}" ${item.value === ghostMode ? "selected" : ""}>${item.label}</option>`
  )).join("");

  const ghostLineChoices = [1, 3, 6, 10, 15, 20];
  if (!ghostLineChoices.includes(Number(ghostLines))) {
    ghostLineChoices.push(Number(ghostLines));
    ghostLineChoices.sort((a, b) => a - b);
  }
  const ghostLineOptions = ghostLineChoices.map((n) => (
    `<option value="${n}" ${Number(ghostLines) === n ? "selected" : ""}>${n} line${n === 1 ? "" : "s"}</option>`
  )).join("");

  const applyRepoBtn = roadmap
    ? `
      <div class="btn-row" style="margin-top:8px;">
        <button class="btn primary full" data-msg="applyLanguageToRepo">
          Apply "${escapeHtml(languageLlm)}" to Current Repo${currentRepoLang && currentRepoLang !== languageLlm ? ` (now: ${escapeHtml(currentRepoLang)})` : ""}
        </button>
      </div>`
    : "";

  return `
    <header class="hdr">
      <div class="row-between">
        <div class="repo-name">⚙ Settings</div>
        <button class="btn secondary" data-msg="closeSettings">← Back</button>
      </div>
    </header>
    <section class="card">
      <div class="section-label">AI Provider (BYOK / Local LLM)</div>
      <div class="field-group">
        <label class="field-label" for="llmProviderSelect"><b>LLM Provider</b></label>
        <select id="llmProviderSelect" class="select-input" data-change="setLlmProvider">
          ${providerOptions}
        </select>
      </div>
      <div class="subcard" style="margin-top:8px;">
        <div class="row-between">
          <span><b>API Key</b></span>
          ${keyBadge}
        </div>
        <div class="muted" style="margin:4px 0;">Model: <code>${escapeHtml(effectiveModel)}</code> · Endpoint: <code>${escapeHtml(effectiveBaseUrl)}</code></div>
        <div class="btn-row" style="margin-top:6px;">
          <button class="btn secondary" data-msg="setLlmApiKey">${hasApiKey ? "Update API Key" : "Set API Key"}</button>
          ${hasApiKey ? '<button class="btn secondary" data-msg="clearLlmApiKey">Clear Key</button>' : ""}
          <button class="btn secondary" data-msg="editLlmModel">Model</button>
          <button class="btn secondary" data-msg="editLlmBaseUrl">Base URL</button>
        </div>
      </div>
      <div class="subcard" style="margin-top:8px;">
        <div class="row-between">
          <span><b>Planning Mode</b></span>
          <span class="pill ${isLocalMode ? "passed" : "unlocked"}">${isLocalMode ? "Local-First (Zero Server)" : "Self-Hosted Server"}</span>
        </div>
        <div class="muted" style="margin:4px 0;">Target: <code>${escapeHtml(isLocalMode ? "local (in-process)" : serverUrl)}</code></div>
        <div class="btn-row" style="margin-top:6px;">
          <button class="btn secondary" data-msg="editServerUrl">Change Server Mode</button>
        </div>
      </div>
    </section>
    <section class="card">
      <div class="section-label">LLM &amp; Ghost Code</div>
      <div class="field-group">
        <label class="field-label" for="languageLlmSelect"><b>LLM Teaching Language</b> (<code>language_llm</code>)</label>
        <select id="languageLlmSelect" class="select-input" data-change="setLanguageLlm">
          ${langOptions}
        </select>
        <div class="muted" style="margin-top:4px;">Language used by the LLM to write phase labels, goals, walkthroughs, and senior tradeoffs.</div>
        ${applyRepoBtn}
      </div>
      <div class="field-group" style="margin-top:10px;">
        <label class="field-label" for="ghostModeSelect"><b>Ghost Code Mode</b></label>
        <select id="ghostModeSelect" class="select-input" data-change="setGhostTextMode">
          ${ghostOptions}
        </select>
      </div>
      <div class="field-group" style="margin-top:8px;">
        <label class="field-label" for="ghostLinesSelect"><b>Ghost Preview Lines</b></label>
        <select id="ghostLinesSelect" class="select-input" data-change="setGhostTextLines">
          ${ghostLineOptions}
        </select>
      </div>
      <div class="field-group" style="margin-top:8px;">
        <label class="field-label" for="autoOpenNextSelect"><b>After Passing a Task</b></label>
        <select id="autoOpenNextSelect" class="select-input" data-change="setAutoOpenNextTask">
          <option value="true" ${autoOpenNextTask ? "selected" : ""}>Auto-open next task file in editor</option>
          <option value="false" ${!autoOpenNextTask ? "selected" : ""}>Stay on current file (show button to open next)</option>
        </select>
      </div>
      <div class="field-group" style="margin-top:8px;">
        <label class="field-label" for="showTaskNotificationsSelect"><b>Task Pass Notifications</b></label>
        <select id="showTaskNotificationsSelect" class="select-input" data-change="setShowTaskNotifications">
          <option value="true" ${showTaskNotifications ? "selected" : ""}>On (show popup when task passes)</option>
          <option value="false" ${!showTaskNotifications ? "selected" : ""}>Off (quiet mode)</option>
        </select>
      </div>
    </section>
    ${roadmap ? `
      <section class="card">
        <div class="row-between" style="margin-bottom:6px;">
          <span class="section-label" style="margin:0;">Session Mode</span>
          <span class="pill ${roadmap.progress && roadmap.progress.graduated ? "passed" : "unlocked"}">${roadmap.progress && roadmap.progress.graduated ? "Free-Edit" : "Guided"}</span>
        </div>
        <div class="muted" style="margin-bottom:8px;">
          ${roadmap.progress && roadmap.progress.graduated
            ? "Repo is graduated: custom edits never regress progress, AST checks &amp; Ghost Code are paused, and Copilot is re-enabled."
            : "AST checks verify each file on save. Once all tasks pass, Free-Edit Mode unlocks automatically."}
        </div>
        <div class="btn-row">
          ${roadmap.progress && roadmap.progress.graduated
            ? '<button class="btn secondary" data-msg="resumeStrictMode">Resume Strict AST Checks</button>'
            : ""}
          <button class="btn secondary" data-msg="resetRepoProgress">Reset Progress</button>
        </div>
      </section>` : ""}
    ${renderEnvSection(preflight, repoEnv, roadmap ? roadmap.readme_context : null)}
    ${renderProjectsSection(projects)}
  `;
}

function renderSidebarHtml({
  roadmap,
  detail,
  preflight,
  projects = [],
  ghostMode = "inline",
  ghostLines = 6,
  autoOpenNextTask = true,
  showTaskNotifications = true,
  languageLlm = "en",
  llmProvider = "auto",
  llmModel = "",
  llmBaseUrl = "",
  hasApiKey = false,
  serverUrl = "local",
  prefetching = false,
  settingsOpen = false,
} = {}) {
  const teachingLang = roadmap
    ? (roadmap.teaching_language || (roadmap.session && roadmap.session.language_llm) || "")
    : "";
  const roll = roadmap && roadmap.rolling_enrichment ? roadmap.rolling_enrichment : null;
  const rollingTag = prefetching
    ? " · enriching next tasks…"
    : (roll && roll.pending_count > 0 && roadmap && roadmap.teaching_status !== "deterministic"
      ? ` · ${roll.enriched_count}/${roll.total_tasks} AI`
      : "");
  const headerHtml = roadmap
    ? `
      <header class="hdr">
        <div class="row-between">
          <div class="repo-name">${escapeHtml(roadmap.repo.owner)}/${escapeHtml(roadmap.repo.name)}</div>
          <span class="muted">@${escapeHtml((roadmap.repo.head_sha || "").slice(0, 7))}</span>
        </div>
        <div class="progress-track"><div class="progress-fill" style="width:${roadmap.progress.percent}%"></div></div>
        <div class="row-between muted" style="margin-top:4px;">
          <span>${roadmap.progress.passed}/${roadmap.progress.total} tasks (${roadmap.progress.percent}%)</span>
          <span>${escapeHtml(roadmap.history_trust)} · ${escapeHtml(roadmap.teaching_status)}${teachingLang ? ` · ${escapeHtml(teachingLang)}` : ""}${escapeHtml(rollingTag)}</span>
        </div>
      </header>`
    : "";

  const selectedId = detail && detail.task ? detail.task.id : (roadmap && roadmap.progress ? roadmap.progress.active_task_id : null);
  const envWarningBanner = preflight && !preflight.ready
    ? `
      <section class="card warn-banner">
        <div class="row-between">
          <span><b>Setup needed:</b> ${preflight.missingCount} required tool(s) missing.</span>
          <button class="btn secondary" data-msg="openSettings">Settings</button>
        </div>
      </section>`
    : "";

  const graduatedBanner = roadmap && roadmap.progress && roadmap.progress.graduated
    ? `
      <section class="card graduated-banner">
        <div class="row-between" style="margin-bottom:4px;">
          <b>🎓 Completed — Free-Edit Mode</b>
          <span class="pill passed">100%</span>
        </div>
        <div class="muted">All tasks passed! Feel free to customize, refactor, or build on top of this repo — your edits won't regress progress. AST checks &amp; Ghost Code are paused and Copilot is re-enabled.</div>
      </section>`
    : "";

  const bodyHtml = settingsOpen
    ? renderSettingsView({
        roadmap,
        preflight,
        projects,
        ghostMode,
        ghostLines,
        autoOpenNextTask,
        showTaskNotifications,
        languageLlm,
        llmProvider,
        llmModel,
        llmBaseUrl,
        hasApiKey,
        serverUrl,
      })
    : `
      ${headerHtml}
      ${envWarningBanner}
      ${graduatedBanner}
      ${renderActiveTaskCard(detail)}
      ${renderRoadmapSection(roadmap, selectedId, (projects || []).length)}
    `;

  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 8px;
    font-family: var(--vscode-font-family, system-ui, sans-serif);
    font-size: 12.5px;
    color: var(--vscode-foreground);
    background: var(--vscode-sideBar-background, var(--vscode-editor-background));
  }
  code { font-family: var(--vscode-editor-font-family, monospace); font-size: 11.5px; }
  .hdr { padding: 6px 2px 10px; border-bottom: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.25)); margin-bottom: 8px; }
  .repo-name { font-weight: 700; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .progress-track { height: 5px; background: rgba(128,128,128,0.25); border-radius: 99px; overflow: hidden; margin-top: 6px; }
  .progress-fill { height: 100%; background: var(--vscode-testing-iconPassed, #22c55e); transition: width 0.2s ease; }

  .card {
    background: var(--vscode-editor-background, rgba(0,0,0,0.12));
    border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.25));
    border-radius: 6px; padding: 9px 10px; margin-bottom: 8px;
  }
  .warn-banner {
    border-color: var(--vscode-editorWarning-foreground, #d97706);
    background: rgba(245, 158, 11, 0.1);
  }
  .graduated-banner {
    border-color: var(--vscode-testing-iconPassed, #22c55e);
    background: rgba(34, 197, 94, 0.1);
  }
  .subcard {
    margin-top: 8px; padding: 7px 8px; border-radius: 5px;
    background: rgba(128,128,128,0.08); border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.2));
  }
  .field-group { display: flex; flex-direction: column; }
  .field-label { font-size: 12px; margin-bottom: 4px; }
  .select-input {
    width: 100%; padding: 5px 7px; border-radius: 4px; font-size: 12px;
    background: var(--vscode-dropdown-background, #1e1e1e);
    color: var(--vscode-dropdown-foreground, var(--vscode-foreground));
    border: 1px solid var(--vscode-dropdown-border, rgba(128,128,128,0.4));
  }
  .row-between { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
  .muted { opacity: 0.72; font-size: 11.5px; }
  .kicker { font-size: 11px; opacity: 0.75; }
  .task-title { font-size: 14px; margin: 4px 0 3px; line-height: 1.3; }
  .section-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; opacity: 0.7; font-weight: 700; margin-bottom: 6px; }

  .pill { font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 99px; border: 1px solid currentColor; white-space: nowrap; }
  .pill.passed { color: var(--vscode-testing-iconPassed, #22c55e); }
  .pill.unlocked { color: var(--vscode-textLink-foreground, #60a5fa); }
  .pill.milestone { color: var(--vscode-editorWarning-foreground, #f59e0b); }
  .pill.regressed { color: var(--vscode-errorForeground, #ef4444); }
  .pill.locked { opacity: 0.55; }

  .btn-row { display: flex; gap: 6px; flex-wrap: wrap; }
  .btn {
    border: none; border-radius: 4px; padding: 5px 9px; cursor: pointer; font-size: 12px; font-weight: 500;
    background: var(--vscode-button-background, #2563eb); color: var(--vscode-button-foreground, #fff);
  }
  .btn:hover { background: var(--vscode-button-hoverBackground, #1d4ed8); }
  .btn.secondary {
    background: var(--vscode-button-secondaryBackground, rgba(128,128,128,0.22));
    color: var(--vscode-button-secondaryForeground, var(--vscode-foreground));
  }
  .btn.warn { background: #b45309; color: #fff; }
  .btn.full { width: 100%; }

  .teach-box { font-size: 12px; line-height: 1.42; margin-bottom: 8px; }
  .teach-item { margin-bottom: 5px; }
  .teach-item ul { margin: 3px 0 0 16px; padding: 0; }

  .checks-box { padding-top: 6px; border-top: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.2)); }
  .chk { display: flex; justify-content: space-between; gap: 6px; font-size: 11.5px; padding: 3px 0; }
  .chk.ok { color: var(--vscode-testing-iconPassed, #22c55e); }
  .chk.fail { color: var(--vscode-errorForeground, #ef4444); }

  .milestone-box {
    margin-top: 8px; padding: 8px; border-radius: 5px;
    border: 1px solid var(--vscode-editorWarning-foreground, #d97706);
    background: rgba(245, 158, 11, 0.08);
  }
  .mile-res { margin-top: 7px; font-size: 11.5px; }
  .mile-res.ok { color: var(--vscode-testing-iconPassed, #22c55e); }
  .mile-res.fail { color: var(--vscode-errorForeground, #ef4444); }
  .mile-out {
    margin: 5px 0 0; padding: 6px; border-radius: 4px; background: rgba(0,0,0,0.3);
    color: var(--vscode-foreground); max-height: 180px; overflow: auto; white-space: pre-wrap; font-size: 11px;
  }

  .env-body { margin-top: 8px; }
  .env-row { display: flex; gap: 7px; align-items: flex-start; padding: 3px 0; font-size: 11.5px; }
  .env-mark { font-weight: 700; min-width: 12px; }
  .env-row.ok .env-mark { color: var(--vscode-testing-iconPassed, #22c55e); }
  .env-row.fail .env-mark { color: var(--vscode-errorForeground, #ef4444); }
  .env-row.opt .env-mark { opacity: 0.6; }

  .phase-block { margin-bottom: 6px; }
  .phase-summary { cursor: pointer; display: flex; justify-content: space-between; font-weight: 600; padding: 4px 2px; font-size: 12px; }
  .phase-list { display: flex; flex-direction: column; gap: 3px; margin-top: 3px; }
  .task-row {
    display: flex; align-items: center; gap: 7px; padding: 5px 6px; border-radius: 5px; cursor: pointer;
    border: 1px solid transparent;
  }
  .task-row:hover { background: var(--vscode-list-hoverBackground, rgba(128,128,128,0.14)); }
  .task-row.selected {
    background: var(--vscode-list-activeSelectionBackground, rgba(59,130,246,0.22));
    border-color: var(--vscode-focusBorder, #3b82f6);
  }
  .task-row.locked { opacity: 0.55; }
  .st-icon { font-weight: 700; min-width: 14px; text-align: center; }
  .st-icon.passed { color: var(--vscode-testing-iconPassed, #22c55e); }
  .st-icon.unlocked { color: var(--vscode-textLink-foreground, #60a5fa); }
  .st-icon.milestone { color: var(--vscode-editorWarning-foreground, #f59e0b); }
  .st-icon.regressed { color: var(--vscode-errorForeground, #ef4444); }
  .task-row-main { flex: 1; min-width: 0; }
  .task-row-title { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .task-row-sub { font-size: 10.5px; opacity: 0.68; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tag { font-size: 9.5px; padding: 1px 4px; border-radius: 3px; background: rgba(245,158,11,0.2); color: #f59e0b; font-weight: 700; }
  .mini-btn {
    border: none; background: transparent; color: var(--vscode-foreground); opacity: 0.65;
    cursor: pointer; padding: 2px 5px; border-radius: 3px; font-size: 12px;
  }
  .mini-btn:hover { opacity: 1; background: rgba(128,128,128,0.25); }
  .prov-details { margin-top: 8px; padding-top: 6px; border-top: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.2)); }
  .prov-list { max-height: 120px; overflow-y: auto; margin-top: 4px; }
  .prov-row { font-size: 11px; padding: 2px 0; }
</style>
</head>
<body>
  ${bodyHtml}

  <script>
    const vscode = acquireVsCodeApi();
    document.addEventListener("change", (ev) => {
      const sel = ev.target.closest("[data-change]");
      if (sel) {
        vscode.postMessage({ type: sel.dataset.change, value: sel.value });
      }
    });
    document.addEventListener("click", (ev) => {
      const switchRow = ev.target.closest("[data-switch-dir]");
      if (switchRow) {
        ev.stopPropagation();
        vscode.postMessage({ type: "switchProjectDir", dir: switchRow.dataset.switchDir });
        return;
      }
      const openFileBtn = ev.target.closest("[data-open-file]");
      if (openFileBtn) {
        ev.stopPropagation();
        vscode.postMessage({ type: "openTaskFile", taskId: openFileBtn.dataset.openFile });
        return;
      }
      const actionBtn = ev.target.closest("[data-msg]");
      if (actionBtn) {
        ev.stopPropagation();
        vscode.postMessage({ type: actionBtn.dataset.msg, taskId: actionBtn.dataset.task || null });
        return;
      }
      const row = ev.target.closest("[data-select-task]");
      if (row) {
        vscode.postMessage({ type: "selectTask", taskId: row.dataset.selectTask });
      }
    });
  </script>
</body>
</html>`;
}

class HollowGitSidebarProvider {
  constructor(onMessage) {
    this.onMessage = onMessage;
    this.view = null;
    this.state = {
      roadmap: null,
      detail: null,
      preflight: null,
      projects: [],
      ghostMode: "inline",
      languageLlm: "en",
      settingsOpen: false,
    };
  }

  resolveWebviewView(webviewView) {
    this.view = webviewView;
    webviewView.webview.options = { enableScripts: true };
    webviewView.webview.onDidReceiveMessage((msg) => {
      if (this.onMessage) this.onMessage(msg);
    });
    this.render();
  }

  update(patch) {
    this.state = { ...this.state, ...patch };
    this.render();
  }

  render() {
    if (!this.view) return;
    this.view.webview.html = renderSidebarHtml(this.state);
  }
}

module.exports = { HollowGitSidebarProvider, LLM_LANGUAGES, LLM_PROVIDERS, renderSidebarHtml };
