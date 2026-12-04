"""Tree-sitter parsing, symbol/import extraction, directives, and pass checks.

Public facade over the modular language parsers in ``hollowgit.core.parsers``.
"""

from __future__ import annotations

from .ast_match import (
    DEFAULT_COMPARE_MODE,
    LEAF_TEXT_TYPES,
    ast_diff_detail,
    ast_equal,
    ast_prefix_equal,
    canonical_ast,
    compare_code,
    parse_ok,
    parse_status,
)
from .c_cpp import c_cpp_imports, c_cpp_symbols, resolve_c_include
from .common import (
    C,
    CPP,
    CSS,
    HTML,
    JAVASCRIPT,
    PYTHON,
    TSX,
    TYPESCRIPT,
    Import,
    Symbol,
    json_equal,
    parser_versions,
    text_equal,
    text_normalise,
    text_prefix_equal,
    tree,
)
from .css import css_imports, css_symbols
from .directives import DIRECTIVE_LANGUAGES, directive_signature, directives
from .html import html_cut_candidates, html_imports, html_symbols
from .js_ts_jsx_tsx import (
    JS_EXTENSIONS,
    js_imports,
    js_module_aliases,
    js_symbols,
    resolve_js_path,
)
from .python import (
    python_ast_diff_detail,
    python_ast_dump,
    python_ast_equal,
    python_ast_prefix_equal,
    python_imports,
    python_symbols,
)


def module_imports(language: str, data: bytes, path: str, files: set[str],
                   aliases: list[tuple[str, str]] | None = None) -> tuple[list[Import], list[str]]:
    if language == PYTHON:
        return python_imports(data, path, files)
    if language in {C, CPP}:
        return c_cpp_imports(data, path, files, language)
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        return js_imports(data, path, files, language, aliases)
    if language == CSS:
        return css_imports(data, path, files)
    if language == HTML:
        return html_imports(data, path, files)
    return [], []


def module_symbols(language: str, data: bytes) -> list[Symbol]:
    if language == PYTHON:
        return python_symbols(data)
    if language in {C, CPP}:
        return c_cpp_symbols(data, language)
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        return js_symbols(data, language)
    if language == CSS:
        return css_symbols(data)
    if language == HTML:
        return html_symbols(data)
    return []


def module_aliases(language: str, data: bytes) -> list[tuple[str, str]]:
    if language not in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        return []
    return js_module_aliases(data)


__all__ = [
    "C",
    "CPP",
    "CSS",
    "DEFAULT_COMPARE_MODE",
    "DIRECTIVE_LANGUAGES",
    "HTML",
    "Import",
    "JAVASCRIPT",
    "JS_EXTENSIONS",
    "LEAF_TEXT_TYPES",
    "PYTHON",
    "Symbol",
    "TSX",
    "TYPESCRIPT",
    "ast_diff_detail",
    "ast_equal",
    "ast_prefix_equal",
    "c_cpp_imports",
    "c_cpp_symbols",
    "canonical_ast",
    "compare_code",
    "css_imports",
    "css_symbols",
    "directive_signature",
    "directives",
    "html_cut_candidates",
    "html_imports",
    "html_symbols",
    "js_imports",
    "js_symbols",
    "json_equal",
    "module_aliases",
    "module_imports",
    "module_symbols",
    "parse_ok",
    "parse_status",
    "parser_versions",
    "python_ast_diff_detail",
    "python_ast_dump",
    "python_ast_equal",
    "python_ast_prefix_equal",
    "python_imports",
    "python_symbols",
    "resolve_c_include",
    "resolve_js_path",
    "text_equal",
    "text_normalise",
    "text_prefix_equal",
    "tree",
]
