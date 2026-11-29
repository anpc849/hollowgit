"use strict";

const { execFile } = require("node:child_process");
const { readFile } = require("node:fs/promises");
const { release } = require("node:os");
const path = require("node:path");

const soundPath = path.join(__dirname, "..", "sounds", "file-complete.wav");

function runPlayer(program, args) {
  return new Promise((resolve) => {
    execFile(program, args, { timeout: 3500, windowsHide: true }, (error) => resolve(!error));
  });
}

async function playWindowsSound() {
  const audio = (await readFile(soundPath)).toString("base64");
  // Pass the bundled WAV as bytes so Windows can also play it from a WSL extension host.
  const command = [
    "$ErrorActionPreference = 'Stop'",
    `$bytes = [Convert]::FromBase64String('${audio}')`,
    "$stream = [System.IO.MemoryStream]::new($bytes)",
    "$player = [System.Media.SoundPlayer]::new($stream)",
    "try { $player.PlaySync() } finally { $player.Dispose(); $stream.Dispose() }",
  ].join("; ");
  const powershell = process.platform === "win32"
    ? path.join(process.env.SystemRoot || "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    : "powershell.exe";
  return runPlayer(powershell, ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command]);
}

async function playFileCompletionSound() {
  if (process.platform === "win32") return playWindowsSound();
  if (process.platform === "darwin") return runPlayer("/usr/bin/afplay", [soundPath]);
  if (process.platform !== "linux") return false;

  if (await runPlayer("paplay", [soundPath])) return true;
  if (release().toLowerCase().includes("microsoft") && await playWindowsSound()) return true;
  return runPlayer("aplay", ["-q", soundPath]);
}

module.exports = { playFileCompletionSound };
