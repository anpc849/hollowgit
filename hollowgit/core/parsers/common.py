"""Shared parser primitives, grammar loading, and text/JSON equality helpers."""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass
from functools import lru_cache

from tree_sitter import Language, Parser

import tree_sitter_c
import tree_sitter_cpp
import tree_sitter_css
import tree_sitter_html
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript


C = "c"
CPP = "cpp"
PYTHON = "python"
JAVASCRIPT = "javascript"
TYPESCRIPT = "typescript"
TSX = "tsx"
HTML = "html"
CSS = "css"


@dataclass
class Symbol:
    name: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    parent: str | None
    exported: bool

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "parent": self.parent,
            "exported": self.exported,
        }


@dataclass
class Import:
    raw: str
    kind: str
    line: int
    resolved_path: str | None
    resolved_symbol: str | None
    external: bool

    def as_dict(self) -> dict:
        return {
            "raw": self.raw,
            "kind": self.kind,
            "line": self.line,
            "resolved_path": self.resolved_path,
            "resolved_symbol": self.resolved_symbol,
            "external": self.external,
        }


@lru_cache(maxsize=None)
def _parser(language: str) -> Parser:
    if language == PYTHON:
        lang = Language(tree_sitter_python.language())
    elif language == C:
        lang = Language(tree_sitter_c.language())
    elif language == CPP:
        lang = Language(tree_sitter_cpp.language())
    elif language in {JAVASCRIPT, "jsx"}:
        lang = Language(tree_sitter_javascript.language())
    elif language == TYPESCRIPT:
        lang = Language(tree_sitter_typescript.language_typescript())
    elif language == TSX:
        lang = Language(tree_sitter_typescript.language_tsx())
    elif language == HTML:
        lang = Language(tree_sitter_html.language())
    elif language == CSS:
        lang = Language(tree_sitter_css.language())
    else:
        raise ValueError(f"no parser for language {language}")
    return Parser(lang)


def parser_versions() -> dict[str, str]:
    import tree_sitter  # noqa: F401  (provenance only)

    return {
        "tree-sitter": getattr(tree_sitter, "__version__", "unknown"),
        "c": "tree-sitter-c",
        "cpp": "tree-sitter-cpp",
        "python": "tree-sitter-python",
        "javascript": "tree-sitter-javascript",
        "typescript": "tree-sitter-typescript",
        "html": "tree-sitter-html",
        "css": "tree-sitter-css",
    }


def tree(language: str, data: bytes):
    return _parser(language).parse(data)


def _node_text(data: bytes, node) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _walk_named(node):
    for child in node.named_children:
        yield child
        yield from _walk_named(child)


def _close_braces(data: bytes) -> bytes:
    opens = data.count(b"{") - data.count(b"}")
    return data + b"\n" + b"}\n" * max(0, opens)


def _normalise_multiline_str(value: str) -> str:
    """Normalise cosmetic leading/trailing whitespace inside multi-line string literals.

    Single-line strings remain 100% exact. Multi-line triple-quoted literals (such as ASCII
    art, LLM prompts, SQL queries, or CLI banners) often contain invisible trailing spaces,
    tabs vs spaces, or indentation differences that editors auto-trim on save; stripping
    per-line edge whitespace keeps real content strictly checked without false AST failures.
    """
    if "\n" not in value and "\r" not in value:
        return value
    lines = [line.strip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _resolve_asset(spec: str, importer: str, files: set[str]) -> str | None:
    if spec.startswith(("http:", "https:", "//", "data:", "#")):
        return None
    base = posixpath.dirname(importer)
    if spec.startswith("/"):
        candidate = posixpath.normpath(spec.lstrip("/"))
    else:
        candidate = posixpath.normpath(posixpath.join(base, spec))
    if candidate.startswith("../") or candidate.startswith("/"):
        return None
    if candidate in files:
        return candidate
    for suffix in ("", ".css", ".js", ".svg", ".png", ".woff2", ".woff"):
        if candidate + suffix in files:
            return candidate + suffix
    return None


def text_normalise(data: bytes) -> bytes:
    """Section 6.6 text-v1: CRLF -> LF, trailing whitespace and final EOF newline ignored."""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines).encode("utf-8")


def text_equal(a: bytes, b: bytes) -> bool:
    return text_normalise(a) == text_normalise(b)


def text_prefix_equal(actual: bytes, expected: bytes) -> bool:
    exp_norm = text_normalise(expected)
    if not exp_norm:
        return True
    act_lines = text_normalise(actual).split(b"\n")
    exp_lines = exp_norm.split(b"\n")
    return len(act_lines) >= len(exp_lines) and act_lines[: len(exp_lines)] == exp_lines


def json_equal(a: bytes, b: bytes) -> bool:
    try:
        return json.loads(a.decode("utf-8")) == json.loads(b.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
