"""Negative tests that work for any repository in the prototype."""

from __future__ import annotations

import copy
import tempfile

from . import parsers
from .manifest import Extraction
from .simulate import simulate, _write
from .validate import run_checks, validate_plan

CODE_LANGUAGES = {parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx"}


def _code_task(plan: dict, extraction: Extraction) -> dict:
    candidates = []
    for task in plan["tasks"]:
        target = task["target"]["files"][0]
        entry = next(f for f in extraction.manifest["files"] if f["path"] == target["path"])
        if (
            entry["class"] == "source"
            and entry["language"] in CODE_LANGUAGES
            and any(c["type"] == "ast_match" for c in task["pass"]["checks"])
            and target["source_ref"]["end_byte"] > 0
        ):
            candidates.append(task)
    # A partial AST task has no byte-exact final check; use it so the test
    # measures the semantic pass rule, not the optional file hash.
    for task in candidates:
        if not any(c["type"] == "file_sha256" for c in task["pass"]["checks"]):
            return task
    if candidates:
        return candidates[0]
    raise RuntimeError("no code task with an AST check")


def wrong_character(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    path = target["path"]
    prefix = bytearray(extraction.blobs[path][: target["source_ref"]["end_byte"]])
    names = [s["name"] for s in target.get("symbols", []) if s.get("name")]
    needle = next((n.encode("utf-8") for n in names if n.encode("utf-8") in prefix), None)
    if needle is None:
        needle = b"const"
    index = prefix.find(needle)
    if index < 0:
        index = next((i for i, b in enumerate(prefix) if 65 <= b <= 90 or 97 <= b <= 122), 0)
    prefix[index] = ord("X") if prefix[index] != ord("X") else ord("Y")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, path, bytes(prefix))
        results = run_checks(task, workspace, extraction)
    return {"name": "wrong character", "rejected": not all(r["ok"] for r in results),
            "path": path, "checks": results}


def swapped_order(plan: dict, extraction: Extraction) -> dict:
    broken = copy.deepcopy(plan)
    by_id = {t["id"]: t for t in broken["tasks"]}
    dependent = next((t for t in broken["tasks"] if t["depends_on"]), broken["tasks"][2])
    dependency = by_id[dependent["depends_on"][0]]
    dependent["order"], dependency["order"] = dependency["order"], dependent["order"]
    issues = validate_plan(broken, extraction)
    return {"name": "swapped task order",
            "rejected": any(i.code == "E_ORDER" for i in issues),
            "codes": sorted({i.code for i in issues})}


def missing_chunk(plan: dict, extraction: Extraction) -> dict:
    broken = copy.deepcopy(plan)
    split_paths = {}
    for task in broken["tasks"]:
        target = task["target"]["files"][0]
        split_paths.setdefault(target["path"], []).append(task)
    victim = next(
        (t for t in broken["tasks"] if t["kind"] == "chunk" and len(split_paths[t["target"]["files"][0]["path"]]) > 1),
        broken["tasks"][0],
    )
    broken["tasks"] = [t for t in broken["tasks"] if t["id"] != victim["id"]]
    for index, task in enumerate(broken["tasks"], start=1):
        task["order"] = index
    issues = validate_plan(broken, extraction)
    return {"name": "missing chunk", "rejected": any(i.code == "E_GAP" for i in issues),
            "path": victim["target"]["files"][0]["path"],
            "codes": sorted({i.code for i in issues})}


def whitespace_only(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    expected = extraction.blobs[target["path"]][: target["source_ref"]["end_byte"]]
    changed = expected.replace(b"\n", b"\r\n")
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, target["path"], changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "CRLF/whitespace-only", "accepted_by_design": all(r["ok"] for r in results),
            "path": target["path"], "checks": results}


def comment_only(plan: dict, extraction: Extraction) -> dict:
    task = _code_task(plan, extraction)
    target = task["target"]["files"][0]
    expected = extraction.blobs[target["path"]][: target["source_ref"]["end_byte"]]
    changed = expected + b"\n// a comment the learner added\n"
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        _write(workspace, target["path"], changed)
        results = run_checks(task, workspace, extraction)
    return {"name": "comment-only", "accepted_by_design": all(r["ok"] for r in results),
            "path": target["path"], "checks": results}


def before_dependency(plan: dict, extraction: Extraction) -> dict:
    task = next((t for t in plan["tasks"] if t["depends_on"]), plan["tasks"][1])
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-neg-") as workspace:
        result = simulate(plan, extraction, workspace, start_at_task=task["id"])
    return {"name": "task before dependency", "rejected": not result["ok"],
            "path": task["target"]["files"][0]["path"], "error": result.get("error")}


def _directive_fixture(language: str, path: str, source: bytes) -> tuple[dict, Extraction]:
    manifest = {"files": [{"path": path, "language": language}]}
    extraction = Extraction(manifest=manifest, authorable=[path], blobs={path: source})
    task = {
        "id": "t_directive",
        "target": {"files": [{"path": path, "source_ref": {"end_byte": len(source)}}]},
        "pass": {
            "tier": "task",
            "checks": [
                {"type": "ast_match", "path": path, "mode": "ast",
                 "expected": "prefix", "prefix_sha256": ""},
                {"type": "directive_match", "path": path,
                 "expected": parsers.directives(language, source)},
            ],
        },
    }
    return task, extraction


def _run_directive_case(language: str, source: bytes, changed: bytes, accepted: bool) -> bool:
    task, extraction = _directive_fixture(language, "fixture.py" if language == parsers.PYTHON else "fixture.js", source)
    path = task["target"]["files"][0]["path"]
    with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="aicore-dir-") as workspace:
        _write(workspace, path, changed)
        results = run_checks(task, workspace, extraction)
    return all(result["ok"] for result in results) if accepted else not all(result["ok"] for result in results)


def _directive_synthetic_negatives() -> list[dict]:
    py = (
        b"#!/usr/bin/env python3\n"
        b"# type: ignore[x]\n"
        b"# noqa: E501\n"
        b"# an ordinary comment\n"
        b"def f():\n"
        b"    return 1\n"
    )
    js = (
        b"// an ordinary comment\n"
        b"// @ts-ignore\n"
        b"/* eslint-disable */\n"
        b"const x = 1;\n"
    )
    cases = [
        ("directive: remove python # noqa", parsers.PYTHON, py,
         py.replace(b"# noqa: E501\n", b""), False),
        ("directive: alter python # type", parsers.PYTHON, py,
         py.replace(b"ignore[x]", b"ignore[y]"), False),
        ("directive: add python # noqa", parsers.PYTHON, py,
         py.replace(b"def f():", b"# noqa\ndef f():"), False),
        ("directive: move python # noqa", parsers.PYTHON, py,
         py.replace(b"# noqa: E501\n", b"") + b"# noqa: E501\n", False),
        ("directive: remove python shebang", parsers.PYTHON, py,
         py.replace(b"#!/usr/bin/env python3\n", b"", 1), False),
        ("directive: remove ordinary python comment", parsers.PYTHON, py,
         py.replace(b"# an ordinary comment\n", b""), True),
        ("directive: change ordinary python comment", parsers.PYTHON, py,
         py.replace(b"an ordinary comment", b"different prose"), True),
        ("directive: remove js // @ts-ignore", parsers.JAVASCRIPT, js,
         js.replace(b"// @ts-ignore\n", b""), False),
        ("directive: alter js /* eslint-disable */", parsers.JAVASCRIPT, js,
         js.replace(b"/* eslint-disable */", b"/* eslint-disable-next-line */"), False),
        ("directive: add js // @ts-ignore", parsers.JAVASCRIPT, js,
         js.replace(b"const x = 1;", b"// @ts-ignore\nconst x = 1;"), False),
        ("directive: move js // @ts-ignore", parsers.JAVASCRIPT, js,
         js.replace(b"// @ts-ignore\n", b"") + b"// @ts-ignore\n", False),
        ("directive: change ordinary js comment", parsers.JAVASCRIPT, js,
         js.replace(b"an ordinary comment", b"different prose"), True),
        ("directive: change inline ordinary python comment", parsers.PYTHON,
         b"# noqa\nx = 1  # ordinary\n", b"# noqa\nx = 1  # changed prose\n", True),
        ("directive: change inline ordinary js comment", parsers.JAVASCRIPT,
         b"// @ts-ignore\nconst x = 1; // ordinary\n",
         b"// @ts-ignore\nconst x = 1; // changed prose\n", True),
        ("directive: trailing comma on anchored python line", parsers.PYTHON,
         b"# noqa\ndef add(left, right):\n    return left + right\n",
         b"# noqa\ndef add(left, right,):\n    return left + right\n", True),
        ("directive: trailing comma on anchored js line", parsers.JAVASCRIPT,
         b"// @ts-check\n(function (kit) {\n})();\n",
         b"// @ts-check\n(function (kit,) {\n})();\n", True),
        ("directive: move python directive between identical lines", parsers.PYTHON,
         b"# noqa\nx += 1\nx += 1\n",
         b"x += 1\n# noqa\nx += 1\n", False),
        ("directive: move js directive between identical lines", parsers.JAVASCRIPT,
         b"// @ts-ignore\nx += 1;\nx += 1;\n",
         b"x += 1;\n// @ts-ignore\nx += 1;\n", False),
    ]
    results = []
    for name, language, source, changed, accepted in cases:
        ok = _run_directive_case(language, source, changed, accepted)
        if accepted:
            results.append({"name": name, "accepted_by_design": ok})
        else:
            results.append({"name": name, "rejected": ok})
    return results


def _real_directive_negatives(plan: dict, extraction: Extraction) -> list[dict]:
    candidates = []
    seen_languages: set[str] = set()
    for task in plan["tasks"]:
        for check in task["pass"]["checks"]:
            if check.get("type") != "directive_match" or not check.get("expected"):
                continue
            path = check["path"]
            entry = next(f for f in extraction.manifest["files"] if f["path"] == path)
            language = entry["language"]
            if language in seen_languages:
                continue
            seen_languages.add(language)
            candidates.append((task, check, language))
    results = []
    for task, check, language in candidates:
        path = check["path"]
        target = next(tf for tf in task["target"]["files"] if tf["path"] == path)
        source = extraction.blobs[path][: target["source_ref"]["end_byte"]]
        first = check["expected"][0]
        text = first["text"].encode("utf-8")
        cases = []
        if text in source:
            cases.append(("directive: remove real " + language, source.replace(text, b"", 1), False))
            altered = text[:-2] + b" X */" if text.endswith(b"*/") else text + b" X"
            cases.append(("directive: alter real " + language, source.replace(text, altered, 1), False))
        extra = b"# noqa\n" if language == parsers.PYTHON else b"// @ts-ignore\n"
        cases.append(("directive: add real " + language, extra + source, False))
        for name, changed, accepted in cases:
            ok = _run_directive_case(language, source, changed, accepted)
            results.append({"name": name, "rejected": True if ok and not accepted else False,
                            "path": path})
    return results


def _directive_plan_check(plan: dict, extraction: Extraction) -> list[dict]:
    checked = 0
    bad = []
    for task in plan["tasks"]:
        for check in task["pass"]["checks"]:
            if check.get("type") != "directive_match":
                continue
            path = check["path"]
            entry = next(f for f in extraction.manifest["files"] if f["path"] == path)
            target = next(tf for tf in task["target"]["files"] if tf["path"] == path)
            expected = parsers.directives(
                entry["language"],
                extraction.blobs[path][: target["source_ref"]["end_byte"]],
            )
            if parsers.directive_signature(expected) != parsers.directive_signature(check.get("expected", [])):
                bad.append(path)
            checked += 1
    if not checked:
        return []
    return [{"name": f"plan: {checked} directive_match task(s)", "accepted_by_design": not bad,
             "paths": sorted(set(bad))}]


def directive_negatives(plan: dict, extraction: Extraction) -> list[dict]:
    """Synthetic cases, plan-check consistency, and real directive mutations."""
    return (_directive_synthetic_negatives()
            + _directive_plan_check(plan, extraction)
            + _real_directive_negatives(plan, extraction))


def ast_canonical_negatives() -> list[dict]:
    """Regression checks for JS/TS string escapes and comment-only blocks."""
    cases = [
        ("ast: changed js string escape", parsers.TYPESCRIPT,
         b'const s = "\\n- ";\n', b'const s = "\\Q- ";\n', False),
        ("ast: quote swap with escaped quote", parsers.TYPESCRIPT,
         b"const s = 'a\"b';\n", b'const s = "a\\"b";\n', True),
        ("ast: remove comment in empty catch block", parsers.TYPESCRIPT,
         b"try { work(); } catch { /* note */ }\n",
         b"try { work(); } catch { }\n", True),
        ("ast: comment inside parenthesized expression", parsers.TYPESCRIPT,
         b"const x = (/* note */ a);\n", b"const x = a;\n", True),
    ]
    results = []
    for name, language, source, changed, accepted in cases:
        matched = parsers.ast_equal(language, changed, source)
        ok = matched if accepted else not matched
        if accepted:
            results.append({"name": name, "accepted_by_design": ok})
        else:
            results.append({"name": name, "rejected": ok})
    return results


def all_negatives(plan: dict, extraction: Extraction) -> list[dict]:
    return [
        wrong_character(plan, extraction),
        swapped_order(plan, extraction),
        missing_chunk(plan, extraction),
        whitespace_only(plan, extraction),
        comment_only(plan, extraction),
        before_dependency(plan, extraction),
        *ast_canonical_negatives(),
        *directive_negatives(plan, extraction),
    ]
