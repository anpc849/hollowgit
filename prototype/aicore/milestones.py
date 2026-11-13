"""Consent-gated milestone executor.

This is deliberately **not** a sandbox.  It runs the detected test command as a
child process in the learner workspace with a minimal environment and a timeout.
It refuses to run without both consent and workspace trust, and it never runs in
server mode.  The extension, not the server, is responsible for the stronger
isolation required for untrusted repositories.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field


@dataclass
class ExecResult:
    ran: bool
    ok: bool
    code: str
    command: str = ""
    cwd: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    duration_s: float = 0.0
    output_tail: str = ""
    error: str = ""
    commands: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ran": self.ran,
            "ok": self.ok,
            "code": self.code,
            "command": self.command,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_s": round(self.duration_s, 3),
            "output_tail": self.output_tail,
            "error": self.error,
            "commands": self.commands,
        }


def _inside(path: str, root: str) -> bool:
    path = os.path.realpath(path)
    root = os.path.realpath(root)
    return path == root or path.startswith(root + os.sep)


def _minimal_env(workspace: str) -> dict[str, str]:
    bindir = os.path.dirname(sys.executable)
    return {
        "PATH": os.pathsep.join([bindir, "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": workspace,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
    }


def _run_one(command: str, cwd: str, timeout_s: float, workspace: str) -> ExecResult:
    argv = shlex.split(command)
    if not argv:
        return ExecResult(False, False, "empty_command", command=command, cwd=cwd)
    env = _minimal_env(workspace)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as error:
        return ExecResult(True, False, "exec_failed", command=command, cwd=cwd,
                          error=str(error), duration_s=time.monotonic() - started)
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            output = ""
        proc.wait(timeout=5)
    duration = time.monotonic() - started
    tail = (output or "")[-2000:]
    if timed_out:
        return ExecResult(True, False, "timeout", command=command, cwd=cwd,
                          exit_code=proc.returncode, timed_out=True,
                          duration_s=duration, output_tail=tail)
    ok = proc.returncode == 0
    return ExecResult(True, ok, "passed" if ok else "failed", command=command,
                      cwd=cwd, exit_code=proc.returncode, duration_s=duration,
                      output_tail=tail)


def run_milestone(
    milestone: dict,
    workspace: str,
    *,
    consent: bool = False,
    workspace_trust: bool = False,
    location: str = "client",
    timeout_s: float | None = None,
) -> ExecResult:
    """Run a milestone only in the learner workspace with both gates set."""
    if location != "client":
        return ExecResult(False, False, "server_refused",
                          error="milestones never run on the server")
    if not consent:
        return ExecResult(False, False, "consent_required",
                          error="explicit user consent is required")
    if not workspace_trust:
        return ExecResult(False, False, "workspace_trust_required",
                          error="VS Code Workspace Trust is required")
    commands = milestone.get("commands") or []
    if not commands:
        return ExecResult(False, False, "no_commands", error="milestone has no commands")
    results: list[ExecResult] = []
    for command in commands:
        if command.get("kind") != "test":
            results.append(ExecResult(False, False, "non_test_command",
                                      command=command.get("command", "")))
            break
        cwd = os.path.realpath(os.path.join(workspace, command.get("cwd", ".")))
        if not _inside(cwd, workspace):
            results.append(ExecResult(False, False, "bad_cwd",
                                      command=command.get("command", ""), cwd=cwd,
                                      error="cwd escapes the learner workspace"))
            break
        result = _run_one(
            command.get("command", ""), cwd,
            float(timeout_s if timeout_s is not None else command.get("timeout_s", 600)),
            workspace,
        )
        results.append(result)
        if not result.ok:
            break
    combined_output = "\n".join(r.output_tail for r in results if r.output_tail)
    return ExecResult(
        ran=any(r.ran for r in results),
        ok=all(r.ok for r in results) and bool(results),
        code=results[-1].code if results else "no_commands",
        command="; ".join(c.get("command", "") for c in commands),
        cwd=results[0].cwd if results else "",
        exit_code=results[-1].exit_code if results else None,
        timed_out=any(r.timed_out for r in results),
        duration_s=sum(r.duration_s for r in results),
        output_tail=combined_output[-2000:],
        error=results[-1].error if results else "",
        commands=[r.as_dict() for r in results],
    )


class MilestoneExecutor:
    """Convenience wrapper carrying the consent/trust/location flags."""

    def __init__(self, *, consent: bool = False, workspace_trust: bool = False,
                 location: str = "client", timeout_s: float | None = None):
        self.consent = consent
        self.workspace_trust = workspace_trust
        self.location = location
        self.timeout_s = timeout_s
        self.calls: list[dict] = []

    def run(self, milestone: dict, workspace: str) -> ExecResult:
        self.calls.append({"milestone": milestone.get("id"), "workspace": workspace})
        return run_milestone(
            milestone, workspace,
            consent=self.consent,
            workspace_trust=self.workspace_trust,
            location=self.location,
            timeout_s=self.timeout_s,
        )
