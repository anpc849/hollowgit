"""Consent-gated milestone executor with streaming output cap.

This is explicitly **not** a sandbox. It runs detected test commands as a child
process in the learner workspace with a minimal environment, a timeout, process
group cleanup, and a streaming output byte cap. It refuses to run without both
explicit user consent and workspace trust, and never runs in server mode.
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field


MAX_STREAM_BYTES = 65536
TAIL_CHARS = 4000


@dataclass
class ExecResult:
    ran: bool
    ok: bool
    code: str
    command: str = ""
    cwd: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    truncated_output: bool = False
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
            "truncated_output": self.truncated_output,
            "duration_s": round(self.duration_s, 3),
            "output_tail": self.output_tail,
            "error": self.error,
            "commands": self.commands,
        }


def _inside(path: str, root: str) -> bool:
    real_path = os.path.normcase(os.path.realpath(path))
    real_root = os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([real_root, real_path]) == real_root
    except ValueError:
        return False


def _minimal_env(workspace: str, venv_dir: str | None = None) -> dict[str, str]:
    bindir = os.path.dirname(sys.executable)
    extra_paths: list[str] = []
    if venv_dir:
        for sub in ("bin", "Scripts"):
            cand = os.path.join(venv_dir, sub)
            if os.path.isdir(cand):
                extra_paths.append(cand)
                break
    node_bin = os.path.join(workspace, "node_modules", ".bin")
    if os.path.isdir(node_bin):
        extra_paths.append(node_bin)
    if os.name == "nt":
        extra_paths.append(bindir)
        system_root = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
        extra_paths.extend([os.path.join(system_root, "System32"), system_root])
    else:
        extra_paths.extend([bindir, "/usr/local/bin", "/usr/bin", "/bin"])
    # Preserve Node and C/C++ toolchain bin dirs if present on PATH so test/build commands work.
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        low = entry.lower()
        if entry and any(
            tok in low
            for tok in ("nvm", "node", "bun", "npm", "pnpm", "yarn", "cmake", "mingw", "msys", "llvm", "clang", "ninja")
        ) and entry not in extra_paths:
            extra_paths.append(entry)
    env = {
        "PATH": os.pathsep.join(extra_paths),
        "HOME": workspace,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONUTF8": "1",
        "CI": "1",
    }
    if os.name == "nt":
        # Preserve minimal OS runtime vars required by Python/Node/SSL on Windows (never secrets/tokens).
        for win_key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "SYSTEMDRIVE"):
            val = os.environ.get(win_key)
            if val:
                env[win_key] = val
        env["USERPROFILE"] = workspace
    if venv_dir:
        env["VIRTUAL_ENV"] = venv_dir
    return env


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a child process and its entire process group on both POSIX and Windows."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            proc.kill()
        except OSError:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass


def _venv_python_for(venv_dir: str | None) -> str | None:
    if not venv_dir:
        return None
    for rel in (os.path.join("bin", "python"), os.path.join("Scripts", "python.exe")):
        cand = os.path.join(venv_dir, rel)
        if os.path.isfile(cand):
            return cand
    return None


def _split_command(command: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(command)
    command = command.lstrip()
    if not command:
        return []

    # Windows uses backslashes in paths and double quotes to group arguments.
    # shlex's non-POSIX mode retains those quotes, which subprocess then escapes again.
    from ctypes import POINTER, WinDLL, WinError, byref, c_int, c_void_p, c_wchar_p

    parse = WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    parse.argtypes = (c_wchar_p, POINTER(c_int))
    parse.restype = POINTER(c_wchar_p)
    free = WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = (c_void_p,)
    free.restype = c_void_p
    count = c_int()
    args = parse(command, byref(count))
    if not args:
        raise WinError()
    try:
        return [args[i] for i in range(count.value)]
    finally:
        free(args)


def _run_one(
    command: str,
    cwd: str,
    timeout_s: float,
    workspace: str,
    venv_dir: str | None = None,
) -> ExecResult:
    try:
        argv = _split_command(command)
    except (ValueError, OSError) as error:
        return ExecResult(False, False, "invalid_command", command=command, cwd=cwd, error=str(error))
    if not argv:
        return ExecResult(False, False, "empty_command", command=command, cwd=cwd)
    # Prefer the repo's isolated virtualenv interpreter when present; fall back to sys.executable.
    if argv[0] in {"python", "python3"}:
        argv[0] = _venv_python_for(venv_dir) or sys.executable
    env = _minimal_env(workspace, venv_dir=venv_dir)
    if not os.path.isabs(argv[0]):
        resolved_bin = shutil.which(argv[0], path=env["PATH"])
        if resolved_bin:
            argv[0] = resolved_bin
    started = time.monotonic()
    popen_kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except OSError as error:
        return ExecResult(True, False, "exec_failed", command=command, cwd=cwd,
                          error=str(error), duration_s=time.monotonic() - started)

    chunks: list[bytes] = []
    total_bytes = 0
    truncated = False

    def reader() -> None:
        nonlocal total_bytes, truncated
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes <= MAX_STREAM_BYTES:
                chunks.append(chunk)
            else:
                truncated = True
                # Keep a rolling tail window without growing memory unboundedly.
                chunks.append(chunk)
                while sum(len(c) for c in chunks) > MAX_STREAM_BYTES and len(chunks) > 1:
                    chunks.pop(0)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    thread.join(timeout=5)
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    duration = time.monotonic() - started
    output = b"".join(chunks).decode("utf-8", "replace")
    tail = output[-TAIL_CHARS:]
    if timed_out:
        return ExecResult(
            True, False, "timeout", command=command, cwd=cwd,
            exit_code=proc.returncode, timed_out=True,
            truncated_output=truncated, duration_s=duration, output_tail=tail,
        )
    ok = proc.returncode == 0
    return ExecResult(
        True, ok, "passed" if ok else "failed", command=command, cwd=cwd,
        exit_code=proc.returncode, truncated_output=truncated,
        duration_s=duration, output_tail=tail,
    )


def run_milestone(
    milestone: dict,
    workspace: str,
    *,
    consent: bool = False,
    workspace_trust: bool = False,
    location: str = "client",
    timeout_s: float | None = None,
    venv_dir: str | None = None,
) -> ExecResult:
    """Run a milestone only in the learner workspace with both gates enabled."""
    if location != "client":
        return ExecResult(False, False, "server_refused",
                          error="milestones never run on the server")
    if not consent:
        return ExecResult(False, False, "consent_required",
                          error="explicit user consent is required")
    if not workspace_trust:
        return ExecResult(False, False, "workspace_trust_required",
                          error="Workspace Trust is required")
    commands = milestone.get("commands") or []
    if not commands:
        return ExecResult(False, False, "no_commands", error="milestone has no commands")
    results: list[ExecResult] = []
    for command in commands:
        if command.get("kind") not in {"test", "build"}:
            results.append(ExecResult(False, False, "unsupported_command_kind",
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
            venv_dir=venv_dir,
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
        truncated_output=any(r.truncated_output for r in results),
        duration_s=sum(r.duration_s for r in results),
        output_tail=combined_output[-TAIL_CHARS:],
        error=results[-1].error if results else "",
        commands=[r.as_dict() for r in results],
    )
