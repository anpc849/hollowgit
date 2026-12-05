import React, { useEffect, useMemo, useState } from "react";
import { Badge } from "@astryxdesign/core/Badge";
import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Card } from "@astryxdesign/core/Card";
import { Code } from "@astryxdesign/core/Code";
import { Collapsible } from "@astryxdesign/core/Collapsible";
import { Divider } from "@astryxdesign/core/Divider";
import { ProgressBar } from "@astryxdesign/core/ProgressBar";
import { SegmentedControl, SegmentedControlItem } from "@astryxdesign/core/SegmentedControl";
import { Selector } from "@astryxdesign/core/Selector";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Text } from "@astryxdesign/core/Text";
import { VStack } from "@astryxdesign/core/VStack";
import { Theme } from "@astryxdesign/core/theme";
import { neutralTheme } from "@astryxdesign/theme-neutral/built";
import { mentorGoal } from "../src/mentorGuide";

export const LLM_LANGUAGES = [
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

export const LLM_PROVIDERS = [
  { id: "vscode-lm", label: "VS Code Built-in AI (Copilot / vscode.lm)", kind: "vscode-lm", defaultModel: "auto (VS Code model)", defaultBaseUrl: "vscode.lm (built-in)" },
  {
    id: "antigravity",
    label: "Antigravity CLI (agy)",
    kind: "cli",
    binary: "agy",
    defaultModel: "agy default",
    defaultBaseUrl: "",
    policyNote: "Runs your unmodified local agy CLI in single-user mode (no OAuth token extraction). Subject to your Antigravity plan limits.",
  },
  {
    id: "codex",
    label: "OpenAI Codex CLI (codex)",
    kind: "cli",
    binary: "codex",
    defaultModel: "codex default",
    defaultBaseUrl: "",
    policyNote: "Runs your local codex exec CLI in single-user mode (no credential extraction). Shares your ChatGPT/Codex usage pool unless OPENAI_API_KEY is set.",
  },
  {
    id: "opencode",
    label: "OpenCode CLI (opencode)",
    kind: "cli",
    binary: "opencode",
    defaultModel: "opencode default",
    defaultBaseUrl: "",
    policyNote: "Runs your local opencode CLI with tools disabled using your configured OpenCode providers/API keys (avoid unofficial third-party OAuth plugins).",
  },
  { id: "custom", label: "Custom OpenAI-Compatible", kind: "http", defaultModel: "gpt-4o-mini", defaultBaseUrl: "" },
];

const STATUS_META = {
  passed: { badge: "success", dot: "success", label: "passed" },
  unlocked: { badge: "info", dot: "accent", label: "unlocked" },
  milestone_pending: { badge: "warning", dot: "warning", label: "tests pending" },
  regressed: { badge: "error", dot: "error", label: "regressed" },
  locked: { badge: "neutral", dot: "neutral", label: "locked" },
};

function statusFor(key) {
  return STATUS_META[key] || STATUS_META.locked;
}

function formatElapsedSeconds(totalSec) {
  const sec = Math.max(0, Math.floor(Number(totalSec) || 0));
  const mins = Math.floor(sec / 60);
  const rem = sec % 60;
  return `${mins}:${String(rem).padStart(2, "0")}`;
}

function ActivityBanner({ activity, onAction }) {
  const startedAt = activity && typeof activity.startedAt === "number" ? activity.startedAt : null;
  const [elapsedSec, setElapsedSec] = useState(() => (startedAt ? Math.max(0, Math.floor((Date.now() - startedAt) / 1000)) : 0));

  useEffect(() => {
    if (!startedAt) {
      setElapsedSec(0);
      return undefined;
    }
    const update = () => setElapsedSec(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [startedAt]);

  if (!activity || !activity.title) return null;

  const hasPercent = typeof activity.percent === "number";
  const pct = hasPercent ? Math.max(0, Math.min(100, Math.round(activity.percent))) : null;
  const stages = Array.isArray(activity.stages) ? activity.stages : null;
  const meta = activity.meta && typeof activity.meta === "object" ? activity.meta : null;
  const stepTag = (activity.step && activity.totalSteps) ? `Step ${activity.step}/${activity.totalSteps}` : "";

  const metaPills = [];
  if (meta) {
    if (typeof meta.total_files === "number" && meta.total_files > 0) {
      metaPills.push(`${meta.total_files} files`);
    }
    if (typeof meta.authorable === "number" && meta.authorable > 0) {
      metaPills.push(`${meta.authorable} authorable`);
    }
    if (typeof meta.tasks === "number" && meta.tasks > 0) {
      metaPills.push(`${meta.tasks} tasks`);
    }
  }

  return (
    <div className="hg-activity-card" role="status" aria-live="polite">
      <div className="hg-row-between">
        <div className="hg-row" style={{ flex: 1 }}>
          <StatusDot variant="accent" label="Working" isPulsing />
          <div className="hg-truncate" style={{ flex: 1 }}>
            <Text as="div" size="base" weight="semibold">
              {activity.title}
            </Text>
          </div>
        </div>
        <div className="hg-row" style={{ flexShrink: 0 }}>
          {hasPercent ? (
            <Badge variant="info" size="sm" label={`${pct}%`} />
          ) : null}
          {startedAt ? (
            <span className="hg-activity-elapsed" title="Elapsed time">
              {formatElapsedSeconds(elapsedSec)}
            </span>
          ) : null}
          {activity.cancellable ? (
            <Button
              variant="secondary"
              size="sm"
              label="Cancel"
              onClick={() => onAction && onAction({ type: "cancelActivity" })}
            />
          ) : null}
        </div>
      </div>

      {hasPercent ? (
        <div
          className="hg-progress-track"
          role="progressbar"
          aria-valuenow={pct}
          aria-valuemin={0}
          aria-valuemax={100}
        >
          <div className="hg-progress-fill" style={{ width: `${pct}%` }} />
        </div>
      ) : (
        <div className="hg-indeterminate-track" aria-hidden="true">
          <div className="hg-indeterminate-bar" />
        </div>
      )}

      {activity.detail || stepTag ? (
        <div className="hg-activity-detail">
          {stepTag ? <span className="hg-activity-step-tag">{stepTag}</span> : null}
          {activity.detail ? (
            <Text as="span" size="sm" color="secondary">
              {activity.detail}
            </Text>
          ) : null}
        </div>
      ) : null}

      {stages && stages.length > 0 ? (
        <div className="hg-stage-list" aria-label="Setup stages">
          {stages.map((st) => (
            <span
              key={st.id}
              className={`hg-stage-pill hg-stage-${st.status || "pending"}`}
            >
              <span className="hg-stage-icon" aria-hidden="true">
                {st.status === "done" ? "✓" : (st.status === "active" ? "●" : "○")}
              </span>
              {st.label}
            </span>
          ))}
        </div>
      ) : null}

      {metaPills.length > 0 ? (
        <div className="hg-wrap">
          {metaPills.map((label) => (
            <Badge key={label} variant="neutral" size="sm" label={label} />
          ))}
        </div>
      ) : null}
    </div>
  );
}

function NoticeCenter({ notices = [], onAction }) {
  if (!Array.isArray(notices) || notices.length === 0) return null;
  const mapStatus = (level) => {
    if (level === "success") return "success";
    if (level === "warning") return "warning";
    if (level === "error") return "error";
    return "info";
  };
  return (
    <VStack gap={1.5}>
      {notices.map((n) => (
        <Banner
          key={n.id}
          status={mapStatus(n.level)}
          title={n.title}
          description={n.detail || undefined}
          endContent={(
            <div className="hg-row">
              {n.action && n.action.label && n.action.payload ? (
                <Button
                  variant="secondary"
                  size="sm"
                  label={n.action.label}
                  onClick={() => {
                    onAction({ type: "dismissNotice", id: n.id });
                    onAction(n.action.payload);
                  }}
                />
              ) : null}
              <Button
                variant="ghost"
                size="sm"
                label="Dismiss notification"
                onClick={() => onAction({ type: "dismissNotice", id: n.id })}
              >
                ×
              </Button>
            </div>
          )}
        />
      ))}
    </VStack>
  );
}

function FileCompletionChoice({ completion, onAction }) {
  if (!completion) return null;
  const exploreLabel = completion.generating
    ? "Preparing Playground…"
    : completion.practicePath ? "Open Playground" : "Create & Explore";
  return (
    <Card padding={3} elevation="low">
      <VStack gap={1.5}>
        <div>
          <Text as="div" size="base" weight="semibold">File completed</Text>
          <Code>{completion.path}</Code>
        </div>
        {completion.error ? <Text size="sm" role="alert">{completion.error}</Text> : null}
        <div className="hg-wrap">
          <Button
            variant="primary"
            size="sm"
            label={exploreLabel}
            isDisabled={completion.generating}
            onClick={() => onAction({ type: "exploreCompletedFile" })}
          />
          <Button
            variant="secondary"
            size="sm"
            label={completion.finished ? "Finish" : "Next File"}
            onClick={() => onAction({ type: "continueAfterFile" })}
          />
        </div>
      </VStack>
    </Card>
  );
}

function RepoHeader({ roadmap, prefetching, onAction }) {
  if (!roadmap) return null;
  const teachingLang = roadmap.teaching_language || (roadmap.session && roadmap.session.language_llm) || "";
  const roll = roadmap.rolling_enrichment || null;
  const pct = Number(roadmap.progress && roadmap.progress.percent) || 0;
  const passed = Number(roadmap.progress && roadmap.progress.passed) || 0;
  const total = Number(roadmap.progress && roadmap.progress.total) || 0;
  const showRollingCount = Boolean(roll && roll.pending_count > 0 && roadmap.teaching_status !== "deterministic");

  return (
    <header className="hg-header">
      <div className="hg-truncate">
        <Text as="div" size="base" weight="semibold">
          {roadmap.repo.owner}/{roadmap.repo.name}{roadmap.repo.subpath ? `/${roadmap.repo.subpath}` : ""}
        </Text>
      </div>

      <ProgressBar
        label="Repository completion progress"
        value={pct}
        max={100}
        variant={pct >= 100 ? "success" : "accent"}
        isLabelHidden
      />

      <div className="hg-row-between">
        <Text size="sm" color="secondary" hasTabularNumbers>
          {passed}/{total} tasks ({pct}%)
        </Text>
        <div className="hg-row">
          {prefetching ? (
            <>
              <StatusDot variant="accent" label="Enriching next tasks" isPulsing />
              <Text size="sm" color="accent">enriching next…</Text>
              <Button variant="ghost" size="sm" label="Cancel" onClick={() => onAction({ type: "cancelPrefetch" })} />
            </>
          ) : (
            <Text size="sm" color="secondary">
              {roadmap.history_trust} · {roadmap.teaching_status}
              {teachingLang ? ` · ${teachingLang}` : ""}
              {showRollingCount ? ` · ${roll.enriched_count}/${roll.total_tasks} AI` : ""}
            </Text>
          )}
        </div>
      </div>
    </header>
  );
}

function normalizeWalkthroughSteps(rawSteps) {
  if (!Array.isArray(rawSteps) || rawSteps.length === 0) return [];
  const sorted = rawSteps
    .filter((w) => w && Number(w.start_line) > 0 && w.text)
    .map((w) => ({
      ...w,
      start_line: Number(w.start_line),
      end_line: Math.max(Number(w.start_line), Number(w.end_line) || Number(w.start_line)),
    }))
    .sort((a, b) => a.start_line - b.start_line || a.end_line - b.end_line);
  const out = [];
  for (let i = 0; i < sorted.length; i += 1) {
    const step = { ...sorted[i] };
    let clamped = false;
    if (out.length > 0 && step.start_line <= out[out.length - 1].end_line) {
      step.start_line = out[out.length - 1].end_line + 1;
      if (step.start_line > step.end_line) continue;
      clamped = true;
    }
    const nextGreater = sorted.slice(i + 1).find((n) => n.start_line > step.start_line);
    if (nextGreater && step.end_line >= nextGreater.start_line) {
      step.end_line = Math.max(step.start_line, nextGreater.start_line - 1);
      clamped = true;
    }
    if (clamped && Array.isArray(step.line_notes) && step.line_notes.length > 0) {
      const noteLines = step.line_notes
        .map((n) => (n && Number.isInteger(n.line) ? n.line : null))
        .filter((ln) => ln !== null && ln >= step.start_line && ln <= step.end_line);
      if (noteLines.length > 0) {
        step.end_line = Math.max(...noteLines);
      }
    }
    out.push(step);
  }
  return out;
}

function ActiveTaskCard({ detail, activeBlockIndex = 0, onAction }) {
  if (!detail || !detail.task) return null;
  const task = detail.task;
  const tf = task.target.files[0];
  const ref = tf.source_ref;
  const teaching = task.teaching || {};
  const goal = mentorGoal(teaching);
  const st = statusFor(detail.status);
  const milestone = detail.milestone || null;
  const milestoneRes = detail.milestone_result || null;

  return (
    <Card padding={3} elevation="low">
      <VStack gap={2}>
        <div className="hg-row-between">
          <Text size="sm" color="secondary" weight="medium">
            Task #{task.order} · {task.phase.name} · {tf.mode}
          </Text>
          <Badge variant={st.badge} label={st.label} />
        </div>

        <VStack gap={1}>
          <Text as="h2" size="lg" weight="semibold">
            {task.title}
          </Text>
          <div className="hg-row">
            <Code>{tf.path}</Code>
            <Text size="sm" color="secondary" hasTabularNumbers>
              · lines {ref.start_line}–{ref.end_line}
            </Text>
          </div>
        </VStack>

        <Button
          variant="primary"
          size="md"
          width="100%"
          label="Open in Editor"
          onClick={() => onAction({ type: "openTaskFile", taskId: task.id })}
        />

        <Divider variant="subtle" />

        <VStack gap={1.5}>
          <Text as="div" size="base" weight="semibold">Mentor Guide</Text>
          {goal ? (
            <VStack gap={0.5}>
              <Text size="base" weight="semibold">Goal</Text>
              <Text size="base">{goal}</Text>
            </VStack>
          ) : null}

          {Array.isArray(teaching.walkthrough) && teaching.walkthrough.length > 0 ? (
            <VStack gap={1.5}>
              {(() => {
                const steps = normalizeWalkthroughSteps(teaching.walkthrough);
                if (!steps.length) return null;
                const safeActive = Math.max(0, Math.min(activeBlockIndex, steps.length - 1));
                const jumpToIdx = (targetIdx) => {
                  const clamped = Math.max(0, Math.min(targetIdx, steps.length - 1));
                  const targetStep = steps[clamped];
                  if (!targetStep) return;
                  onAction({
                    type: "jumpToBlock",
                    taskId: task.id,
                    startLine: targetStep.start_line,
                    endLine: targetStep.end_line,
                    blockIndex: clamped,
                  });
                };
                return (
                  <>
                    <div className="hg-row-between">
                      <div className="hg-row">
                        <Text as="div" size="base" weight="semibold">Steps</Text>
                        <Text size="sm" color="secondary" hasTabularNumbers>
                          · Block {safeActive + 1}/{steps.length}
                        </Text>
                      </div>
                      {steps.length > 1 ? (
                        <div className="hg-step-nav">
                          <Button
                            variant="ghost"
                            size="sm"
                            label="Previous step"
                            isDisabled={safeActive <= 0}
                            onClick={() => jumpToIdx(safeActive - 1)}
                          >
                            ←
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            label="Next step"
                            isDisabled={safeActive >= steps.length - 1}
                            onClick={() => jumpToIdx(safeActive + 1)}
                          >
                            →
                          </Button>
                        </div>
                      ) : null}
                    </div>

                    <div className="hg-walkthrough-list">
                      {steps.map((w, idx) => {
                        const isActive = idx === safeActive;
                        const isBefore = idx < safeActive;
                        const lineNotes = Array.isArray(w.line_notes)
                          ? w.line_notes.filter((n) => n && n.meaning)
                          : [];
                        const itemCls = [
                          "hg-walkthrough-item",
                          isActive ? "is-active" : "is-collapsed",
                          isBefore ? "is-done" : "",
                        ].filter(Boolean).join(" ");
                        const lineLabel = w.start_line === w.end_line
                          ? `L${w.start_line}`
                          : `L${w.start_line}-${w.end_line}`;
                        return (
                          <div
                            key={`${w.start_line}-${w.end_line}-${idx}`}
                            role="button"
                            tabIndex={0}
                            className={itemCls}
                            onClick={() => jumpToIdx(idx)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" || e.key === " ") {
                                e.preventDefault();
                                jumpToIdx(idx);
                              }
                            }}
                          >
                            <div className="hg-row-between">
                              <div className="hg-row" style={{ flex: 1, minWidth: 0 }}>
                                <StatusDot
                                  variant={isActive ? "accent" : (isBefore ? "success" : "neutral")}
                                  label={isActive ? "Active step" : (isBefore ? "Completed step" : "Upcoming step")}
                                  isPulsing={isActive}
                                />
                                <Code>{lineLabel}</Code>
                                {w.title ? (
                                  <span className="hg-step-title hg-truncate">{w.title}</span>
                                ) : null}
                              </div>
                              {isActive ? <Badge variant="info" label="Active" /> : null}
                            </div>

                            {isActive ? (
                              <div className="hg-step-body">
                                <Text as="div" size="sm" className="hg-step-narrative">
                                  {w.text}
                                </Text>
                                {lineNotes.length > 0 ? (
                                  <div className="hg-line-notes">
                                    {lineNotes.map((note, nIdx) => (
                                      <div className="hg-line-note-row" key={nIdx}>
                                        <div className="hg-line-note-head">
                                          {note.line ? <Code size="inherit">L{note.line}</Code> : null}
                                          {note.symbol ? <Code size="inherit">{note.symbol}</Code> : null}
                                        </div>
                                        <Text as="div" size="sm" color="secondary">
                                          {note.meaning}
                                        </Text>
                                      </div>
                                    ))}
                                  </div>
                                ) : null}
                              </div>
                            ) : (
                              <Text as="div" size="sm" color="secondary" className="hg-step-preview">
                                {w.text}
                              </Text>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </>
                );
              })()}
            </VStack>
          ) : null}

          {detail.practice_path ? (
            <Button
              variant="secondary"
              size="sm"
              label="Open Playground"
              onClick={() => onAction({ type: "openRelativeFile", path: detail.practice_path })}
            />
          ) : null}
        </VStack>

        {milestone ? (
          <>
            <Divider variant="subtle" />
            <div className="hg-subcard">
            <div className="hg-row-between">
              <Text size="base" weight="semibold">Milestone {milestone.id}</Text>
              <Badge variant="warning" label="isolated venv" />
            </div>
            <Code>{(milestone.commands || []).map((c) => c.command).join(" && ")}</Code>
            <Button
              variant="secondary"
              size="sm"
              width="100%"
              label="Run Milestone Tests (Consent Required)"
              onClick={() => onAction({ type: "runMilestone", taskId: task.id })}
            />
            {!["milestone_pending", "passed"].includes(detail.status) ? (
              <Text size="sm" color="secondary">
                Complete and save <Code>{tf.path}</Code> first — AST checks must pass before tests run.
              </Text>
            ) : null}
            {milestoneRes ? (
              <VStack gap={1}>
                <div className="hg-row-between">
                  <Text size="sm" weight="semibold">
                    Last run: {milestoneRes.code}
                  </Text>
                  <Badge
                    variant={milestoneRes.ok ? "success" : "error"}
                    label={`exit ${milestoneRes.exit_code}, ${milestoneRes.duration_s}s`}
                  />
                </div>
                {milestoneRes.output_tail ? (
                  <pre className="hg-milestone-pre">{milestoneRes.output_tail}</pre>
                ) : null}
              </VStack>
            ) : null}
            </div>
          </>
        ) : null}
      </VStack>
    </Card>
  );
}

function RoadmapCard({ roadmap, selectedTaskId, projectsCount, onAction }) {
  const [filter, setFilter] = useState("all");

  const phaseGroups = useMemo(() => {
    if (!roadmap) return [];
    const byPhase = new Map();
    for (const task of roadmap.tasks || []) {
      const match =
        filter === "all"
        || (filter === "todo" && task.status !== "passed")
        || (filter === "done" && task.status === "passed");
      if (!match) continue;
      const pid = task.phase.id;
      if (!byPhase.has(pid)) byPhase.set(pid, []);
      byPhase.get(pid).push(task);
    }
    return (roadmap.phases || [])
      .map((phase) => ({ phase, tasks: byPhase.get(phase.id) || [] }))
      .filter((g) => g.tasks.length > 0);
  }, [roadmap, filter]);

  if (!roadmap) {
    return (
      <Card padding={4} elevation="low">
        <VStack gap={2}>
          <Text as="h3" size="lg" weight="semibold">
            Start a HollowGit Session
          </Text>
          <Text size="sm" color="secondary">
            Reconstruct any public GitHub repo task by task with inline Ghost Code, AST+closure verification, and an isolated per-repo virtualenv.
          </Text>
          <Button
            variant="primary"
            size="md"
            width="100%"
            label="Open Repository"
            onClick={() => onAction({ type: "openRepo" })}
          />
          {projectsCount > 0 ? (
            <Button
              variant="secondary"
              size="sm"
              width="100%"
              label={`Browse Practice Projects (${projectsCount})`}
              onClick={() => onAction({ type: "openSettings", tab: "projects" })}
            />
          ) : null}
        </VStack>
      </Card>
    );
  }

  const provFiles = roadmap.provisioning || [];

  return (
    <Card padding={3} elevation="low">
      <VStack gap={2}>
        <div className="hg-row-between">
          <span className="hg-kicker">
            Roadmap ({roadmap.progress.passed}/{roadmap.progress.total})
          </span>
        </div>

        {(roadmap.tasks || []).length > 6 ? (
          <SegmentedControl
            value={filter}
            onChange={(val) => setFilter(val)}
            label="Filter roadmap tasks"
            size="sm"
            layout="fill"
          >
            <SegmentedControlItem value="all" label="All" />
            <SegmentedControlItem value="todo" label="Pending" />
            <SegmentedControlItem value="done" label="Passed" />
          </SegmentedControl>
        ) : null}

        {phaseGroups.map((group, idx) => {
          const doneInPhase = group.tasks.filter((t) => t.status === "passed").length;
          return (
            <Collapsible
              key={group.phase.id}
              defaultIsOpen={true}
              trigger={(
                <div className="hg-phase-trigger">
                  <div className="hg-truncate">
                    <Text size="base" weight="semibold">
                      {idx + 1}. {group.phase.name}
                    </Text>
                  </div>
                  <Badge
                    variant={doneInPhase === group.tasks.length ? "success" : "neutral"}
                    label={`${doneInPhase}/${group.tasks.length}`}
                  />
                </div>
              )}
            >
              <VStack gap={0.5} paddingBlockStart={1}>
                {group.tasks.map((t) => {
                  const st = statusFor(t.status);
                  const isSelected = t.id === selectedTaskId;
                  const rowCls = [
                    "hg-task-row",
                    isSelected ? "is-selected" : "",
                    t.status === "locked" ? "is-locked" : "",
                  ].filter(Boolean).join(" ");
                  return (
                    <div
                      key={t.id}
                      role="button"
                      tabIndex={0}
                      className={rowCls}
                      onClick={() => onAction({ type: "selectTask", taskId: t.id })}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          onAction({ type: "selectTask", taskId: t.id });
                        }
                      }}
                    >
                      <StatusDot variant={st.dot} label={st.label} />
                      <div className="hg-task-main">
                        <div className="hg-row">
                          <div className="hg-truncate" style={{ flex: 1 }}>
                            <Text size="base" weight={isSelected ? "semibold" : "normal"}>
                              {t.order}. {t.title}
                            </Text>
                          </div>
                          {t.tier === "milestone" ? <Badge variant="warning" label="TEST" /> : null}
                        </div>
                        <div className="hg-truncate">
                          <Text size="sm" color="secondary" hasTabularNumbers>
                            {t.path} · L{t.start_line}-{t.end_line}
                          </Text>
                        </div>
                      </div>
                      <Button
                        variant="ghost"
                        size="sm"
                        label="Open file in editor"
                        onClick={(e) => {
                          e.stopPropagation();
                          onAction({ type: "openTaskFile", taskId: t.id });
                        }}
                      >
                        ↗
                      </Button>
                    </div>
                  );
                })}
              </VStack>
            </Collapsible>
          );
        })}

        {provFiles.length > 0 ? (
          <>
            <Divider variant="subtle" />
            <Collapsible
              defaultIsOpen={false}
              trigger={(
                <Text size="sm" color="secondary">
                  Provisioned files ({provFiles.length} not retyped)
                </Text>
              )}
            >
              <div className="hg-prov-scroll">
                {provFiles.map((p) => (
                  <div key={p.path} className="hg-row-between">
                    <Code>{p.path}</Code>
                    <Text size="sm" color="secondary">({p.reason})</Text>
                  </div>
                ))}
              </div>
            </Collapsible>
          </>
        ) : null}
      </VStack>
    </Card>
  );
}

function EnvCheckList({ checks }) {
  const list = Array.isArray(checks) ? checks : [];
  if (list.length === 0) return null;
  return (
    <VStack gap={0.5}>
      {list.map((c) => (
        <div className="hg-env-row" key={c.id}>
          <div className="hg-env-dot">
            <StatusDot
              variant={c.ok ? "success" : (c.required ? "error" : "neutral")}
              label={c.ok ? "OK" : (c.required ? "Missing" : "Optional")}
            />
          </div>
          <Text size="sm" color="secondary">
            <Text size="sm" weight="medium">{c.label}: </Text>
            {c.detail}
          </Text>
        </div>
      ))}
    </VStack>
  );
}

function InstallHintRow({ hint, onAction }) {
  if (!hint) return null;
  return (
    <div className="hg-row-between" style={{ alignItems: "center", gap: 6 }}>
      <Text size="sm" color="secondary" style={{ flex: 1, minWidth: 0, wordBreak: "break-word" }}>
        <Text weight="semibold" size="sm">Suggested install: </Text>
        <Code>{hint}</Code>
      </Text>
      <Button
        variant="ghost"
        size="sm"
        label="Copy"
        onClick={() => onAction({ type: "copyText", text: hint })}
      />
    </div>
  );
}

function ContainerConfigSubcard({ container }) {
  if (!container || !Array.isArray(container.files) || container.files.length === 0) return null;
  const dockerReady = Boolean(container.docker_ready);
  return (
    <div className="hg-subcard">
      <div className="hg-row-between">
        <Text size="base" weight="semibold">Container Config</Text>
        <Badge
          variant={dockerReady ? "success" : "neutral"}
          label={dockerReady ? "Docker ready" : "Docker not found"}
        />
      </div>
      <Text size="sm" color="secondary">
        Detected: <Code>{container.files.join(", ")}</Code>
      </Text>
      <Text size="sm" color="secondary">
        {dockerReady
          ? `${container.docker_version || "Docker detected"} · Ready for devcontainer or containerized builds.`
          : "Optional: install Docker if you want to build inside this repo's container or devcontainer."}
      </Text>
    </div>
  );
}

function RepoEnvSubcard({ env, showPrereqs, readmeContext, onAction }) {
  if (!env || !env.kind || env.kind === "none") return null;

  const prereqs = showPrereqs && readmeContext && Array.isArray(readmeContext.prerequisites)
    ? readmeContext.prerequisites
    : [];

  if (env.kind === "python") {
    const depFiles = Array.isArray(env.dep_files) ? env.dep_files : [];
    const showInstallDeps = env.can_install_deps !== false && depFiles.length > 0;
    return (
      <div className="hg-subcard">
        <div className="hg-row-between">
          <Text size="base" weight="semibold">{env.label || "Isolated Repo Env"}</Text>
          <Badge
            variant={env.ready && env.path ? (env.version_match === false ? "warning" : "success") : "error"}
            label={env.ready && env.path
              ? `${env.python_version ? `Python ${env.python_version}` : "Python"} (${env.creator || "venv"})`
              : "not ready"}
          />
        </div>
        <Text size="sm" color="secondary">
          Path: <Code>.hollowgit/venv</Code>
          {env.required_python ? (
            <> · Required: <Code>{env.required_python}</Code> ({env.required_source || "repo"})</>
          ) : null}
          {" · "}Deps: {depFiles.join(", ") || "none detected"}
        </Text>
        <EnvCheckList checks={env.checks} />
        {prereqs.length > 0 ? (
          <Text size="sm" color="secondary">
            <Text weight="semibold" size="sm">README prerequisites: </Text>
            {prereqs.join("; ")}
          </Text>
        ) : null}
        {env.required_python && env.version_match === false ? (
          <Banner
            status="warning"
            title="Python version mismatch"
            description={`Click Change Python (with uv installed) to recreate venv with ${env.required_python}.`}
          />
        ) : null}
        <InstallHintRow hint={env.install_hint} onAction={onAction} />
        <div className="hg-wrap">
          <Button variant="secondary" size="sm" label="Open Terminal" onClick={() => onAction({ type: "openIsolatedTerminal" })} />
          {showInstallDeps ? (
            <Button variant="secondary" size="sm" label="Install Deps" onClick={() => onAction({ type: "installRepoDeps", target: "python" })} />
          ) : null}
          <Button variant="secondary" size="sm" label="Change Python" onClick={() => onAction({ type: "changePythonVersion" })} />
        </div>
      </div>
    );
  }

  if (env.kind === "c_cpp") {
    const stds = [env.cpp_standard, env.c_standard].filter(Boolean).join(" / ");
    return (
      <div className="hg-subcard">
        <div className="hg-row-between">
          <Text size="base" weight="semibold">{env.label || "C/C++ Toolchain"}</Text>
          <Badge
            variant={env.ready ? "success" : "warning"}
            label={env.summary || (env.ready ? "ready" : "missing tools")}
          />
        </div>
        <Text size="sm" color="secondary">
          Build: <Code>{(env.dep_files || []).join(", ") || env.build_system || "compiler"}</Code>
          {stds ? (
            <> · Standard: <Code>{stds}</Code>{env.standard_source ? ` (${env.standard_source})` : ""}</>
          ) : null}
          {env.required_cmake ? (
            <> · CMake: <Code>{env.required_cmake}</Code></>
          ) : null}
        </Text>
        <EnvCheckList checks={env.checks} />
        {prereqs.length > 0 ? (
          <Text size="sm" color="secondary">
            <Text weight="semibold" size="sm">README prerequisites: </Text>
            {prereqs.join("; ")}
          </Text>
        ) : null}
        {env.warning ? (
          <Banner
            status="warning"
            title="C/C++ toolchain incomplete"
            description={env.warning}
          />
        ) : null}
        <InstallHintRow hint={env.install_hint} onAction={onAction} />
        <div className="hg-wrap">
          <Button variant="secondary" size="sm" label="Open Terminal" onClick={() => onAction({ type: "openIsolatedTerminal" })} />
          <Button variant="secondary" size="sm" label="Re-detect Toolchain" onClick={() => onAction({ type: "refreshRepoEnv" })} />
        </div>
      </div>
    );
  }

  if (env.kind === "js_ts_jsx_tsx") {
    const depFiles = Array.isArray(env.dep_files) ? env.dep_files : [];
    return (
      <div className="hg-subcard">
        <div className="hg-row-between">
          <Text size="base" weight="semibold">{env.label || "Node.js / JS Toolchain"}</Text>
          <Badge
            variant={env.ready ? (env.version_match === false ? "warning" : "success") : "error"}
            label={env.summary || (env.ready ? "ready" : "not ready")}
          />
        </div>
        <Text size="sm" color="secondary">
          Package manager: <Code>{env.package_manager || "npm"}</Code>
          {env.required_node ? (
            <> · Required Node: <Code>{env.required_node}</Code> ({env.required_source || "repo"})</>
          ) : null}
          {" · "}Deps: {depFiles.join(", ") || "none detected"}
        </Text>
        <EnvCheckList checks={env.checks} />
        {prereqs.length > 0 ? (
          <Text size="sm" color="secondary">
            <Text weight="semibold" size="sm">README prerequisites: </Text>
            {prereqs.join("; ")}
          </Text>
        ) : null}
        {env.warning ? (
          <Banner
            status="warning"
            title="Node.js toolchain warning"
            description={env.warning}
          />
        ) : null}
        <InstallHintRow hint={env.install_hint} onAction={onAction} />
        <div className="hg-wrap">
          <Button variant="secondary" size="sm" label="Open Terminal" onClick={() => onAction({ type: "openIsolatedTerminal" })} />
          {env.can_install_deps ? (
            <Button variant="secondary" size="sm" label="Install Deps" onClick={() => onAction({ type: "installRepoDeps", target: "js_ts_jsx_tsx" })} />
          ) : null}
          <Button variant="secondary" size="sm" label="Re-detect" onClick={() => onAction({ type: "refreshRepoEnv" })} />
        </div>
      </div>
    );
  }

  if (env.kind === "static_web") {
    return (
      <div className="hg-subcard">
        <div className="hg-row-between">
          <Text size="base" weight="semibold">{env.label || "Static Web (HTML / CSS)"}</Text>
          <Badge variant="success" label="Ready" />
        </div>
        <Text size="sm" color="secondary">
          {env.summary || "No extra runtime required"} — edit HTML/CSS files directly and preview in a browser.
        </Text>
        {prereqs.length > 0 ? (
          <Text size="sm" color="secondary">
            <Text weight="semibold" size="sm">README prerequisites: </Text>
            {prereqs.join("; ")}
          </Text>
        ) : null}
        <div className="hg-wrap">
          <Button variant="secondary" size="sm" label="Open Terminal" onClick={() => onAction({ type: "openIsolatedTerminal" })} />
        </div>
      </div>
    );
  }

  return null;
}

function EnvironmentCard({ preflight, repoEnv, readmeContext, onAction }) {
  const coreReady = preflight ? Boolean(preflight.ready) : true;
  const missing = preflight ? Number(preflight.missingCount || 0) : 0;
  const checks = (preflight && preflight.checks) || [];
  const okCount = checks.filter((c) => c.ok).length;

  const repoEnvs = repoEnv && Array.isArray(repoEnv.environments) && repoEnv.environments.length > 0
    ? repoEnv.environments
    : (repoEnv && repoEnv.kind && repoEnv.kind !== "none" ? [repoEnv] : []);
  const repoEnvReady = repoEnvs.every((e) => e.ready !== false);
  const overallReady = coreReady && repoEnvReady;
  const containerInfo = repoEnv && repoEnv.container ? repoEnv.container : null;

  return (
    <Card padding={3} elevation="low">
      <VStack gap={2}>
        <div className="hg-row-between">
          <span className="hg-kicker">Environment &amp; Isolation</span>
          <div className="hg-row">
            <Badge
              variant={overallReady ? "success" : (coreReady ? "warning" : "error")}
              label={overallReady ? "Ready" : (coreReady ? "Repo tools needed" : `${missing} missing`)}
            />
            <Button variant="ghost" size="sm" label="Re-check" onClick={() => onAction({ type: "checkEnvironment" })} />
          </div>
        </div>

        <Text size="sm" color="secondary">
          Core tools ({checks.length > 0 ? `${okCount}/${checks.length} OK` : "click Re-check"})
        </Text>
        <VStack gap={1}>
          {checks.length > 0 ? (
            checks.map((c) => (
              <div className="hg-env-row" key={c.id}>
                <div className="hg-env-dot">
                  <StatusDot
                    variant={c.ok ? "success" : (c.required ? "error" : (c.status === "warning" ? "warning" : "neutral"))}
                    label={c.ok ? "OK" : (c.required ? "Missing" : (c.status === "warning" ? "Sign in required" : "Optional"))}
                  />
                </div>
                <VStack gap={0.5} style={{ flex: 1, minWidth: 0 }}>
                  <Text size="base" weight="medium">
                    {c.label}
                    {!c.required ? <Text size="sm" color="secondary"> (optional)</Text> : null}
                  </Text>
                  <Text size="sm" color="secondary">{c.detail}</Text>
                </VStack>
              </div>
            ))
          ) : (
            <Text size="sm" color="secondary">Click Re-check to inspect local tools.</Text>
          )}
        </VStack>

        {repoEnvs.map((envItem, idx) => (
          <RepoEnvSubcard
            key={`${envItem.kind}-${idx}`}
            env={envItem}
            showPrereqs={idx === 0}
            readmeContext={readmeContext}
            onAction={onAction}
          />
        ))}

        <ContainerConfigSubcard container={containerInfo} />
      </VStack>
    </Card>
  );
}

function SettingsView(props) {
  const {
    roadmap,
    preflight,
    projects = [],
    languageLlm = "en",
    llmProvider = "vscode-lm",
    llmModel = "",
    llmBaseUrl = "",
    llmCliPath = "",
    llmReasoningEffort = "default",
    llmEffortOptions = [{ value: "default", label: "Provider default" }],
    llmEffortDetail = "",
    cliProviderStatus = null,
    hasApiKey = false,
    vscodeLmModels = [],
    settingsTab = "ai",
    onAction,
  } = props;

  const [localTab, setLocalTab] = useState(settingsTab || "ai");
  useEffect(() => {
    if (settingsTab) setLocalTab(settingsTab);
  }, [settingsTab]);
  const activeTab = ["ai", "projects", "system"].includes(localTab) ? localTab : "ai";

  const switchTab = (nextTab) => {
    setLocalTab(nextTab);
    onAction({ type: "setSettingsTab", value: nextTab });
  };

  const repoEnv = roadmap && roadmap.session ? roadmap.session.repo_env : null;
  const currentRepoLang = roadmap
    ? (roadmap.teaching_language || (roadmap.session && roadmap.session.language_llm) || "en")
    : null;

  const activeProviderMeta = LLM_PROVIDERS.find((p) => p.id === llmProvider) || LLM_PROVIDERS[0];
  const isVscodeLm = activeProviderMeta.id === "vscode-lm";
  const isCli = activeProviderMeta.kind === "cli";
  const effectiveModel = llmModel || activeProviderMeta.defaultModel || "provider default";
  const effectiveBaseUrl = llmBaseUrl || activeProviderMeta.defaultBaseUrl || "not set";
  const cliStatus = isCli && cliProviderStatus && cliProviderStatus.provider === activeProviderMeta.id
    ? cliProviderStatus
    : null;

  const keyBadgeProps = isVscodeLm
    ? (vscodeLmModels.length > 0
      ? { variant: "success", label: `${vscodeLmModels.length} model(s) ready` }
      : { variant: "error", label: "sign in required" })
    : isCli
      ? (!cliStatus
        ? { variant: "neutral", label: "checking…" }
        : cliStatus.ok
          ? { variant: "success", label: "ready" }
          : (cliStatus.installed && cliStatus.authOk === false
            ? { variant: "warning", label: "sign in required" }
            : { variant: "error", label: "not installed" }))
      : (llmBaseUrl
        ? { variant: "success", label: hasApiKey ? "configured + key" : "configured" }
        : { variant: "error", label: "base URL required" });

  return (
    <VStack gap={2}>
      <header className="hg-header">
        <div className="hg-row-between">
          <Text size="base" weight="semibold">Settings</Text>
          <Button variant="secondary" size="sm" label="← Back" onClick={() => onAction({ type: "closeSettings" })} />
        </div>
        <SegmentedControl
          value={activeTab}
          onChange={switchTab}
          label="Settings sections"
          size="sm"
          layout="fill"
        >
          <SegmentedControlItem value="ai" label="Mentor Guide" />
          <SegmentedControlItem value="projects" label={`Projects (${projects.length})`} />
          <SegmentedControlItem value="system" label="System" />
        </SegmentedControl>
      </header>

      {activeTab === "ai" ? (
        <Card padding={3} elevation="low">
          <VStack gap={2}>
            <div className="hg-row-between">
              <span className="hg-kicker">Mentor Guide</span>
              <Badge variant="info" label="Required" />
            </div>

            <Selector
              label="LLM Provider"
              size="sm"
              value={activeProviderMeta.id}
              options={LLM_PROVIDERS.map((p) => ({ value: p.id, label: p.label }))}
              onChange={(val) => val && onAction({ type: "setLlmProvider", value: val })}
            />

            <div className="hg-subcard">
              <div className="hg-row-between">
                <Text size="sm" weight="semibold">
                  {isVscodeLm ? "VS Code Language Model" : (isCli ? activeProviderMeta.label : "Custom OpenAI Endpoint")}
                </Text>
                <div className="hg-row">
                  <Badge variant={keyBadgeProps.variant} label={keyBadgeProps.label} />
                  {isCli ? (
                    <Button variant="ghost" size="sm" label="Re-check" onClick={() => onAction({ type: "checkCliProvider" })} />
                  ) : null}
                </div>
              </div>
              {isVscodeLm ? (
                <>
                  <Text size="sm" color="secondary">
                    Model: <Code>{effectiveModel}</Code> · Built-in <Code>vscode.lm</Code> (Copilot Free/Pro)
                  </Text>
                  <div className="hg-wrap">
                    <Button variant="secondary" size="sm" label="Choose VS Code Model" onClick={() => onAction({ type: "editLlmModel" })} />
                  </div>
                </>
              ) : isCli ? (
                <>
                  <Text size="sm" color="secondary">
                    Model: <Code>{effectiveModel}</Code>
                    {llmCliPath ? <> · CLI: <Code>{llmCliPath}</Code></> : null}
                  </Text>
                  {cliStatus && cliStatus.detail ? (
                    <Text size="sm" color={cliStatus.ok ? "secondary" : "error"}>
                      {cliStatus.detail}
                    </Text>
                  ) : null}
                  {cliStatus && !cliStatus.installed && cliStatus.installHint ? (
                    <InstallHintRow hint={cliStatus.installHint} onAction={onAction} />
                  ) : null}
                  <Text size="sm" color="secondary">
                    {(cliStatus && cliStatus.policyNote) || activeProviderMeta.policyNote}
                  </Text>
                  <div className="hg-wrap">
                    <Button variant="secondary" size="sm" label="Model" onClick={() => onAction({ type: "editLlmModel" })} />
                    <Button variant="secondary" size="sm" label="CLI Path" onClick={() => onAction({ type: "editLlmCliPath" })} />
                  </div>
                </>
              ) : (
                <>
                  <Text size="sm" color="secondary">
                    Model: <Code>{effectiveModel}</Code> · <Code>{effectiveBaseUrl}</Code>
                  </Text>
                  <div className="hg-wrap">
                    <Button variant="secondary" size="sm" label={hasApiKey ? "Update API Key" : "Set API Key"} onClick={() => onAction({ type: "setLlmApiKey" })} />
                    {hasApiKey ? (
                      <Button variant="ghost" size="sm" label="Clear Key" onClick={() => onAction({ type: "clearLlmApiKey" })} />
                    ) : null}
                    <Button variant="secondary" size="sm" label="Model" onClick={() => onAction({ type: "editLlmModel" })} />
                    <Button variant="secondary" size="sm" label="Base URL" onClick={() => onAction({ type: "editLlmBaseUrl" })} />
                  </div>
                </>
              )}
              {llmEffortOptions.length > 1 ? (
                <Selector
                  label="Thinking Effort"
                  size="sm"
                  value={llmReasoningEffort}
                  options={llmEffortOptions}
                  onChange={(val) => val && onAction({ type: "setLlmReasoningEffort", value: val })}
                />
              ) : (
                <Text size="sm" color="secondary">Thinking Effort: Provider default</Text>
              )}
              {llmEffortDetail ? <Text size="sm" color="secondary">{llmEffortDetail}</Text> : null}
            </div>

            <Divider variant="subtle" />

            <Selector
              label="Mentor Guide Language"
              size="sm"
              value={languageLlm}
              options={LLM_LANGUAGES.map((l) => ({ value: l.code, label: l.label }))}
              onChange={(val) => val && onAction({ type: "setLanguageLlm", value: val })}
            />

            {roadmap ? (
              <Button
                variant="primary"
                size="sm"
                width="100%"
                label={`Apply "${languageLlm}" to Current Repo${currentRepoLang && currentRepoLang !== languageLlm ? ` (now: ${currentRepoLang})` : ""}`}
                onClick={() => onAction({ type: "applyLanguageToRepo" })}
              />
            ) : null}

          </VStack>
        </Card>
      ) : null}

      {activeTab === "projects" ? (
        <>
          <Card padding={3} elevation="low">
            <VStack gap={2}>
              <div className="hg-row-between">
                <span className="hg-kicker">Practice Projects</span>
                <Text size="sm" color="secondary">{projects.length} folder(s)</Text>
              </div>
              {projects.length > 0 ? (
                <VStack gap={1}>
                  {projects.map((p) => (
                    <div
                      key={p.dir}
                      role="button"
                      tabIndex={0}
                      className={`hg-task-row ${p.isCurrent ? "is-selected" : ""}`}
                      onClick={() => onAction({ type: "switchProjectDir", dir: p.dir })}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          onAction({ type: "switchProjectDir", dir: p.dir });
                        }
                      }}
                    >
                      <div className="hg-task-main">
                        <Text size="base" weight="medium">{p.folderName}</Text>
                        <Text size="sm" color="secondary">{p.repoLabel} · {p.passed}/{p.total} tasks</Text>
                      </div>
                      <div className="hg-row">
                        {p.isCurrent ? <Badge variant="success" label="current" /> : <Text size="sm" color="secondary">open ↗</Text>}
                        <span className="hg-danger-action">
                          <Button
                            variant="ghost"
                            size="sm"
                            label="Delete"
                            onClick={(e) => {
                              e.stopPropagation();
                              onAction({ type: "deleteProjectDir", dir: p.dir });
                            }}
                          />
                        </span>
                      </div>
                    </div>
                  ))}
                </VStack>
              ) : (
                <Text size="sm" color="secondary">
                  No HollowGit project subfolders found yet. Use the Open Repository icon at the top to start one.
                </Text>
              )}
            </VStack>
          </Card>

          {roadmap ? (
            <Card padding={3} elevation="low">
              <VStack gap={2}>
                <div className="hg-row-between">
                  <span className="hg-kicker">Current Session</span>
                  <Badge
                    variant={roadmap.progress && roadmap.progress.graduated ? "success" : "info"}
                    label={roadmap.progress && roadmap.progress.graduated ? "Free-Edit" : "Guided"}
                  />
                </div>
                <Text size="sm" color="secondary">
                  {roadmap.progress && roadmap.progress.graduated
                    ? "Graduated: custom edits never regress progress, AST checks & Ghost Code are paused, and Copilot is re-enabled."
                    : "AST checks verify each file on save. Once all tasks pass, Free-Edit Mode unlocks automatically."}
                </Text>
                <div className="hg-wrap">
                  {roadmap.progress && roadmap.progress.graduated ? (
                    <Button variant="secondary" size="sm" label="Resume Strict AST Checks" onClick={() => onAction({ type: "resumeStrictMode" })} />
                  ) : null}
                  <Button variant="secondary" size="sm" label="Reset Progress" onClick={() => onAction({ type: "resetRepoProgress" })} />
                </div>
              </VStack>
            </Card>
          ) : null}
        </>
      ) : null}

      {activeTab === "system" ? (
        <EnvironmentCard
          preflight={preflight}
          repoEnv={repoEnv}
          readmeContext={roadmap ? roadmap.readme_context : null}
          onAction={onAction}
        />
      ) : null}
    </VStack>
  );
}

export function SidebarApp({ state = {}, colorMode = "dark", onAction = () => {} }) {
  const {
    roadmap = null,
    detail = null,
    activeBlockIndex = 0,
    preflight = null,
    projects = [],
    prefetching = false,
    activity = null,
    notices = [],
    fileCompletion = null,
    settingsOpen = false,
  } = state;

  const selectedTaskId =
    (detail && detail.task ? detail.task.id : null)
    || (roadmap && roadmap.progress ? roadmap.progress.active_task_id : null);

  return (
    <Theme theme={neutralTheme} mode={colorMode}>
      <div className="hg-root">
        <div className="hg-shell">
          <ActivityBanner activity={activity} onAction={onAction} />
          <NoticeCenter notices={notices} onAction={onAction} />

          {settingsOpen ? (
            <SettingsView {...state} onAction={onAction} />
          ) : (
            <>
              <RepoHeader roadmap={roadmap} prefetching={prefetching} onAction={onAction} />
              <FileCompletionChoice completion={fileCompletion} onAction={onAction} />

              {preflight && !preflight.ready ? (
                <Banner
                  status="warning"
                  title="Setup needed"
                  description={`${preflight.missingCount} required tool(s) missing.`}
                  endContent={(
                    <Button variant="secondary" size="sm" label="Settings" onClick={() => onAction({ type: "openSettings", tab: "system" })} />
                  )}
                />
              ) : null}

              {roadmap
                && roadmap.teaching_status === "degraded"
                && roadmap.rolling_enrichment
                && roadmap.rolling_enrichment.pending_count > 0
                && !prefetching ? (
                <Banner
                  status="warning"
                  title={`${roadmap.rolling_enrichment.pending_count} task(s) missing Mentor Guide`}
                  description={`${roadmap.rolling_enrichment.enriched_count}/${roadmap.rolling_enrichment.total_tasks} tasks already enriched. Retry only the missing tasks without regenerating completed ones.`}
                  endContent={(
                    <Button
                      variant="secondary"
                      size="sm"
                      label="Retry Missing"
                      onClick={() => onAction({ type: "retryMissingTeaching" })}
                    />
                  )}
                />
              ) : null}

              {roadmap && roadmap.progress && roadmap.progress.graduated ? (
                <Banner
                  status="success"
                  title="Completed — Free-Edit Mode"
                  description="All tasks passed! Feel free to customize, refactor, or build on top of this repo — AST checks & Ghost Code are paused and Copilot is re-enabled."
                />
              ) : null}

              <ActiveTaskCard detail={detail} activeBlockIndex={activeBlockIndex} onAction={onAction} />

              <RoadmapCard
                roadmap={roadmap}
                selectedTaskId={selectedTaskId}
                projectsCount={(projects || []).length}
                onAction={onAction}
              />
            </>
          )}
        </div>
      </div>
    </Theme>
  );
}
