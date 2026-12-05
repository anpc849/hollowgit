"use strict";

const DEFAULT_EFFORT = "medium";
const EFFORT_LABELS = {
  default: "Provider default",
  off: "Off",
  on: "On",
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Maximum",
  ultra: "Ultra",
};
const LEVELS = ["low", "medium", "high"];
const CUSTOM_FORMATS = new Set(["auto", "chat-completions", "openrouter", "ollama", "lmstudio"]);

function effortOptions(values) {
  return ["default", ...new Set(values.filter((value) => value !== "default" && Object.hasOwn(EFFORT_LABELS, value)))]
    .map((value) => ({ value, label: EFFORT_LABELS[value] }));
}

function normalizeEffort(value) {
  return Object.hasOwn(EFFORT_LABELS, value) ? value : DEFAULT_EFFORT;
}

function customEffortProvider(baseUrl, format) {
  if (CUSTOM_FORMATS.has(format) && format !== "auto") return format;
  try {
    const url = new URL(baseUrl);
    if (url.hostname === "api.openai.com") return "openai";
    if (url.hostname === "openrouter.ai") return "openrouter";
    if (url.hostname === "generativelanguage.googleapis.com") return "gemini";
    if (url.hostname === "ollama.com") return "ollama";
    if (["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)) {
      if (url.port === "11434") return "ollama";
      if (url.port === "1234") return "lmstudio";
    }
  } catch {
    // The Custom endpoint can be empty while it is being configured.
  }
  return "";
}

function vscodeEffortLevels(model) {
  const advertised = model?.modelOptions?.reasoningEffort;
  const levels = Array.isArray(advertised) ? advertised : advertised?.enum;
  return Array.isArray(levels) ? levels : [];
}

function providerEffortLevels(provider, { model, baseUrl, customFormat, vscodeModel, localLevels }) {
  if (provider === "codex") return [...LEVELS, "xhigh", "max", "ultra"];
  if (provider === "antigravity") return [...LEVELS, "xhigh", "max"];
  if (provider === "opencode") return model ? [...LEVELS, "xhigh", "max"] : [];
  if (provider === "vscode-lm") return vscodeModel?.effortLevels || [];

  switch (customEffortProvider(baseUrl, customFormat)) {
    case "ollama":
    case "lmstudio":
      return localLevels || [];
    case "openai":
      return /^(?:gpt-[56](?:[.-]|$)|o[134](?:-|$))/i.test(model) ? [...LEVELS, "xhigh", "max"] : [];
    case "gemini":
      return /^(?:models\/)?gemini-[34]/i.test(model) ? ["minimal", ...LEVELS] : LEVELS;
    case "openrouter":
      return [...LEVELS, "xhigh", "max", "on", "off"];
    case "chat-completions":
      return [...LEVELS, "xhigh", "off"];
    default:
      return [];
  }
}

module.exports = { customEffortProvider, DEFAULT_EFFORT, effortOptions, normalizeEffort, providerEffortLevels, vscodeEffortLevels };
