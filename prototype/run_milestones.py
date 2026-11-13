"""Run the milestone scenarios (a)-(h) on deterministic sample repositories."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from aicore.manifest import build_manifest  # noqa: E402
from aicore.milestones import MilestoneExecutor, run_milestone  # noqa: E402
from aicore.plan import build_plan  # noqa: E402
from aicore.simulate import simulate  # noqa: E402
from aicore.validate import validate_plan  # noqa: E402
from sample_repo.build_sample import build_variant  # noqa: E402


def publish(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f": {detail}" if detail else ""))
    return ok


def _prepare(root: str, variant: str):
    repo = build_variant(root, variant)
    extraction = build_manifest(repo, include_docs={"README.md"})
    plan = build_plan(extraction, enable_milestones=True)
    issues = validate_plan(plan, extraction)
    return repo, extraction, plan, issues


def _milestone_task(plan: dict) -> dict:
    return next(t for t in plan["tasks"] if t["pass"].get("tier") == "milestone")


def _workspace(root: str, name: str) -> str:
    path = os.path.join(root, "ws-" + name)
    os.makedirs(path, exist_ok=True)
    return path


def _stray_processes() -> list[str]:
    try:
        out = subprocess.run(
            ["pgrep", "-af", "[u]nittest discover -s tests"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line for line in out.splitlines() if line.strip()]


def main() -> int:
    root = tempfile.mkdtemp(prefix="aicore-milestones-", dir=os.environ.get("TMPDIR", "/tmp"))
    failures: list[str] = []
    print(f"sample root: {root}")
    try:
        # (a) good repo: every code task passes and the milestone executes.
        good_repo, good_ex, good_plan, issues = _prepare(root, "good")
        ok = publish("(a) good plan validates", not issues,
                     "no issues" if not issues else str([i.as_dict() for i in issues[:4]]))
        if not ok:
            failures.append("a-validate")
        ms = good_plan["milestones"]
        last_non_doc = max(
            (t for t in good_plan["tasks"]
             if next(f for f in good_ex.manifest["files"]
                     if f["path"] == t["target"]["files"][0]["path"])["class"] != "doc"),
            key=lambda t: t["order"],
        )
        ok = publish("(a) one milestone after the last non-doc task",
                     len(ms) == 1 and ms[0]["after_task_id"] == last_non_doc["id"],
                     f"{ms[0]['after_task_id'] if ms else None} == {last_non_doc['id']}")
        if not ok:
            failures.append("a-placement")
        good_ws = _workspace(root, "good")
        good_exec = MilestoneExecutor(consent=True, workspace_trust=True, timeout_s=10)
        good_result = simulate(good_plan, good_ex, good_ws, milestone_executor=good_exec)
        ok = publish("(a) good learner simulation passes",
                     good_result["ok"] and good_result["completed"] and good_result.get("files_compared") == len(good_ex.manifest["files"]),
                     f"{len(good_result.get('completed', []))}/{len(good_plan['tasks'])} tasks, "
                     f"{good_result.get('files_compared')} files")
        if not ok:
            failures.append("a-simulate")
        milestone_result = next((t for t in good_result["tasks"] if "exec" in t), None)
        ok = publish("(a) milestone test command passed",
                     bool(milestone_result and milestone_result["exec"]["ok"] and
                          milestone_result["exec"]["code"] == "passed"),
                     str(milestone_result["exec"]["code"] if milestone_result else "no exec"))
        if not ok:
            failures.append("a-exec")

        # (b) wrong character in the milestone task is caught before exec.
        spy = MilestoneExecutor(consent=True, workspace_trust=True, timeout_s=10)
        bad_ws = _workspace(root, "wrong")
        milestone_id = _milestone_task(good_plan)["id"]

        def corrupt(task, workspace):
            if task["id"] == milestone_id:
                path = os.path.join(workspace, "tests/test_core.py")
                with open(path, "wb") as handle:
                    handle.write(b"import unitXest\n")

        bad_result = simulate(good_plan, good_ex, bad_ws, milestone_executor=spy,
                              mutate=corrupt)
        failed_task = next((t for t in bad_result["tasks"] if not t["ok"]), None)
        ok = publish("(b) wrong code is caught before exec",
                     not bad_result["ok"] and failed_task and failed_task["id"] == milestone_id
                     and not spy.calls,
                     f"failed={failed_task['id'] if failed_task else None}, "
                     f"exec_calls={len(spy.calls)}")
        if not ok:
            failures.append("b")

        # (c) failing tests: all code checks pass, the milestone fails, next locked.
        failing_repo, failing_ex, failing_plan, failing_issues = _prepare(root, "failing")
        failing_ws = _workspace(root, "failing")
        failing_exec = MilestoneExecutor(consent=True, workspace_trust=True, timeout_s=10)
        failing_result = simulate(failing_plan, failing_ex, failing_ws,
                                  milestone_executor=failing_exec)
        failed_ms = next((t for t in failing_result["tasks"] if "exec" in t), None)
        next_task = next(
            (t for t in failing_plan["tasks"]
             if t["order"] == _milestone_task(failing_plan)["order"] + 1),
            None,
        )
        prior_ok = all(t["ok"] for t in failing_result["tasks"] if t.get("exec") is None)
        ok = publish("(c) failing tests block the milestone and next task",
                     prior_ok and not failing_result["ok"] and failed_ms and
                     failed_ms["exec"]["code"] == "failed" and next_task and
                     next_task["id"] not in failing_result["completed"],
                     f"exec={failed_ms['exec']['code'] if failed_ms else None}, "
                     f"next={next_task['target']['files'][0]['path'] if next_task else None}")
        if not ok:
            failures.append("c")

        # (d) hanging tests hit the timeout and leave no process.
        hanging_repo, hanging_ex, hanging_plan, _ = _prepare(root, "hanging")
        hanging_ws = _workspace(root, "hanging")
        hanging_exec = MilestoneExecutor(consent=True, workspace_trust=True, timeout_s=1)
        started = time.monotonic()
        hanging_result = simulate(hanging_plan, hanging_ex, hanging_ws,
                                  milestone_executor=hanging_exec)
        elapsed = time.monotonic() - started
        hanging_ms = next((t for t in hanging_result["tasks"] if "exec" in t), None)
        stray = _stray_processes()
        ok = publish("(d) hanging tests time out and leave no process",
                     not hanging_result["ok"] and hanging_ms and
                     hanging_ms["exec"]["timed_out"] and elapsed < 10 and not stray,
                     f"timed_out={hanging_ms['exec']['timed_out'] if hanging_ms else None}, "
                     f"elapsed={elapsed:.2f}s, stray={len(stray)}")
        if not ok:
            failures.append("d")

        # (e) no tests: no milestone, code-only completion.
        no_repo, no_ex, no_plan, no_issues = _prepare(root, "notests")
        no_ws = _workspace(root, "notests")
        no_result = simulate(no_plan, no_ex, no_ws)
        ok = publish("(e) no-tests repo has no milestones and completes",
                     not no_plan["milestones"] and no_result["ok"] and
                     no_result.get("files_compared") == len(no_ex.manifest["files"]),
                     f"milestones={len(no_plan['milestones'])}, "
                     f"tasks={len(no_result.get('completed', []))}")
        if not ok:
            failures.append("e")

        # (f) consent/trust/server gates: nothing runs.
        gate_ws = _workspace(root, "gate")
        gate_milestone = {
            "id": "gate",
            "commands": [{
                "kind": "test",
                "command": "python -c \"open('ran.txt','w').write('ran')\"",
                "cwd": ".",
                "timeout_s": 5,
            }],
        }
        gate_results = [
            run_milestone(gate_milestone, gate_ws, consent=False, workspace_trust=True),
            run_milestone(gate_milestone, gate_ws, consent=True, workspace_trust=False),
            run_milestone(gate_milestone, gate_ws, consent=True, workspace_trust=True,
                          location="server"),
        ]
        marker_exists = os.path.exists(os.path.join(gate_ws, "ran.txt"))
        ok = publish("(f) exec without consent/trust is refused and runs nothing",
                     all(not r.ran and not r.ok for r in gate_results) and not marker_exists,
                     ", ".join(r.code for r in gate_results))
        if not ok:
            failures.append("f")

        # (g) a hypothetical early milestone fails; the real placement passes.
        first_task = good_plan["tasks"][0]
        early_ws = _workspace(root, "early")
        early = simulate(good_plan, good_ex, early_ws, stop_after_task=first_task["id"])
        early_exec = run_milestone(good_plan["milestones"][0], early_ws,
                                   consent=True, workspace_trust=True, timeout_s=10)
        ok = publish("(g) mid-plan milestone is rejected by placement evidence",
                     early.get("partial") and not early_exec.ok and
                     good_plan["milestones"][0]["after_task_id"] == last_non_doc["id"],
                     f"early={early_exec.code}, actual_after={good_plan['milestones'][0]['after_task_id']}")
        if not ok:
            failures.append("g")

        # (h) the command's cwd is the learner workspace, not the source clone.
        provenance_ws = _workspace(root, "provenance")
        provenance = {
            "id": "provenance",
            "commands": [{
                "kind": "test",
                "command": "python -c \"import os; open('exec_cwd.txt','w').write(os.getcwd())\"",
                "cwd": ".",
                "timeout_s": 5,
            }],
        }
        prov_result = run_milestone(provenance, provenance_ws,
                                    consent=True, workspace_trust=True)
        marker = os.path.join(provenance_ws, "exec_cwd.txt")
        actual_cwd = open(marker, encoding="utf-8").read() if os.path.exists(marker) else ""
        ok = publish("(h) tests run in the learner workspace",
                     prov_result.ok and os.path.realpath(actual_cwd) == os.path.realpath(provenance_ws)
                     and os.path.realpath(provenance_ws) != os.path.realpath(good_repo),
                     f"cwd={actual_cwd}, source={good_repo}")
        if not ok:
            failures.append("h")

        stray = _stray_processes()
        publish("all scenarios: no stray unittest processes", not stray, f"stray={len(stray)}")
        if stray:
            failures.append("stray-process")
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {', '.join(failures)}")
        return 1
    print("RESULT: PASS (milestones a-h)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
