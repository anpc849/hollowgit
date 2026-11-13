#!/usr/bin/env python3
"""Compare AST+closure and token-stream code matching on every task prefix.

    prototype/.venv-hollowgit-proto/bin/python -I prototype/compare_modes.py

The benchmark is deterministic and writes no files.  It uses the real manifests
and plans for PocketFlow, gitdiagram, codeflow and the four sample repos.
"""

from __future__ import annotations

import ast
import io
import keyword
import os
import re
import shutil
import sys
import tempfile
import time
import tokenize
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from aicore import parsers  # noqa: E402
from aicore.manifest import build_manifest  # noqa: E402
from aicore.plan import build_plan  # noqa: E402
from sample_repo.build_sample import build_variant  # noqa: E402

ROOT = os.path.dirname(HERE)
REPOS = [
    ("pocketflow", os.path.join(ROOT, "repo_reference", "PocketFlow-Tutorial-Codebase-Knowledge")),
    ("gitdiagram", os.path.join(ROOT, "repo_reference", "gitdiagram")),
    ("codeflow", os.path.join(ROOT, "repo_reference", "codeflow")),
]

JS_KEYWORDS = {
    "break", "case", "catch", "class", "const", "continue", "debugger", "default",
    "delete", "do", "else", "export", "extends", "finally", "for", "function",
    "if", "import", "in", "instanceof", "let", "new", "return", "super",
    "switch", "this", "throw", "try", "typeof", "var", "void", "while", "with",
    "yield", "async", "await", "interface", "type", "enum", "implements",
    "public", "private", "protected", "readonly", "declare", "namespace",
}


@dataclass(frozen=True)
class Span:
    kind: str
    start: int
    end: int
    text: bytes


@dataclass
class Mutation:
    name: str
    data: bytes
    equivalent: bool
    category: str


def line_offsets(data: bytes) -> list[int]:
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)
    return starts


def char_to_byte(data: bytes, row: int, col: int, starts: list[int]) -> int:
    if row < 1 or row > len(starts):
        return len(data)
    start = starts[row - 1]
    line_end = data.find(b"\n", start)
    if line_end < 0:
        line_end = len(data)
    line = data[start:line_end]
    return start + len(line[:col].decode("utf-8", "replace").encode("utf-8"))


def token_spans(language: str, data: bytes) -> list[Span]:
    if language == parsers.PYTHON:
        text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        starts = line_offsets(data)
        spans: list[Span] = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type in {tokenize.NAME, tokenize.NUMBER, tokenize.STRING, tokenize.OP}:
                    start = char_to_byte(data, tok.start[0], tok.start[1], starts)
                    end = char_to_byte(data, tok.end[0], tok.end[1], starts)
                    spans.append(Span(str(tok.type), start, end, data[start:end]))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return spans
    try:
        result = parsers.tree(language, data)
    except ValueError:
        return []
    spans = []

    def walk(node):
        if not node.children:
            if node.end_byte > node.start_byte:
                spans.append(Span(node.type, node.start_byte, node.end_byte,
                                  data[node.start_byte:node.end_byte]))
            return
        if node.type in {"string", "template_string"}:
            spans.append(Span(node.type, node.start_byte, node.end_byte,
                              data[node.start_byte:node.end_byte]))
            return
        for child in node.children:
            walk(child)

    walk(result.root_node)
    return spans


def _identifier(spans: list[Span], language: str) -> Span | None:
    for span in spans:
        text = span.text.decode("utf-8", "replace")
        if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", text):
            continue
        if language == parsers.PYTHON and keyword.iskeyword(text):
            continue
        if language != parsers.PYTHON and text in JS_KEYWORDS:
            continue
        return span
    return None


def _number(spans: list[Span], language: str) -> Span | None:
    # Python's token type is a number; tree-sitter leaves use number/number_literal.
    for span in spans:
        if language == parsers.PYTHON:
            if span.kind == "2":  # tokenize.NUMBER
                return span
        elif span.kind in {"number", "number_literal", "integer", "float", "integer_value", "float_value"}:
            return span
    return None


def _string(spans: list[Span], language: str) -> Span | None:
    for span in spans:
        if language == parsers.PYTHON:
            if span.kind == "3":  # tokenize.STRING
                return span
        elif span.kind in {"string", "template_string", "string_value"}:
            return span
    return None


def _statement_spans(language: str, data: bytes) -> list[Span]:
    if language == parsers.PYTHON:
        text = data.decode("utf-8", "replace")
        try:
            module = ast.parse(text)
        except (SyntaxError, UnicodeDecodeError):
            return []
        starts = line_offsets(data)
        out = []
        for node in module.body:
            if not hasattr(node, "lineno") or not hasattr(node, "end_lineno"):
                continue
            start = char_to_byte(data, node.lineno, node.col_offset, starts)
            end = char_to_byte(data, node.end_lineno, node.end_col_offset, starts)
            out.append(Span(type(node).__name__, start, end, data[start:end]))
        return out
    try:
        result = parsers.tree(language, data)
    except ValueError:
        return []
    out = []
    for child in result.root_node.named_children:
        if child.type in {"comment", "line_comment", "block_comment"}:
            continue
        if child.end_byte > child.start_byte:
            out.append(Span(child.type, child.start_byte, child.end_byte,
                            data[child.start_byte:child.end_byte]))
    return out


def _parse_equal(language: str, actual: bytes, expected: bytes) -> bool:
    return parsers.ast_equal(
        language, actual, expected,
        allow_container_closure=language in {
            parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx",
        },
    )


def _replace(data: bytes, span: Span, replacement: bytes) -> bytes:
    return data[:span.start] + replacement + data[span.end:]


def mutations(language: str, expected: bytes) -> list[Mutation]:
    spans = token_spans(language, expected)
    out: list[Mutation] = []

    def add(name: str, category: str, data: bytes, equivalent: bool):
        if data == expected:
            return
        # Confirm the intended class with the structural oracle.  Equivalent
        # mutations must be structurally equal; non-equivalent ones must differ.
        if _parse_equal(language, data, expected) != equivalent:
            return
        out.append(Mutation(name, data, equivalent, category))

    ident = _identifier(spans, language)
    if ident is not None:
        text = bytearray(expected)
        index = ident.start + len(ident.text) - len(ident.text.lstrip())
        if 0 <= index < len(text):
            text[index] = ord("X") if text[index] != ord("X") else ord("Y")
            add("wrong character", "wrong_character", bytes(text), False)
        if ident.end < len(expected):
            add("delete token", "delete_token",
                expected[:ident.start] + expected[ident.end:], False)
        add("insert token", "insert_token",
            expected[:ident.end] + b" zzz " + expected[ident.end:], False)
        replacement = b"renamedToken"
        add("rename identifier", "rename_identifier",
            _replace(expected, ident, replacement), False)

    string = _string(spans, language)
    if string is not None:
        add("change string value", "string_value",
            _replace(expected, string, b'"changedString"'), False)
        raw = string.text
        if language == parsers.PYTHON:
            if raw[:1] in (b'"', b"'") and raw[-1:] == raw[:1]:
                quote = b"'" if raw[:1] == b'"' else b'"'
                add("quote style", "quote_style",
                    _replace(expected, string, quote + raw[1:-1] + quote), True)
        else:
            stripped = raw.strip()
            if stripped[:1] in (b'"', b"'") and stripped[-1:] == stripped[:1]:
                quote = b"'" if stripped[:1] == b'"' else b'"'
                add("quote style", "quote_style",
                    _replace(expected, string, quote + stripped[1:-1] + quote), True)

    number = _number(spans, language)
    if number is not None:
        add("change number", "number_value", _replace(expected, number, b"999"), False)

    # Whitespace-only: insert a space in an inter-token gap, never inside a
    # string/comment.  This keeps string values and indentation semantics intact.
    for left, right in zip(spans, spans[1:]):
        gap = expected[left.end:right.start]
        if b"\n" not in gap and b"\r" not in gap:
            candidate = expected[:left.end] + b" " + expected[left.end:]
            add("whitespace only", "whitespace", candidate, True)
            break
    add("CRLF only", "crlf", expected.replace(b"\n", b"\r\n"), True)
    comment = {
        parsers.PYTHON: b"# mutation comment\n",
        parsers.CSS: b"/* mutation comment */\n",
    }.get(language, b"// mutation comment\n")
    add("comment only", "comment", comment + expected, True)

    # Semicolon: appending one is valid for statement-like fragments; oracle decides.
    if language == parsers.PYTHON:
        lines = expected.split(b"\n")
        for index, line in enumerate(lines):
            if line.strip() and not line.lstrip().startswith((b"#", b"def ", b"class ")):
                candidate = b"\n".join(lines[:index] + [line + b";"] + lines[index + 1:])
                add("semicolon", "semicolon", candidate, True)
                break
    else:
        add("semicolon", "semicolon", expected + b";", True)

    # Trailing comma: insert before a closing-delimiter token, never inside a
    # string or comment; the oracle confirms the result is equivalent.
    for span in spans:
        if span.text not in (b")", b"]", b"}"):
            continue
        before = expected[:span.start].rstrip()
        if not before or before[-1:] == b",":
            continue
        add("trailing comma", "trailing_comma",
            expected[:span.start] + b"," + expected[span.start:], True)
        break

    # Swap two adjacent statements when the structural oracle confirms a change.
    statements = _statement_spans(language, expected)
    for left, right in zip(statements, statements[1:]):
        if left.start < right.start <= left.end:
            continue
        swapped = (expected[:left.start] + expected[right.start:right.end]
                   + expected[left.end:right.start] + expected[left.start:left.end]
                   + expected[right.end:])
        add("swap statements", "swap_statements", swapped, False)
        break

    return out


def directive_checks() -> list[str]:
    """Fixed checks for the directive-comment rule, independent of the corpus."""
    cases = [
        (parsers.PYTHON, b"# ordinary\nx = 1\n", b"# changed prose\nx = 1\n", True),
        (parsers.PYTHON, b"# type: ignore\nx = 1\n", b"# type: ignore[attr]\nx = 1\n", False),
        (parsers.PYTHON, b"# noqa\nx = 1\n", b"# noqa: E501\nx = 1\n", False),
        (parsers.JAVASCRIPT, b"// prose about eslint-plugin\nconst x = 1;\n",
         b"// changed prose\nconst x = 1;\n", True),
        (parsers.JAVASCRIPT, b"// @ts-ignore\nconst x = 1;\n",
         b"// @ts-expect-error\nconst x = 1;\n", False),
        (parsers.CSS, b"/* ordinary */\n.a { color: red; }\n",
         b"/* changed prose */\n.a { color: red; }\n", True),
    ]
    failures = []
    for language, left, right, should_equal in cases:
        if parsers.token_equal(language, left, right) != should_equal:
            failures.append(f"directive: {language} {left[:24]!r} vs {right[:24]!r}")
    return failures


def run() -> int:
    sample_root = tempfile.mkdtemp(prefix="aicore-compare-", dir=tempfile.gettempdir())
    repos = list(REPOS)
    try:
        for variant in ("good", "notests", "failing", "hanging"):
            repos.append((f"sample-{variant}", build_variant(sample_root, variant)))
    except Exception:
        shutil.rmtree(sample_root, ignore_errors=True)
        raise

    totals = {
        "ast": {"self": 0, "self_fail": 0, "accepted": 0, "rejected": 0,
                "false_accept": 0, "false_reject": 0, "runtime": 0.0},
        "token": {"self": 0, "self_fail": 0, "accepted": 0, "rejected": 0,
                  "false_accept": 0, "false_reject": 0, "runtime": 0.0},
    }
    by_language: dict[str, dict] = {}
    failures: list[str] = []

    try:
        for repo_name, repo_path in repos:
            include_docs = {"README.md"} if repo_name == "pocketflow" else None
            extraction = build_manifest(repo_path, include_docs=include_docs)
            plan = build_plan(extraction, enable_milestones=False)
            print(f"== {repo_name}: {len(plan['tasks'])} tasks", flush=True)
            for task in plan["tasks"]:
                target = task["target"]["files"][0]
                if not any(c.get("type") == "ast_match" for c in task["pass"]["checks"]):
                    continue
                path = target["path"]
                entry = next(f for f in extraction.manifest["files"] if f["path"] == path)
                language = entry["language"]
                expected = extraction.blobs[path][: target["source_ref"]["end_byte"]]
                if not expected:
                    continue
                if language not in {
                    parsers.PYTHON, parsers.JAVASCRIPT, parsers.TYPESCRIPT,
                    parsers.TSX, "jsx", parsers.CSS,
                }:
                    continue
                by_language.setdefault(language, {"tasks": 0, "mutations": 0,
                                                  "ast_false_accept": 0, "ast_false_reject": 0,
                                                  "token_false_accept": 0, "token_false_reject": 0})
                by_language[language]["tasks"] += 1
                cases = [Mutation("self", expected, True, "self")] + mutations(language, expected)
                for case in cases:
                    for mode in ("ast", "token"):
                        started = time.perf_counter()
                        accepted = parsers.compare_code(
                            language, case.data, expected, mode=mode,
                            allow_container_closure=(language in {
                                parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx",
                            }),
                        )
                        totals[mode]["runtime"] += time.perf_counter() - started
                        if case.category == "self":
                            totals[mode]["self"] += 1
                            if not accepted:
                                totals[mode]["self_fail"] += 1
                                failures.append(f"{mode}: self reject {repo_name}:{path}")
                            continue
                        totals[mode]["accepted" if accepted else "rejected"] += 1
                        if case.equivalent and not accepted:
                            totals[mode]["false_reject"] += 1
                            by_language[language][f"{mode}_false_reject"] += 1
                            failures.append(f"{mode}: false reject {case.category} {repo_name}:{path}")
                        if not case.equivalent and accepted:
                            totals[mode]["false_accept"] += 1
                            by_language[language][f"{mode}_false_accept"] += 1
                            failures.append(f"{mode}: false accept {case.category} {repo_name}:{path}")
                        if mode == "ast":
                            by_language[language]["mutations"] += 1
    finally:
        shutil.rmtree(sample_root, ignore_errors=True)

    directive_failures = directive_checks()
    print("\n== Directive checks:", "PASS" if not directive_failures else "FAIL")
    failures.extend(directive_failures)

    print("\n== Mutation summary")
    for mode in ("ast", "token"):
        row = totals[mode]
        print(f"{mode:5} self={row['self']} self_fail={row['self_fail']} "
              f"accepted={row['accepted']} rejected={row['rejected']} "
              f"false_accept={row['false_accept']} false_reject={row['false_reject']} "
              f"runtime={row['runtime']:.2f}s")
    print("\n== By language")
    for language, row in sorted(by_language.items()):
        print(f"{language:11} tasks={row['tasks']:5} mutations={row['mutations']:6} "
              f"ast_fa={row['ast_false_accept']} ast_fr={row['ast_false_reject']} "
              f"token_fa={row['token_false_accept']} token_fr={row['token_false_reject']}")
    if failures:
        print("\nFailures:")
        for item in failures[:40]:
            print(" ", item)
    print("\nRESULT:", "PASS" if not failures and not totals["ast"]["self_fail"] and not totals["token"]["self_fail"] else "FAIL")
    return 0 if not failures and not totals["ast"]["self_fail"] and not totals["token"]["self_fail"] else 1


if __name__ == "__main__":
    raise SystemExit(run())
