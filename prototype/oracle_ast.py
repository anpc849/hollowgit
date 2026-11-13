#!/usr/bin/env python3
"""Independent oracle for AST-mode code matching.

    prototype/.venv-hollowgit-proto/bin/python -I prototype/oracle_ast.py

Unlike ``compare_modes.py``, this benchmark never uses the canonical AST
comparison to decide what a mutation *should* do.  The expected verdict comes
from the mutation constructor: a whitespace-only edit is MUST_ACCEPT because it
cannot change meaning; a one-character edit inside an identifier is MUST_REJECT
because the identifier text changes.  The AST checker is then run on the
mutated bytes and its verdict is compared with the construction label.

Mutations that cannot be classified from their construction go into an
``ambiguous`` bucket.  They are not dropped: they are counted per constructor,
written to ``prototype/out/ambiguous_ast.jsonl`` and summarised in REPORT.md.

AST mode only.  Token mode is deliberately not exercised here.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import io
import json
import keyword
import os
import re
import shutil
import subprocess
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

JS_LANGUAGES = {parsers.JAVASCRIPT, parsers.TYPESCRIPT, parsers.TSX, "jsx"}
ORACLE_LANGUAGES = {parsers.PYTHON} | JS_LANGUAGES
COMMENT_TYPES = {"comment", "html_comment", "line_comment", "block_comment"}

MUST_ACCEPT = "MUST_ACCEPT"
MUST_REJECT = "MUST_REJECT"
AMBIGUOUS = "AMBIGUOUS"

JS_KEYWORDS = {
    "break", "case", "catch", "class", "const", "continue", "debugger", "default",
    "delete", "do", "else", "export", "extends", "finally", "for", "function",
    "if", "import", "in", "instanceof", "let", "new", "return", "super",
    "switch", "this", "throw", "try", "typeof", "var", "void", "while", "with",
    "yield", "async", "await", "interface", "type", "enum", "implements",
    "public", "private", "protected", "readonly", "declare", "namespace",
}

# Keywords that cannot be the callee in ``name(...)`` for the purpose of a
# trailing comma.  Adding a comma to a grouping/control parenthesis can change
# the AST (``(a)`` -> ``(a,)`` is a tuple in Python) or invalidate the code.
PY_NON_CALL = {
    "if", "elif", "while", "for", "with", "return", "yield", "raise", "assert",
    "del", "lambda", "not", "in", "is", "and", "or", "match", "case", "except",
    "from", "import", "global", "nonlocal", "print",
}
JS_NON_CALL = {
    "if", "for", "while", "switch", "catch", "with", "return", "typeof", "void",
    "delete", "new", "in", "instanceof", "do", "else", "throw", "yield", "await",
    "function", "class", "import", "export", "extends", "super",
}

PY_SIMPLE_TYPES = {
    ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Expr, ast.Return, ast.Raise,
    ast.Assert, ast.Delete, ast.Import, ast.ImportFrom, ast.Pass, ast.Break,
    ast.Continue, ast.Global, ast.Nonlocal,
}

JS_SIMPLE_TYPES = {
    "expression_statement", "lexical_declaration", "variable_declaration",
    "return_statement", "throw_statement", "import_statement",
    "type_alias_declaration", "debugger_statement",
}

# ASI-safe removals.  Import/debugger/break/continue statements cannot be
# continued by the next line, so ASI always inserts the semicolon.  The
# expression-like statements can be continued by (, [, `, +, -, * or /.
JS_SEMICOLON_REMOVE_TYPES = {
    "expression_statement", "lexical_declaration", "variable_declaration",
    "return_statement", "throw_statement", "import_statement",
    "debugger_statement", "break_statement", "continue_statement",
}
JS_SEMICOLON_ALWAYS_SAFE = {
    "import_statement", "debugger_statement", "break_statement", "continue_statement",
}


# ---------------------------------------------------------------------------
# Case and result records


@dataclass(frozen=True)
class Span:
    kind: str
    start: int
    end: int
    text: bytes


@dataclass(frozen=True)
class Case:
    repo: str
    path: str
    task_id: str
    language: str
    constructor: str
    expected: str
    why: str
    before: bytes
    after: bytes
    full_file: bool = False


@dataclass
class Result:
    case: Case
    accepted: bool
    ast_ok: bool
    directive_ok: bool


# ---------------------------------------------------------------------------
# Byte and token helpers


def _line_starts(data: bytes) -> list[int]:
    starts = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            starts.append(index + 1)
    return starts


def _char_to_byte(data: bytes, row: int, col: int, starts: list[int]) -> int:
    if row < 1 or row > len(starts):
        return len(data)
    start = starts[row - 1]
    end = data.find(b"\n", start)
    if end < 0:
        end = len(data)
    line = data[start:end]
    return start + len(line[:col].decode("utf-8", "replace").encode("utf-8"))


def _python_spans(data: bytes) -> list[Span]:
    text = data.decode("utf-8", "replace")
    starts = _line_starts(data)
    kinds = {
        tokenize.NAME: "NAME",
        tokenize.NUMBER: "NUMBER",
        tokenize.STRING: "STRING",
        tokenize.OP: "OP",
    }
    spans: list[Span] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type not in kinds:
                continue
            start = _char_to_byte(data, tok.start[0], tok.start[1], starts)
            end = _char_to_byte(data, tok.end[0], tok.end[1], starts)
            if end > start:
                spans.append(Span(kinds[tok.type], start, end, data[start:end]))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return spans


def _safe_tree(language: str, data: bytes):
    try:
        return parsers.tree(language, data)
    except ValueError:
        return None


def _tree_spans(language: str, data: bytes, result=None) -> list[Span]:
    if result is None:
        result = _safe_tree(language, data)
    if result is None:
        return []
    spans: list[Span] = []

    def walk(node):
        if node.type in COMMENT_TYPES:
            return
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


def _token_spans(language: str, data: bytes, result=None) -> list[Span]:
    if language == parsers.PYTHON:
        return _python_spans(data)
    return _tree_spans(language, data, result)


def _statement_spans(language: str, data: bytes, result=None) -> list[Span]:
    if language == parsers.PYTHON:
        text = data.decode("utf-8", "replace")
        try:
            module = ast.parse(text)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            return []
        starts = _line_starts(data)
        out: list[Span] = []
        for node in module.body:
            if not hasattr(node, "lineno") or not hasattr(node, "end_lineno"):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
                first = node.decorator_list[0]
                start = _char_to_byte(data, first.lineno, first.col_offset, starts)
            else:
                start = _char_to_byte(data, node.lineno, node.col_offset, starts)
            end = _char_to_byte(data, node.end_lineno, node.end_col_offset, starts)
            if end > start:
                out.append(Span(type(node).__name__, start, end, data[start:end]))
        return out
    if result is None:
        result = _safe_tree(language, data)
    if result is None:
        return []
    out = []
    for child in result.root_node.named_children:
        if child.type in COMMENT_TYPES or child.has_error:
            continue
        if child.end_byte > child.start_byte:
            out.append(Span(child.type, child.start_byte, child.end_byte,
                            data[child.start_byte:child.end_byte]))
    return out


def _import_spans(language: str, data: bytes, statements: list[Span]) -> list[Span]:
    if language == parsers.PYTHON:
        return [span for span in statements if span.kind in {"Import", "ImportFrom"}]
    return [span for span in statements if span.kind == "import_statement"]


def _comment_spans(language: str, data: bytes, result=None) -> list[Span]:
    if language == parsers.PYTHON:
        text = data.decode("utf-8", "replace")
        starts = _line_starts(data)
        out: list[Span] = []
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type != tokenize.COMMENT:
                    continue
                start = _char_to_byte(data, tok.start[0], tok.start[1], starts)
                end = _char_to_byte(data, tok.end[0], tok.end[1], starts)
                if end > start:
                    out.append(Span("COMMENT", start, end, data[start:end]))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return out
    if result is None:
        result = _safe_tree(language, data)
    if result is None:
        return []
    out = []

    def walk(node):
        if node.type in COMMENT_TYPES:
            if node.end_byte > node.start_byte:
                out.append(Span("COMMENT", node.start_byte, node.end_byte,
                                data[node.start_byte:node.end_byte]))
            return
        for child in node.children:
            walk(child)

    walk(result.root_node)
    return out


def _is_directive(text: bytes, language: str, line: int) -> bool:
    try:
        return parsers._directive_kind(text.decode("utf-8", "replace"), language, line) is not None
    except Exception:
        return False


def _line_of(data: bytes, pos: int) -> tuple[int, int]:
    start = data.rfind(b"\n", 0, pos) + 1
    end = data.find(b"\n", pos)
    if end < 0:
        end = len(data)
    return start, end


def _line_number(data: bytes, pos: int) -> int:
    return data.count(b"\n", 0, pos) + 1


def _line_end_allow_comment(language: str, data: bytes, pos: int) -> bool:
    _, end = _line_of(data, pos)
    rest = data[pos:end].strip()
    if not rest:
        return True
    if language == parsers.PYTHON:
        return rest.startswith(b"#")
    return rest.startswith((b"//", b"/*", b"*"))


def _next_code_line_start(language: str, data: bytes, pos: int) -> int | None:
    """Start byte of the next line that contains code (comments skipped)."""
    end = data.find(b"\n", pos)
    if end < 0:
        return None
    cursor = end + 1
    while cursor < len(data):
        line_end = data.find(b"\n", cursor)
        if line_end < 0:
            line_end = len(data)
        stripped = data[cursor:line_end].strip()
        if not stripped:
            cursor = line_end + 1
            continue
        if language == parsers.PYTHON and stripped.startswith(b"#"):
            cursor = line_end + 1
            continue
        if language != parsers.PYTHON and stripped.startswith((b"//", b"/*", b"*", b"*/")):
            cursor = line_end + 1
            continue
        return cursor + (len(data[cursor:line_end]) - len(data[cursor:line_end].lstrip()))
    return None


def _replace(data: bytes, start: int, end: int, replacement: bytes) -> bytes:
    return data[:start] + replacement + data[end:]


def _identifier_text(text: bytes) -> bool:
    try:
        value = text.decode("ascii")
    except UnicodeDecodeError:
        return False
    return re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", value) is not None


def _is_keyword(language: str, text: bytes) -> bool:
    try:
        value = text.decode("ascii")
    except UnicodeDecodeError:
        return False
    if language == parsers.PYTHON:
        return keyword.iskeyword(value) or value in {"match", "case"}
    return value in JS_KEYWORDS


def _could_end_expression(language: str, text: bytes) -> bool:
    if text in {b")", b"]", b"}"}:
        return True
    if text[:1] in {b"'", b'"', b"`"}:
        return True
    if _identifier_text(text):
        return not _is_keyword(language, text)
    return re.fullmatch(rb"[0-9][0-9A-Za-z_.]*", text) is not None


def _call_like_previous(language: str, text: bytes) -> bool:
    if text in {b")", b"]"}:
        return True
    if not _identifier_text(text):
        return False
    blocked = PY_NON_CALL if language == parsers.PYTHON else JS_NON_CALL
    try:
        value = text.decode("ascii")
    except UnicodeDecodeError:
        return False
    if value in blocked or _is_keyword(language, text):
        return False
    return True


def _bracket_pairs(spans: list[Span]) -> list[tuple[int, int, Span, Span]]:
    pairs = []
    stack: list[tuple[int, Span]] = []
    matches = {b")": b"(", b"]": b"[", b"}": b"{"}
    openers = set(matches.values())
    for index, span in enumerate(spans):
        if span.text in openers:
            stack.append((index, span))
        elif span.text in matches:
            if not stack:
                continue
            open_index, open_span = stack.pop()
            if open_span.text == matches[span.text]:
                pairs.append((open_index, index, open_span, span))
    return pairs


def _tree_bracket_contexts(language: str, data: bytes, result) -> dict[int, str]:
    """Classify bracket closers by their tree-sitter node.

    A generic token-stack match cannot tell an array literal from a TypeScript
    indexed-access type or a tuple type.  The tree can.
    """
    if result is None:
        return {}
    contexts: dict[int, str] = {}
    safe_array = {"array"}
    skip_array = {"array_pattern", "tuple_type", "lookup_type",
                  "indexed_access_type", "type_arguments"}
    safe_paren = {"arguments", "formal_parameters"}
    skip_paren = {"parenthesized_expression", "type_arguments"}
    stack = [result.root_node]
    while stack:
        node = stack.pop()
        if node.type in safe_array:
            contexts[node.end_byte - 1] = "array"
        elif node.type in skip_array:
            contexts[node.end_byte - 1] = "type"
        elif node.type in safe_paren:
            contexts[node.end_byte - 1] = "call"
        elif node.type in skip_paren:
            contexts[node.end_byte - 1] = "paren"
        elif node.type == "subscript_expression":
            contexts[node.end_byte - 1] = "subscript"
        stack.extend(node.children)
    return contexts


# ---------------------------------------------------------------------------
# Construction helpers


def _header_offset(language: str, data: bytes) -> int:
    """Byte offset after a shebang / encoding cookie that must stay first."""
    offset = 0
    lines = data.split(b"\n")
    if language == parsers.PYTHON:
        if lines and lines[0].startswith(b"#!"):
            offset = len(lines[0]) + 1
        if lines and re.search(rb"coding[:=]", lines[0]):
            offset = max(offset, len(lines[0]) + 1)
        if len(lines) > 1 and re.search(rb"coding[:=]", lines[1]):
            offset = max(offset, len(lines[0]) + 1 + len(lines[1]) + 1)
    else:
        if lines and lines[0].startswith(b"#!"):
            offset = len(lines[0]) + 1
    return min(offset, len(data))


def _ordinary_comments(language: str, data: bytes,
                       comments: list[Span] | None = None) -> list[Span]:
    out = []
    for span in comments if comments is not None else _comment_spans(language, data):
        line = _line_number(data, span.start)
        if not _is_directive(span.text, language, line):
            out.append(span)
    return out


def _comment_add(language: str, data: bytes) -> tuple[bytes, str] | None:
    offset = _header_offset(language, data)
    marker = b"# oracle ordinary comment\n" if language == parsers.PYTHON else b"// oracle ordinary comment\n"
    return data[:offset] + marker + data[offset:], "ordinary comment inserted at a legal header boundary"


def _comment_remove(language: str, data: bytes,
                    comments: list[Span] | None = None) -> tuple[bytes, str] | None:
    comments = _ordinary_comments(language, data, comments)
    for span in comments:
        start_line, _ = _line_of(data, span.start)
        _, end_line = _line_of(data, span.end)
        # A comment on its own line can be removed with the line and newline.
        before = data[start_line:span.start]
        after = data[span.end:end_line]
        if not before.strip() and not after.strip():
            remove_end = end_line + 1 if end_line < len(data) and data[end_line:end_line + 1] == b"\n" else end_line
            return data[:start_line] + data[remove_end:], "ordinary comment-only line removed"
        # Inline comments are safe only when they already separate tokens.
        left = data[span.start - 1:span.start] if span.start > 0 else b" "
        right = data[span.end:span.end + 1] if span.end < len(data) else b"\n"
        if span.text.startswith(b"/*") and not (left.isspace() or right.isspace()):
            continue
        return data[:span.start] + data[span.end:], "inline ordinary comment removed"
    return None


def _comment_edit(language: str, data: bytes,
                  comments: list[Span] | None = None) -> tuple[bytes, str] | None:
    for span in _ordinary_comments(language, data, comments):
        text = span.text
        match = re.search(rb"[A-Za-z0-9_]{2,}", text)
        if match is None:
            continue
        run = match.group(0)
        replacement = bytes(
            (ord("x") if byte != ord("x") else ord("y")) for byte in run
        )
        new_text = text[:match.start()] + replacement + text[match.end():]
        line = _line_number(data, span.start)
        if _is_directive(new_text, language, line):
            continue
        return _replace(data, span.start, span.end, new_text), "ordinary comment prose changed"
    return None


def _whitespace_case(language: str, data: bytes, statements: list[Span],
                     spans: list[Span]) -> tuple[bytes, str] | None:
    # A blank line before a later statement is unambiguously whitespace.
    if len(statements) >= 2 and statements[1].start > 0:
        start = statements[1].start
        if data[start - 1:start] == b"\n" or start == 0:
            return data[:start] + b"\n" + data[start:], "blank line inserted at a statement boundary"
    # Otherwise add one space to an existing inter-token gap.  Requiring an
    # existing whitespace character keeps tokenisation identical.
    for left, right in zip(spans, spans[1:]):
        gap = data[left.end:right.start]
        if b"\n" in gap or b"\r" in gap or b" " not in gap and b"\t" not in gap:
            continue
        if left.kind in {"STRING", "string", "template_string"}:
            continue
        if right.kind in {"STRING", "string", "template_string"}:
            continue
        return data[:left.end] + b" " + data[left.end:], "extra space added to an existing gap"
    offset = _header_offset(language, data)
    return data[:offset] + b"\n" + data[offset:], "blank line inserted after the file header"


def _quote_swap_safe(content: bytes, target: bytes) -> bool:
    """True when changing the delimiters keeps the same string value."""
    escaped = False
    for byte in content:
        if escaped:
            escaped = False
            continue
        if byte == ord("\\"):
            escaped = True
            continue
        if byte == target[0]:
            return False
    return not escaped


def _quote_swap(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str] | None:
    for span in spans:
        if language == parsers.PYTHON:
            if span.kind != "STRING":
                continue
            raw = span.text
            if raw[:1] not in {b"'", b'"'} or raw[-1:] != raw[:1]:
                continue
            if len(raw) < 2 or raw.startswith((b'"""', b"'''")):
                continue
            quote = raw[:1]
            target = b'"' if quote == b"'" else b"'"
            content = raw[1:-1]
            if b"\n" in content or not _quote_swap_safe(content, target):
                continue
            return _replace(data, span.start, span.end, target + content + target), "quote style changed without changing the value"
        else:
            if span.kind != "string":
                continue
            raw = span.text.strip()
            if raw[:1] not in {b"'", b'"'} or raw[-1:] != raw[:1]:
                continue
            quote = raw[:1]
            target = b'"' if quote == b"'" else b"'"
            content = raw[1:-1]
            if b"\n" in content or not _quote_swap_safe(content, target):
                continue
            return _replace(data, span.start, span.end, target + content + target), "quote style changed without changing the value"
    return None


def _quote_swap_ambiguous(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str] | None:
    for span in spans:
        if language == parsers.PYTHON and span.kind != "STRING":
            continue
        if language != parsers.PYTHON and span.kind != "string":
            continue
        raw = span.text.strip()
        if raw.startswith((b'"""', b"'''")):
            # Swapping one delimiter of a triple-quoted literal leaves the
            # other two in place and is not a meaningful quote swap.
            continue
        if raw[:1] not in {b"'", b'"'} or raw[-1:] != raw[:1]:
            continue
        quote = raw[:1]
        target = b'"' if quote == b"'" else b"'"
        content = raw[1:-1]
        if b"\n" in content or not _quote_swap_safe(content, target):
            return _replace(data, span.start, span.end, target + content + target), "quote swap crosses an unescaped target quote or a trailing escape; semantics are not obvious by construction"
    return None


def _string_edit(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str] | None:
    for span in spans:
        if language == parsers.PYTHON:
            if span.kind != "STRING":
                continue
            raw = span.text
            # Skip bytes and raw/f strings; changing their content is still a
            # rejection, but keeping this constructor simple makes the reason
            # unambiguous.  Triple quotes are fine.
            if raw[:1] in {b"b", b"B", b"r", b"R", b"f", b"F"}:
                continue
            quote_len = 3 if raw.startswith((b'"""', b"'''")) else 1
            if len(raw) < 2 * quote_len:
                continue
            content_start = span.start + quote_len
            content_end = span.end - quote_len
        else:
            if span.kind != "string":
                continue
            raw = span.text
            if raw[:1] not in {b"'", b'"'} or raw[-1:] != raw[:1]:
                continue
            content_start = span.start + 1
            content_end = span.end - 1
        content = data[content_start:content_end]
        for offset, byte in enumerate(content):
            if 65 <= byte <= 90 or 97 <= byte <= 122:
                replacement = b"Q" if byte != ord("Q") else b"R"
                return (_replace(data, content_start + offset, content_start + offset + 1, replacement),
                        "one character changed inside a string literal")
            if 48 <= byte <= 57:
                replacement = b"7" if byte != ord("7") else b"8"
                return (_replace(data, content_start + offset, content_start + offset + 1, replacement),
                        "one digit changed inside a string literal")
    return None


def _single_char_edit(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str, str] | None:
    """Change one character inside an identifier, number or operator."""
    for span in spans:
        text = span.text
        if language == parsers.PYTHON:
            if span.kind == "NAME" and _identifier_text(text) and not _is_keyword(language, text):
                for offset, byte in enumerate(text):
                    if 97 <= byte <= 122:
                        return (_replace(data, span.start + offset, span.start + offset + 1, b"z" if byte != ord("z") else b"q"),
                                "identifier", "one character changed inside an identifier")
                    if 65 <= byte <= 90:
                        return (_replace(data, span.start + offset, span.start + offset + 1, b"Z" if byte != ord("Z") else b"Q"),
                                "identifier", "one character changed inside an identifier")
            if span.kind == "NUMBER":
                for offset, byte in enumerate(text):
                    if 48 <= byte <= 57:
                        replacement = b"7" if byte != ord("7") else b"8"
                        return (_replace(data, span.start + offset, span.start + offset + 1, replacement),
                                "number", "one digit changed inside a number")
            if span.kind == "OP":
                for offset, byte in enumerate(text):
                    if byte in b"+-*/%&|^!<>=~":
                        replacement = b"+" if byte != ord("+") else b"-"
                        return (_replace(data, span.start + offset, span.start + offset + 1, replacement),
                                "operator", "one character changed inside an operator")
        else:
            text_value = text.decode("utf-8", "replace")
            if span.kind in {"identifier", "property_identifier", "type_identifier",
                             "shorthand_property_identifier", "jsx_identifier"} and _identifier_text(text):
                for offset, byte in enumerate(text):
                    if 97 <= byte <= 122:
                        return (_replace(data, span.start + offset, span.start + offset + 1, b"z" if byte != ord("z") else b"q"),
                                "identifier", "one character changed inside an identifier")
                    if 65 <= byte <= 90:
                        return (_replace(data, span.start + offset, span.start + offset + 1, b"Z" if byte != ord("Z") else b"Q"),
                                "identifier", "one character changed inside an identifier")
            if span.kind in {"number", "number_literal", "integer", "float"}:
                for offset, byte in enumerate(text):
                    if 48 <= byte <= 57:
                        replacement = b"7" if byte != ord("7") else b"8"
                        return (_replace(data, span.start + offset, span.start + offset + 1, replacement),
                                "number", "one digit changed inside a number")
            if len(text) == 1 and text_value in "+-*/%&|^!<>=~":
                replacement = b"+" if text != b"+" else b"-"
                return (_replace(data, span.start, span.end, replacement),
                        "operator", "one character changed inside an operator")
    return None


def _semicolon_add(language: str, data: bytes, statements: list[Span]) -> tuple[bytes, str] | None:
    if language == parsers.PYTHON:
        text = data.decode("utf-8", "replace")
        try:
            module = ast.parse(text)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            return None
        starts = _line_starts(data)
        candidates = []
        for node in ast.walk(module):
            if type(node) not in PY_SIMPLE_TYPES:
                continue
            if not hasattr(node, "end_lineno") or not hasattr(node, "end_col_offset"):
                continue
            end = _char_to_byte(data, node.end_lineno, node.end_col_offset, starts)
            if not _line_end_allow_comment(language, data, end):
                continue
            candidates.append(end)
        if candidates:
            end = min(candidates)
            if data[max(0, end - 1):end] != b";":
                return data[:end] + b";" + data[end:], "terminating semicolon added (AST ignores it)"
        return None
    for span in statements:
        if span.kind not in JS_SIMPLE_TYPES:
            continue
        text = span.text.rstrip()
        if not text or text.endswith((b";", b"{", b"}", b":")):
            continue
        if not _line_end_allow_comment(language, data, span.end):
            continue
        return data[:span.end] + b";" + data[span.end:], "terminating semicolon added (ASI-equivalent)"
    return None


def _semicolon_remove(language: str, data: bytes, statements: list[Span],
                      spans: list[Span]) -> tuple[Case, str] | None:
    """Return an ASI case and its construction note, or None."""
    if language == parsers.PYTHON:
        for span in spans:
            if span.kind != "OP" or span.text != b";":
                continue
            if not _line_end_allow_comment(language, data, span.end):
                continue
            after = data[:span.start] + data[span.end:]
            return Case("", "", "", language, "semicolon_remove", MUST_ACCEPT,
                        "trailing semicolon removed (AST ignores it)", data, after), ""
        return None
    for span in statements:
        if span.kind not in JS_SEMICOLON_REMOVE_TYPES:
            continue
        text = span.text.rstrip()
        if not text.endswith(b";"):
            continue
        if not _line_end_allow_comment(language, data, span.end):
            continue
        semicolon = span.end - 1
        after = data[:semicolon] + data[semicolon + 1:]
        bare = text[:-1].strip()
        if span.kind in JS_SEMICOLON_ALWAYS_SAFE or bare in {
            b"return", b"break", b"continue", b"debugger",
        }:
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "this statement cannot continue on the next line; ASI inserts the semicolon",
                        data, after), ""
        next_start = _next_code_line_start(language, data, span.end)
        if next_start is None:
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "semicolon removed at end of file; ASI inserts it", data, after), ""
        first = data[next_start:next_start + 1]
        two = data[next_start:next_start + 2]
        if two in {b"++", b"--"}:
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "next line starts with ++/--; ASI inserts the semicolon", data, after), ""
        if first == b"<" and language in {parsers.TSX, "jsx"}:
            return Case("", "", "", language, "semicolon_remove_unknown", AMBIGUOUS,
                        "next line starts with '<' in JSX/TSX; it can begin JSX or compare", data, after), ""
        if first in b"([`+-*/%<>=&|^?.,":
            return Case("", "", "", language, "semicolon_remove_changes_meaning", MUST_REJECT,
                        "next line starts with a token that continues the previous expression", data, after), ""
        if first in b"})]":
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "next line closes a block/container; ASI inserts the semicolon", data, after), ""
        if first in b"@":
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "next line starts a decorator; ASI inserts the semicolon", data, after), ""
        if first in b"!~":
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "next line starts a unary expression; ASI inserts the semicolon", data, after), ""
        if first[:1].isalnum() or first in b"_$" or first in b"\"'":
            return Case("", "", "", language, "semicolon_remove_asi_equivalent", MUST_ACCEPT,
                        "next line starts a new statement; ASI inserts the semicolon", data, after), ""
        if first in b"{":
            return Case("", "", "", language, "semicolon_remove_unknown", AMBIGUOUS,
                        "next line starts with '{' (block or object); ASI outcome is not clear by construction", data, after), ""
        return Case("", "", "", language, "semicolon_remove_unknown", AMBIGUOUS,
                    "next line starts with a token whose ASI outcome is not clear by construction", data, after), ""
    return None


@dataclass
class TrailingComma:
    start: int
    kind: str
    why: str


def _trailing_comma_candidate(language: str, data: bytes,
                              spans: list[Span], result=None) -> TrailingComma | None:
    pairs = _bracket_pairs(spans)
    contexts = _tree_bracket_contexts(language, data, result)
    ambiguous: TrailingComma | None = None
    for open_index, close_index, open_span, close_span in pairs:
        if close_index <= open_index + 1:
            continue
        if any(span.text == b"for" for span in spans[open_index + 1:close_index]):
            continue
        before = data[:close_span.start].rstrip()
        if before.endswith(b","):
            continue
        previous = spans[open_index - 1] if open_index > 0 else None
        context = contexts.get(close_span.start)
        if close_span.text == b"]":
            if context is not None:
                if context != "array":
                    continue
                return TrailingComma(close_span.start, "safe", "trailing comma added to an array literal")
            if language != parsers.PYTHON:
                # Without a tree context, do not guess for brace languages.
                continue
            if previous is not None and _could_end_expression(language, previous.text):
                continue
            following = spans[close_index + 1] if close_index + 1 < len(spans) else None
            if following is not None and following.text in {b":", b"?"}:
                # Computed property key or TypeScript index signature.
                continue
            return TrailingComma(close_span.start, "safe", "trailing comma added to a list literal")
        if close_span.text == b")":
            if context is not None:
                if context != "call":
                    continue
                return TrailingComma(close_span.start, "safe", "trailing comma added to a call/parameter list")
            if previous is None or not _call_like_previous(language, previous.text):
                continue
            return TrailingComma(close_span.start, "safe", "trailing comma added to a call/parameter list")
        if close_span.text == b"}" and ambiguous is None:
            ambiguous = TrailingComma(close_span.start, "ambiguous",
                                      "trailing comma before '}' could be an object literal or a block")
    return ambiguous


def _rename_one_place(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str] | None:
    counts: dict[bytes, int] = {}
    for span in spans:
        if span.kind in {"NAME", "identifier", "property_identifier", "type_identifier"} and _identifier_text(span.text):
            if not _is_keyword(language, span.text):
                counts[span.text] = counts.get(span.text, 0) + 1
    for span in spans:
        if span.text not in counts or counts[span.text] < 2:
            continue
        replacement = b"oracleRenamedToken"
        if replacement == span.text or replacement in data:
            replacement = b"oracleRenamedOther"
        if replacement in data:
            continue
        return _replace(data, span.start, span.end, replacement), "one occurrence of a repeated identifier renamed"
    return None


def _truncate_chunk(data: bytes, spans: list[Span]) -> tuple[bytes, str] | None:
    for span in reversed(spans):
        if span.kind in {"NAME", "NUMBER", "STRING", "identifier", "property_identifier",
                         "type_identifier", "number", "number_literal", "integer", "float",
                         "string"}:
            if span.end - span.start < 1:
                continue
            return data[:span.start], "the last code token and everything after it removed"
    return None


def _statement_swap(language: str, data: bytes,
                    statements: list[Span], imports: set[int]) -> tuple[bytes, str] | None:
    candidates = [(index, span) for index, span in enumerate(statements) if index not in imports]
    for (left_index, left), (right_index, right) in zip(candidates, candidates[1:]):
        if right_index != left_index + 1:
            continue
        if left.text == right.text:
            continue
        after = (data[:left.start] + data[right.start:right.end]
                 + data[left.end:right.start] + data[left.start:left.end]
                 + data[right.end:])
        return after, "two adjacent statements swapped"
    return None


def _statement_delete(language: str, data: bytes,
                      statements: list[Span], imports: set[int]) -> tuple[bytes, str] | None:
    for index, span in enumerate(statements):
        if index in imports:
            continue
        if language == parsers.PYTHON and span.kind in {"FunctionDef", "AsyncFunctionDef", "ClassDef"}:
            continue
        return data[:span.start] + data[span.end:], "one top-level statement deleted"
    return None


def _statement_duplicate(language: str, data: bytes,
                         statements: list[Span], imports: set[int]) -> tuple[bytes, str] | None:
    for index, span in enumerate(statements):
        if index in imports:
            continue
        if language == parsers.PYTHON and span.kind == "Return":
            continue
        after = data[:span.end] + b"\n" + data[span.start:span.end] + data[span.end:]
        return after, "one top-level statement duplicated"
    return None


def _import_reorder(language: str, data: bytes, imports: list[Span]) -> tuple[bytes, str] | None:
    for left, right in zip(imports, imports[1:]):
        if left.text == right.text:
            continue
        after = (data[:left.start] + data[right.start:right.end]
                 + data[left.end:right.start] + data[left.start:left.end]
                 + data[right.end:])
        return after, "two import statements swapped"
    return None


def _directive_cases(language: str, data: bytes,
                     items: list[dict] | None = None) -> list[tuple[bytes, str, str]]:
    if items is None:
        items = parsers.directives(language, data)
    if not items:
        return []
    item = items[0]
    text = item["text"].encode("utf-8")
    index = data.find(text)
    if index < 0:
        return []
    out: list[tuple[bytes, str, str]] = []
    removed = data[:index] + data[index + len(text):]
    out.append((removed, "directive_remove", "a directive comment was removed"))
    if text.startswith(b"/*"):
        closing = data.rfind(b"*/", index, index + len(text))
        if closing >= 0:
            altered = data[:closing] + b" X " + data[closing:]
        else:
            altered = data[:index] + text + b" X" + data[index + len(text):]
    else:
        altered = data[:index] + text + b" X" + data[index + len(text):]
    out.append((altered, "directive_alter", "a directive comment's text was changed"))
    return out


def _ambiguous_newline(language: str, data: bytes, spans: list[Span]) -> tuple[bytes, str, str] | None:
    boundaries = [match.start() for match in re.finditer(b"\n", data)]
    covered = [(span.start, span.end) for span in spans if span.kind in {"STRING", "string", "template_string"}]
    for boundary in boundaries:
        if any(start < boundary < end for start, end in covered):
            continue
        line_start, _ = _line_of(data, boundary)
        next_start = boundary + 1
        if next_start >= len(data):
            continue
        next_end = data.find(b"\n", next_start)
        if next_end < 0:
            next_end = len(data)
        left_text = data[line_start:boundary].strip()
        right_text = data[next_start:next_end].strip()
        if not left_text or not right_text:
            continue
        if left_text.startswith((b"#", b"//", b"/*", b"*")):
            continue
        if right_text.startswith((b"#", b"//", b"/*", b"*")):
            continue
        joined = data[:boundary] + b" " + data[next_start:]
        return joined, "newline_removal", "two code lines joined; the parse may or may not stay identical"
    return None


# ---------------------------------------------------------------------------
# Mutation generation


def _make_case(repo: str, path: str, task_id: str, language: str,
               constructor: str, expected: str, why: str,
               before: bytes, after: bytes, full_file: bool) -> Case | None:
    if after == before:
        return None
    return Case(repo, path, task_id, language, constructor, expected, why,
                before, after, full_file)


def _generate(repo: str, path: str, task_id: str, language: str,
              data: bytes, full_file: bool) -> list[Case]:
    tree_result = None if language == parsers.PYTHON else _safe_tree(language, data)
    spans = _token_spans(language, data, tree_result)
    statements = _statement_spans(language, data, tree_result)
    comments = _comment_spans(language, data, tree_result)
    directives: list[dict] = []
    if any(_is_directive(span.text, language, _line_number(data, span.start))
           for span in comments):
        directives = parsers.directives(language, data)
    imports = _import_spans(language, data, statements)
    import_indexes = {statements.index(span) for span in imports if span in statements}
    cases: list[Case] = []

    def add(constructor: str, expected: str, why: str, after: bytes | None):
        if after is None:
            return
        case = _make_case(repo, path, task_id, language, constructor, expected,
                          why, data, after, full_file)
        if case is not None:
            cases.append(case)

    # MUST_ACCEPT -----------------------------------------------------------
    whitespace = _whitespace_case(language, data, statements, spans)
    if whitespace:
        add("whitespace_only", MUST_ACCEPT, whitespace[1], whitespace[0])
    comment = _comment_add(language, data)
    if comment:
        add("comment_add", MUST_ACCEPT, comment[1], comment[0])
    comment = _comment_remove(language, data, comments)
    if comment:
        add("comment_remove", MUST_ACCEPT, comment[1], comment[0])
    comment = _comment_edit(language, data, comments)
    if comment:
        add("comment_edit", MUST_ACCEPT, comment[1], comment[0])
    quote = _quote_swap(language, data, spans)
    if quote:
        add("quote_style_swap", MUST_ACCEPT, quote[1], quote[0])
    if not data.count(b"\r"):
        add("crlf", MUST_ACCEPT, "line endings changed from LF to CRLF",
            data.replace(b"\n", b"\r\n"))
    semicolon = _semicolon_add(language, data, statements)
    if semicolon:
        add("semicolon_add", MUST_ACCEPT, semicolon[1], semicolon[0])
    semicolon = _semicolon_remove(language, data, statements, spans)
    if semicolon:
        case, _ = semicolon
        add(case.constructor, case.expected, case.why, case.after)
    comma = _trailing_comma_candidate(language, data, spans, tree_result)
    if comma and comma.kind == "safe":
        add("trailing_comma", MUST_ACCEPT, comma.why,
            data[:comma.start] + b"," + data[comma.start:])

    # MUST_REJECT -----------------------------------------------------------
    edit = _single_char_edit(language, data, spans)
    if edit:
        add(f"single_char_edit_{edit[1]}", MUST_REJECT, edit[2], edit[0])
    string = _string_edit(language, data, spans)
    if string:
        add("string_edit", MUST_REJECT, string[1], string[0])
    if len(statements) >= 2:
        swap = _statement_swap(language, data, statements, import_indexes)
        if swap:
            add("statement_swap", MUST_REJECT, swap[1], swap[0])
    delete = _statement_delete(language, data, statements, import_indexes)
    if delete:
        add("statement_delete", MUST_REJECT, delete[1], delete[0])
    duplicate = _statement_duplicate(language, data, statements, import_indexes)
    if duplicate:
        add("statement_duplicate", MUST_REJECT, duplicate[1], duplicate[0])
    truncate = _truncate_chunk(data, spans)
    if truncate:
        add("truncate_chunk", MUST_REJECT, truncate[1], truncate[0])
    rename = _rename_one_place(language, data, spans)
    if rename:
        add("rename_one_place", MUST_REJECT, rename[1], rename[0])
    reorder = _import_reorder(language, data, imports)
    if reorder:
        add("import_reorder", MUST_REJECT, reorder[1], reorder[0])
    for altered, constructor, why in _directive_cases(language, data, directives):
        add(constructor, MUST_REJECT, why, altered)

    # AMBIGUOUS -------------------------------------------------------------
    if comma and comma.kind == "ambiguous":
        add("ambiguous_trailing_comma", AMBIGUOUS, comma.why,
            data[:comma.start] + b"," + data[comma.start:])
    quote = _quote_swap_ambiguous(language, data, spans)
    if quote:
        add("ambiguous_quote_swap", AMBIGUOUS, quote[1], quote[0])
    newline = _ambiguous_newline(language, data, spans)
    if newline:
        add(newline[1], AMBIGUOUS, newline[2], newline[0])
    return cases


# ---------------------------------------------------------------------------
# Checker evaluation


def _checker_verdict(language: str, before: bytes, after: bytes,
                     task: dict | None, path: str,
                     expected_canonical=None,
                     expected_directives: list[dict] | None = None,
                     expected_python_dump: str | None = None) -> tuple[bool, bool, bool]:
    ast_ok = True
    directive_ok = True
    if task is None:
        ast_ok = parsers.compare_code(
            language, after, before, mode="ast",
            allow_container_closure=language in JS_LANGUAGES,
        )
        return ast_ok, directive_ok, ast_ok
    ast_checks = [c for c in task["pass"]["checks"]
                  if c.get("type") == "ast_match" and c.get("path") == path]
    if not ast_checks:
        ast_ok = False
    for check in ast_checks:
        if check.get("mode", "ast") != "ast":
            ast_ok = False
            break
        if language == parsers.PYTHON:
            if expected_python_dump is None:
                ast_ok = False
                break
            if parsers.python_ast_dump(after) != expected_python_dump:
                ast_ok = False
                break
        else:
            if expected_canonical is None:
                ast_ok = False
                break
            actual = parsers.canonical_ast(
                language, after, allow_container_closure=True,
            )
            if actual is None or actual != expected_canonical:
                ast_ok = False
                break
    for check in task["pass"]["checks"]:
        if check.get("type") != "directive_match" or check.get("path") != path:
            continue
        expected = parsers.directive_signature(
            expected_directives if expected_directives is not None
            else (check.get("expected") or [])
        )
        actual = parsers.directive_signature(parsers.directives(language, after))
        if actual != expected:
            directive_ok = False
            break
    return ast_ok, directive_ok, ast_ok and directive_ok


# ---------------------------------------------------------------------------
# Synthetic ASI suite


def _asi_cases() -> list[Case]:
    js = parsers.JAVASCRIPT
    ts = parsers.TYPESCRIPT
    raw = [
        ("asi_semicolon_equiv_next_declaration", js, MUST_ACCEPT,
         b"let a = 1;\nlet b = 2;\n",
         b"let a = 1\nlet b = 2;\n",
         "next line starts a declaration, so ASI inserts the semicolon"),
        ("asi_semicolon_equiv_eof", js, MUST_ACCEPT,
         b"const value = 42;\n",
         b"const value = 42\n",
         "end of file, so ASI inserts the semicolon"),
        ("asi_semicolon_equiv_before_brace", js, MUST_ACCEPT,
         b"function f() {\n  return 1;\n}\n",
         b"function f() {\n  return 1\n}\n",
         "closing brace, so ASI inserts the semicolon"),
        ("asi_semicolon_equiv_before_plusplus", js, MUST_ACCEPT,
         b"let x = 1;\n++x;\n",
         b"let x = 1\n++x;\n",
         "a line starting with ++ cannot continue the initializer; ASI inserts the semicolon"),
        ("asi_semicolon_paren_continuation", js, MUST_REJECT,
         b"const value = 1;\n(function () { return value; })();\n",
         b"const value = 1\n(function () { return value; })();\n",
         "a line starting with '(' continues the previous expression"),
        ("asi_semicolon_bracket_continuation", js, MUST_REJECT,
         b"const value = 1;\n[1, 2].forEach(() => {});\n",
         b"const value = 1\n[1, 2].forEach(() => {});\n",
         "a line starting with '[' becomes a member access on the previous expression"),
        ("asi_semicolon_template_continuation", js, MUST_REJECT,
         b"const value = 1;\n`tag`;\n",
         b"const value = 1\n`tag`;\n",
         "a line starting with a template literal becomes a tagged template"),
        ("asi_semicolon_plus_continuation", js, MUST_REJECT,
         b"let total = 1;\n+2;\n",
         b"let total = 1\n+2;\n",
         "a line starting with '+' continues the previous expression"),
        ("asi_return_newline_removed", js, MUST_REJECT,
         b"function f() {\n  return;\n  1;\n}\n",
         b"function f() {\n  return 1;\n}\n",
         "joining 'return;' with the next line changes the returned value"),
        ("asi_plusplus_newline_removed", js, MUST_REJECT,
         b"let x = 1;\nlet y = 2;\nx\n++y;\n",
         b"let x = 1;\nlet y = 2;\nx++y;\n",
         "joining 'x' and '++y' produces an invalid postfix expression"),
        ("asi_minusminus_newline_removed", js, MUST_REJECT,
         b"let x = 1;\nlet y = 2;\nx\n--y;\n",
         b"let x = 1;\nlet y = 2;\nx--y;\n",
         "joining 'x' and '--y' produces an invalid postfix expression"),
        ("asi_typescript_angle_start", ts, AMBIGUOUS,
         b"declare const value: number;\n<number>value;\n",
         b"declare const value: number\n<number>value;\n",
         "a line starting with '<' is a type assertion or a comparison depending on the parse"),
    ]
    out = []
    for constructor, language, expected, before, after, why in raw:
        out.append(Case("synthetic-asi", "<asi>", f"synthetic:{constructor}",
                        language, constructor, expected, why, before, after, True))
    return out


# ---------------------------------------------------------------------------
# Behavioural oracle


POCKETFLOW_HARNESS = r'''
import importlib
import os
import sys
import types


def stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class Node:
    def __init__(self, *args, **kwargs):
        pass

    def __rshift__(self, other):
        return other

    def __rrshift__(self, other):
        return self


class BatchNode(Node):
    pass


class Flow:
    def __init__(self, start=None, *args, **kwargs):
        self.start = start

    def run(self, shared):
        return shared


stub("pocketflow", Node=Node, BatchNode=BatchNode, Flow=Flow)
stub("yaml", safe_load=lambda *a, **k: {}, safe_dump=lambda *a, **k: "",
     load=lambda *a, **k: {}, dump=lambda *a, **k: "")
stub("dotenv", load_dotenv=lambda *a, **k: None)
stub("utils.crawl_github_files", crawl_github_files=lambda *a, **k: {"files": {}})
stub("utils.crawl_local_files", crawl_local_files=lambda *a, **k: {"files": {}})
stub("utils.call_llm", call_llm=lambda *a, **k: "")
stub("google", genai=types.ModuleType("google.genai"))
stub("google.genai")

repo = os.environ["ORACLE_REPO"]
sys.path.insert(0, repo)
module_name = os.environ["ORACLE_MODULE"]
module = importlib.import_module(module_name)

if module_name == "nodes":
    got = module.get_content_for_indices([("a", "A"), ("b", "B")], [0, 1])
    assert got == {"0 # a": "A", "1 # b": "B"}, got
elif module_name == "flow":
    flow = module.create_tutorial_flow()
    assert flow is not None and getattr(flow, "start", None) is not None
elif module_name == "main":
    assert module.DEFAULT_INCLUDE_PATTERNS
else:
    raise AssertionError("unexpected module " + module_name)
'''


def _run_command(command: list[str], cwd: str, timeout: int = 30,
                 env: dict | None = None) -> tuple[bool, str]:
    try:
        proc = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    detail = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, detail[-500:]


def _behavioural_pocketflow(repo_dir: str, path: str, data: bytes) -> tuple[bool, str]:
    copy_dir = tempfile.mkdtemp(prefix="oracle-pf-", dir=tempfile.gettempdir())
    try:
        shutil.copytree(repo_dir, copy_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "logs"))
        target = os.path.join(copy_dir, path)
        os.makedirs(os.path.dirname(target) or copy_dir, exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)
        harness = os.path.join(copy_dir, "_oracle_harness.py")
        with open(harness, "w", encoding="utf-8") as handle:
            handle.write(POCKETFLOW_HARNESS)
        env = dict(os.environ)
        env["ORACLE_REPO"] = copy_dir
        env["ORACLE_MODULE"] = os.path.splitext(os.path.basename(path))[0]
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return _run_command([sys.executable, "-B", "-I", harness], copy_dir, env=env)
    finally:
        shutil.rmtree(copy_dir, ignore_errors=True)


def _behavioural_sample(repo_dir: str, path: str, data: bytes) -> tuple[bool, str]:
    copy_dir = tempfile.mkdtemp(prefix="oracle-sample-", dir=tempfile.gettempdir())
    try:
        shutil.copytree(repo_dir, copy_dir, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__"))
        target = os.path.join(copy_dir, path)
        os.makedirs(os.path.dirname(target) or copy_dir, exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)
        code = (
            "import os, sys, unittest\n"
            "sys.path.insert(0, os.getcwd())\n"
            "suite = unittest.defaultTestLoader.discover('tests')\n"
            "result = unittest.TextTestRunner(verbosity=0).run(suite)\n"
            "raise SystemExit(0 if result.wasSuccessful() else 1)\n"
        )
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return _run_command([sys.executable, "-B", "-I", "-c", code], copy_dir, env=env)
    finally:
        shutil.rmtree(copy_dir, ignore_errors=True)


POCKETFLOW_SMOKE_PATHS = {"nodes.py", "flow.py", "main.py"}


def _behavioural_cases(results: list[Result], repo: str, limit_accept: int,
                       limit_reject: int) -> list[dict]:
    selected: list[Result] = []
    seen: dict[tuple[str, str], int] = {}
    for result in results:
        if result.case.repo != repo or not result.case.full_file:
            continue
        if result.case.language != parsers.PYTHON:
            continue
        if result.case.task_id.startswith("synthetic"):
            continue
        if result.case.expected == AMBIGUOUS:
            continue
        if repo == "pocketflow" and result.case.path not in POCKETFLOW_SMOKE_PATHS:
            continue
        key = (result.case.expected, result.case.constructor)
        cap = limit_accept if result.case.expected == MUST_ACCEPT else limit_reject
        if seen.get(key, 0) >= 1:
            continue
        if sum(1 for item in selected if item.case.expected == result.case.expected) >= cap:
            continue
        seen[key] = seen.get(key, 0) + 1
        selected.append(result)
    out = []
    for result in selected:
        case = result.case
        if case.repo == "pocketflow":
            repo_dir = _REPO_DIRS["pocketflow"]
            ok, detail = _behavioural_pocketflow(repo_dir, case.path, case.after)
        else:
            repo_dir = _REPO_DIRS["sample-good"]
            ok, detail = _behavioural_sample(repo_dir, case.path, case.after)
        out.append({
            "repo": case.repo,
            "path": case.path,
            "task_id": case.task_id,
            "constructor": case.constructor,
            "expected": case.expected,
            "checker_accepted": result.accepted,
            "behaviour_ok": ok,
            "detail": detail,
        })
    return out


# ---------------------------------------------------------------------------
# Old compare_modes drop sampling


def _old_dropped_sample(prefixes: list[tuple[str, bytes]], limit: int) -> dict:
    """Count candidates that compare_modes.mutations dropped in a small sample.

    ``compare_modes.mutations`` builds a candidate and keeps it only if the
    canonical-AST comparison agrees with the hard-coded label.  We wrap its
    ``_parse_equal`` helper to count candidates, then subtract the mutations it
    returned.  This is a sample, not the full 1,166-prefix run.
    """
    try:
        import compare_modes as old
    except Exception as exc:  # pragma: no cover - defensive
        return {"status": "unavailable", "error": str(exc)}
    sample = prefixes[:limit]
    candidates = 0
    retained = 0
    failures = 0
    original = old._parse_equal
    for index, (language, data) in enumerate(sample):
        calls = []

        def wrapper(lang, actual, expected):
            result = original(lang, actual, expected)
            calls.append((lang, actual, expected, result))
            return result

        old._parse_equal = wrapper
        try:
            cases = old.mutations(language, data)
            retained += len(cases)
            candidates += len(calls)
        except Exception:
            failures += 1
        finally:
            old._parse_equal = original
    return {
        "status": "sample",
        "prefixes": len(sample),
        "candidates": candidates,
        "retained": retained,
        "dropped": candidates - retained,
        "errors": failures,
        "note": "sample only; the full run is the old script's own 1,166-prefix benchmark",
    }


# ---------------------------------------------------------------------------
# Reporting helpers


def _snippet(before: bytes, after: bytes, limit: int = 1400) -> str:
    left = before.decode("utf-8", "replace").splitlines()
    right = after.decode("utf-8", "replace").splitlines()
    diff = list(difflib.unified_diff(left, right, fromfile="expected", tofile="mutated", n=2, lineterm=""))
    if not diff:
        # Byte-level change on one line still produces a line diff; fall back to
        # a short window around the first differing byte.
        for index, (a, b) in enumerate(zip(before, after)):
            if a != b:
                start = max(0, index - 60)
                diff = [f"byte {index}: ...{before[start:index + 60]!r}... -> ...{after[start:index + 60]!r}..."]
                break
    text = "\n".join(diff)
    if len(text) > limit:
        text = text[:limit] + "\n... (truncated)"
    return text


def _table(rows: list[list[str]], headers: list[str]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(out)


def _summary(results: list[Result], ambiguous_rows: list[dict],
             asi_results: list[Result], behavioural: list[dict],
             old_dropped: dict, coverage: dict, started: float) -> dict:
    classes = {
        MUST_ACCEPT: {"total": 0, "accepted": 0, "rejected": 0,
                      "false_accept": 0, "false_reject": 0},
        MUST_REJECT: {"total": 0, "accepted": 0, "rejected": 0,
                      "false_accept": 0, "false_reject": 0},
        AMBIGUOUS: {"total": 0, "accepted": 0, "rejected": 0,
                    "false_accept": 0, "false_reject": 0},
    }
    constructors: dict[str, dict] = {}
    disagreements: list[dict] = []
    for result in results:
        case = result.case
        bucket = classes[case.expected]
        bucket["total"] += 1
        bucket["accepted" if result.accepted else "rejected"] += 1
        row = constructors.setdefault(case.constructor, {
            "expected": case.expected, "total": 0, "accepted": 0, "rejected": 0,
            "false_accept": 0, "false_reject": 0,
        })
        row["total"] += 1
        row["accepted" if result.accepted else "rejected"] += 1
        false_accept = case.expected == MUST_REJECT and result.accepted
        false_reject = case.expected == MUST_ACCEPT and not result.accepted
        if false_accept:
            bucket["false_accept"] += 1
            row["false_accept"] += 1
        if false_reject:
            bucket["false_reject"] += 1
            row["false_reject"] += 1
        if false_accept or false_reject:
            disagreements.append({
                "repo": case.repo,
                "path": case.path,
                "task_id": case.task_id,
                "language": case.language,
                "constructor": case.constructor,
                "expected": case.expected,
                "why": case.why,
                "checker": "accepted" if result.accepted else "rejected",
                "ast_ok": result.ast_ok,
                "directive_ok": result.directive_ok,
                "diff": _snippet(case.before, case.after),
            })
    ambiguous_by_constructor: dict[str, int] = {}
    for row in ambiguous_rows:
        ambiguous_by_constructor[row["constructor"]] = ambiguous_by_constructor.get(row["constructor"], 0) + 1

    asi = {
        MUST_ACCEPT: {"total": 0, "accepted": 0, "rejected": 0,
                      "false_accept": 0, "false_reject": 0},
        MUST_REJECT: {"total": 0, "accepted": 0, "rejected": 0,
                      "false_accept": 0, "false_reject": 0},
        AMBIGUOUS: {"total": 0, "accepted": 0, "rejected": 0,
                    "false_accept": 0, "false_reject": 0},
    }
    asi_rows = []
    for result in asi_results:
        case = result.case
        bucket = asi[case.expected]
        bucket["total"] += 1
        bucket["accepted" if result.accepted else "rejected"] += 1
        if case.expected == MUST_REJECT and result.accepted:
            bucket["false_accept"] += 1
        if case.expected == MUST_ACCEPT and not result.accepted:
            bucket["false_reject"] += 1
        asi_rows.append({
            "constructor": case.constructor,
            "expected": case.expected,
            "checker": "accepted" if result.accepted else "rejected",
            "why": case.why,
            "diff": _snippet(case.before, case.after),
        })

    return {
        "classes": classes,
        "constructors": constructors,
        "disagreements": disagreements,
        "ambiguous": {
            "total": len(ambiguous_rows),
            "by_constructor": dict(sorted(ambiguous_by_constructor.items(),
                                          key=lambda item: (-item[1], item[0]))),
        },
        "asi": {"classes": asi, "cases": asi_rows},
        "behavioural": behavioural,
        "old_dropped": old_dropped,
        "coverage": coverage,
        "runtime_s": round(time.perf_counter() - started, 2),
    }


def _write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")


def _write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Main run


_REPO_DIRS: dict[str, str] = {}


def _prefixes(extraction, plan: dict) -> list[tuple[dict, dict, dict, str, bytes, bool]]:
    """(task, target, check, path, prefix, full_file) for every AST task."""
    out = []
    seen: set[tuple[str, str]] = set()
    for task in plan["tasks"]:
        for check in task["pass"]["checks"]:
            if check.get("type") != "ast_match":
                continue
            path = check.get("path")
            target = next((item for item in task["target"]["files"]
                           if item["path"] == path), None)
            if target is None:
                continue
            entry = next((item for item in extraction.manifest["files"]
                          if item["path"] == path), None)
            if entry is None:
                continue
            language = entry.get("language")
            if language not in ORACLE_LANGUAGES:
                continue
            end = target["source_ref"]["end_byte"]
            blob = extraction.blobs[path]
            if end <= 0 or end > len(blob):
                continue
            key = (task["id"], path)
            if key in seen:
                continue
            seen.add(key)
            prefix = blob[:end]
            out.append((task, target, check, path, prefix, end == len(blob)))
    return out


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    out_dir = os.path.join(HERE, "out")
    os.makedirs(out_dir, exist_ok=True)
    sample_root = tempfile.mkdtemp(prefix="oracle-samples-", dir=tempfile.gettempdir())
    repos = list(REPOS)
    try:
        repos.append(("sample-good", build_variant(sample_root, "good")))
    except Exception:
        shutil.rmtree(sample_root, ignore_errors=True)
        raise

    for name, path in repos:
        _REPO_DIRS[name] = path

    results: list[Result] = []
    ambiguous_rows: list[dict] = []
    coverage: dict[str, dict] = {}
    old_prefixes: list[tuple[str, bytes]] = []
    try:
        for repo_name, repo_path in repos:
            include_docs = {"README.md"} if repo_name == "pocketflow" else None
            extraction = build_manifest(repo_path, include_docs=include_docs)
            plan = build_plan(extraction, enable_milestones=False)
            all_prefixes = _prefixes(extraction, plan)
            prefix_rows = list(all_prefixes)
            if repo_name != "sample-good":
                for _task, _target, _check, _path, _prefix, _full in all_prefixes:
                    old_prefixes.append((entry_language(extraction, _path), _prefix))
            repo_tasks = 0
            repo_mutations = 0
            limit = args.max_prefixes_per_repo
            if limit and len(prefix_rows) > limit:
                # Deterministic spread over the task list rather than a prefix
                # of one file, so every language and phase is represented.
                step = max(1, len(prefix_rows) // limit)
                prefix_rows = prefix_rows[::step][:limit]
            for task, target, check, path, prefix, full_file in prefix_rows:
                repo_tasks += 1
                language = entry_language(extraction, path)
                expected_canonical = None
                expected_python_dump = None
                if language == parsers.PYTHON:
                    expected_python_dump = parsers.python_ast_dump(prefix)
                else:
                    expected_canonical = parsers.canonical_ast(
                        language, prefix, allow_container_closure=True,
                    )
                has_directive_check = any(
                    c.get("type") == "directive_match" and c.get("path") == path
                    for c in task["pass"]["checks"]
                )
                expected_directives = (parsers.directives(language, prefix)
                                       if has_directive_check else None)
                for case in _generate(repo_name, path, task["id"], language,
                                      prefix, full_file):
                    ast_ok, directive_ok, accepted = _checker_verdict(
                        case.language, case.before, case.after, task, path,
                        expected_canonical, expected_directives,
                        expected_python_dump,
                    )
                    result = Result(case, accepted, ast_ok, directive_ok)
                    results.append(result)
                    repo_mutations += 1
                    if case.expected == AMBIGUOUS:
                        ambiguous_rows.append({
                            "repo": case.repo,
                            "path": case.path,
                            "task_id": case.task_id,
                            "language": case.language,
                            "constructor": case.constructor,
                            "why": case.why,
                            "checker": "accepted" if accepted else "rejected",
                            "ast_ok": ast_ok,
                            "directive_ok": directive_ok,
                            "diff": _snippet(case.before, case.after),
                        })
            coverage[repo_name] = {
                "tasks_in_plan": len(plan["tasks"]),
                "ast_prefixes_available": len(all_prefixes),
                "ast_prefixes_run": repo_tasks,
                "mutations": repo_mutations,
            }
            print(f"== {repo_name}: {repo_tasks} prefixes, {repo_mutations} mutations", flush=True)

        asi_results: list[Result] = []
        for case in _asi_cases():
            ast_ok, directive_ok, accepted = _checker_verdict(
                case.language, case.before, case.after, None, case.path,
            )
            asi_results.append(Result(case, accepted, ast_ok, directive_ok))

        behavioural = []
        if not args.no_behaviour:
            behavioural = _behavioural_cases(
                results, "pocketflow", args.behaviour_accept, args.behaviour_reject,
            ) + _behavioural_cases(
                results, "sample-good", args.behaviour_accept, args.behaviour_reject,
            )

        old_dropped = {"status": "skipped"}
        if not args.no_old_sample:
            old_dropped = _old_dropped_sample(old_prefixes, args.old_sample)
    finally:
        shutil.rmtree(sample_root, ignore_errors=True)

    summary = _summary(results, ambiguous_rows, asi_results, behavioural,
                       old_dropped, coverage, started)
    _write_json(os.path.join(out_dir, "oracle_ast_summary.json"), summary)
    _write_jsonl(os.path.join(out_dir, "ambiguous_ast.jsonl"), ambiguous_rows)

    # Console report --------------------------------------------------------
    print("\n== Independent AST oracle")
    for name in (MUST_ACCEPT, MUST_REJECT):
        row = summary["classes"][name]
        print(f"{name:12} total={row['total']:5} accepted={row['accepted']:5} "
              f"rejected={row['rejected']:5} false_accept={row['false_accept']} "
              f"false_reject={row['false_reject']}")
    ambiguous = summary["ambiguous"]
    print(f"AMBIGUOUS    total={ambiguous['total']:5} "
          f"constructors={len(ambiguous['by_constructor'])}")
    if summary["disagreements"]:
        print("\n== Disagreements")
        for item in summary["disagreements"]:
            print(f"- {item['expected']} {item['constructor']} {item['repo']}:{item['path']} "
                  f"checker={item['checker']} ast_ok={item['ast_ok']} directive_ok={item['directive_ok']}")
            print(item["diff"])
    else:
        print("\nNo false accepts or false rejects.")

    print("\n== ASI targeted cases")
    for result in asi_results:
        print(f"{result.case.constructor:42} expected={result.case.expected:11} "
              f"checker={'accepted' if result.accepted else 'rejected'}")

    if behavioural:
        print("\n== Behavioural oracle")
        for item in behavioural:
            print(f"{item['repo']:10} {item['path']:18} {item['constructor']:28} "
                  f"expected={item['expected']:11} checker={'accepted' if item['checker_accepted'] else 'rejected'} "
                  f"behaviour={'ok' if item['behaviour_ok'] else 'FAIL'}")
        accepted = [item for item in behavioural if item["expected"] == MUST_ACCEPT]
        rejects = [item for item in behavioural if item["expected"] == MUST_REJECT]
        print(f"accepted-class behaviour ok: {sum(1 for item in accepted if item['behaviour_ok'])}/{len(accepted)}")
        print(f"MUST_REJECT still passing behaviour: "
              f"{sum(1 for item in rejects if item['behaviour_ok'])}/{len(rejects)}")
    if old_dropped.get("status") == "sample":
        print(f"\nOld compare_modes sample: {old_dropped['prefixes']} prefixes, "
              f"{old_dropped['candidates']} candidates, {old_dropped['retained']} retained, "
              f"{old_dropped['dropped']} dropped")

    print(f"\nRuntime: {summary['runtime_s']:.1f}s")
    false_total = sum(row["false_accept"] + row["false_reject"]
                      for row in summary["classes"].values())
    asi_false = sum(row["false_accept"] + row["false_reject"]
                    for row in summary["asi"]["classes"].values())
    if false_total or asi_false:
        print(f"RESULT: REVIEW ({false_total} code-match disagreements, {asi_false} ASI disagreements)")
        return 0
    print("RESULT: PASS (labels are construction-derived; no disagreement found)")
    return 0


def entry_language(extraction, path: str) -> str:
    for entry in extraction.manifest["files"]:
        if entry["path"] == path:
            return entry["language"]
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-prefixes-per-repo", type=int, default=0,
                        help="deterministic cap per repo (0 = all; default: all)")
    parser.add_argument("--no-behaviour", action="store_true")
    parser.add_argument("--no-old-sample", action="store_true")
    parser.add_argument("--behaviour-accept", type=int, default=8)
    parser.add_argument("--behaviour-reject", type=int, default=5)
    parser.add_argument("--old-sample", type=int, default=40)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
