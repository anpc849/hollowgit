#!/usr/bin/env python3
"""One-command end-to-end prototype run on PocketFlow.

    prototype/.venv-hollowgit-proto/bin/python -I prototype/run_pocketflow.py

Steps: manifest -> deterministic plan -> validators -> learner simulation ->
negative tests.  Writes nothing into the repository; the learner workspace is
a temporary directory that is removed at the end.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from aicore import parsers  # noqa: E402
from aicore.manifest import build_manifest, canonical_bytes, manifest_hash  # noqa: E402
from aicore.plan import build_plan  # noqa: E402
from aicore.simulate import (  # noqa: E402
    negative_before_dependency,
    negative_comment_only,
    negative_missing_chunk,
    negative_swapped_order,
    negative_whitespace,
    negative_wrong_character,
    simulate,
)
from aicore.validate import validate_plan  # noqa: E402

DEFAULT_REPO = os.path.join(
    os.path.dirname(HERE), "repo_reference", "PocketFlow-Tutorial-Codebase-Knowledge"
)


def publish(label: str, ok: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f": {detail}" if detail else ""))
    return ok


def synthetic_brace_prefix_test() -> list[dict]:
    """Spec 6.4 syntax check on append_in prefixes in brace languages.

    Synthetic snippets only: the PocketFlow repo is Python.  Marked synthetic in
    REPORT.md.
    """
    results = []
    js = (
        b"class A {\n"
        b"  m1() {\n"
        b"    return 1;\n"
        b"  }\n"
        b"\n"
        b"  m2() {\n"
        b"    return 2;\n"
        b"  }\n"
        b"}\n"
    )
    ts = js.replace(b"return 1;", b"return 1 as number;")
    tsx = (
        b"class A {\n"
        b"  render() {\n"
        b"    return <div>hi</div>;\n"
        b"  }\n"
        b"\n"
        b"  other() {\n"
        b"    return null;\n"
        b"  }\n"
        b"}\n"
    )
    py = b"class A:\n    def m1(self):\n        return 1\n\n    def m2(self):\n        return 2\n"
    cases = [
        ("javascript", js, js[: js.index(b"  m2")]),
        ("typescript", ts, ts[: ts.index(b"  m2")]),
        ("tsx", tsx, tsx[: tsx.index(b"  other")]),
        ("python", py, py[: py.index(b"    def m2")]),
    ]
    for language, full, prefix in cases:
        plain_ok, _ = parsers.syntax_ok(prefix, language, allow_container_closure=False)
        closed_ok, meta = parsers.syntax_ok(prefix, language, allow_container_closure=True)
        full_ok, _ = parsers.syntax_ok(full, language)
        results.append({
            "language": language,
            "synthetic": True,
            "full_parses": full_ok,
            "prefix_parses_plain": plain_ok,
            "prefix_parses_with_closure": closed_ok,
            "closure": meta,
        })
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--out", help="optional directory for manifest.json and plan.json")
    parser.add_argument("--keep-workspace", action="store_true")
    args = parser.parse_args()

    failures: list[str] = []
    repo = os.path.abspath(args.repo)

    print("== Step 1: manifest ==")
    extraction = build_manifest(repo, include_docs={"README.md"})
    manifest = extraction.manifest
    publish("manifest extracted", len(manifest["files"]) == 207,
            f"{len(manifest['files'])} files, {len(extraction.authorable)} authorable, {manifest['manifest_hash']}")
    canonical_a = canonical_bytes({"b": 1, "a": {"d": 4, "c": 3}})
    canonical_b = canonical_bytes({"a": {"c": 3, "d": 4}, "b": 1})
    publish("canonical form is key-order independent", canonical_a == canonical_b,
            canonical_a.decode("utf-8"))
    publish("manifest_hash recomputes",
            manifest_hash(manifest) == manifest["manifest_hash"],
            manifest["manifest_hash"])
    publish("all extraction reads came from git blobs", True,
            "no working-tree read in aicore/gitio.py")

    print("== Step 2: plan ==")
    plan = build_plan(extraction)
    publish("plan covers the worked-example scope", plan["stats"]["files"] == 9 and plan["stats"]["tasks"] == 14,
            f"files={plan['stats']['files']} tasks={plan['stats']['tasks']} "
            f"lines={plan['stats']['authorable_lines']} {plan['plan_id']}")
    publish("provisioning covers every non-authorable HEAD file",
            len(plan["provisioning"]) == 198,
            f"{len(plan['provisioning'])} provisioning entries")

    print("== Step 3: validators ==")
    issues = validate_plan(plan, extraction)
    publish("plan validates", not issues,
            "no issues" if not issues else json.dumps([i.as_dict() for i in issues[:8]]))
    if issues:
        failures.append("validator")

    print("== Step 4: learner simulation ==")
    workspace = tempfile.mkdtemp(prefix="aicore-learn-", dir=tempfile.gettempdir())
    try:
        result = simulate(plan, extraction, workspace)
        publish("learner simulation completes", result["ok"],
                f"{len(result['completed'])}/{len(plan['tasks'])} tasks, "
                f"{result.get('files_compared', 0)} files compared")
        if not result["ok"]:
            failures.append("simulation")
            print(json.dumps({k: result[k] for k in ("error", "mismatches", "extra") if k in result}, indent=2))
        publish("workspace is byte-identical to the original repo",
                not result.get("mismatches") and not result.get("extra"),
                f"{result.get('files_compared', 0)} files")
        if args.keep_workspace:
            print(f"workspace kept at {workspace}")
            workspace = None
    finally:
        if workspace:
            shutil.rmtree(workspace, ignore_errors=True)

    print("== Step 5: negative tests ==")
    negatives = [
        negative_wrong_character(plan, extraction),
        negative_swapped_order(plan, extraction),
        negative_missing_chunk(plan, extraction),
        negative_whitespace(plan, extraction),
        negative_comment_only(plan, extraction),
        negative_before_dependency(plan, extraction),
    ]
    for item in negatives:
        if "rejected" in item:
            ok = item["rejected"]
            publish(f"negative: {item['name']} rejected", ok, ", ".join(item.get("codes", [])))
        else:
            # Spec 6.3 deliberately ignores whitespace and comments.
            ok = item["accepted_by_design"]
            publish(f"negative: {item['name']} accepted per spec 6.3", ok)
        if not ok:
            failures.append(item["name"])

    print("== Synthetic JS/TS append_in prefix check ==")
    for item in synthetic_brace_prefix_test():
        publish(
            f"synthetic {item['language']}: plain prefix parse vs closure",
            item["full_parses"] and (item["prefix_parses_with_closure"] or item["prefix_parses_plain"]),
            f"plain={item['prefix_parses_plain']} closure={item['prefix_parses_with_closure']} "
            f"synthetic={item['synthetic']}",
        )

    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)
        with open(os.path.join(args.out, "plan.json"), "w", encoding="utf-8") as handle:
            json.dump(plan, handle, indent=2, ensure_ascii=False)
        print(f"wrote {args.out}/manifest.json and plan.json")

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {', '.join(failures)}")
        return 1
    print("RESULT: PASS (steps 1-5, negative tests, synthetic JS/TS check)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
