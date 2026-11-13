"""Tree-sitter parsing, symbol/import extraction and pass checks.

The prototype runs on a Python repository, so Python gets the full extractor.
The other MVP grammars are loaded and can answer the syntax question; symbol
extraction for them is deliberately minimal and is marked as such.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from functools import lru_cache

from tree_sitter import Language, Parser

import tree_sitter_css
import tree_sitter_html
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript


PYTHON = "python"
JAVASCRIPT = "javascript"
TYPESCRIPT = "typescript"
TSX = "tsx"
HTML = "html"
CSS = "css"


@lru_cache(maxsize=None)
def _parser(language: str) -> Parser:
    if language == PYTHON:
        lang = Language(tree_sitter_python.language())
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
        "python": "tree-sitter-python",
        "javascript": "tree-sitter-javascript",
        "typescript": "tree-sitter-typescript",
        "html": "tree-sitter-html",
        "css": "tree-sitter-css",
    }


def tree(language: str, data: bytes):
    return _parser(language).parse(data)


def syntax_ok(data: bytes, language: str, allow_container_closure: bool = False) -> tuple[bool, dict]:
    """Parse check with no ERROR/MISSING nodes.

    ``allow_container_closure`` exists for ``append_in`` prefixes in brace
    languages: a prefix that ends inside a class/object literal has no closing
    braces.  It appends the missing closing braces *for the check only* and is
    reported as synthetic in the plan's evidence.  It is not used for Python.
    """
    if not data:
        return True, {"synthetic_closure": False}
    try:
        result = tree(language, data)
    except ValueError:
        return False, {"reason": "no_parser"}
    ok = not result.root_node.has_error
    if ok:
        return True, {"synthetic_closure": False}
    if allow_container_closure and language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        opens = data.count(b"{") - data.count(b"}")
        closes = b"\n" + b"}\n" * max(0, opens)
        candidate = data + closes
        result2 = tree(language, candidate)
        if not result2.root_node.has_error:
            return True, {"synthetic_closure": True, "appended_closing_braces": max(0, opens)}
    return False, {"reason": "parse_error"}


def python_ast_dump(data: bytes) -> str | None:
    try:
        module = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, UnicodeDecodeError):
        return None
    return ast.dump(module, include_attributes=False)


def python_ast_equal(a: bytes, b: bytes) -> bool:
    left, right = python_ast_dump(a), python_ast_dump(b)
    return left is not None and left == right


def text_normalise(data: bytes) -> bytes:
    """Section 6.6 text-v1: CRLF -> LF, trailing whitespace ignored."""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).encode("utf-8")


def text_equal(a: bytes, b: bytes) -> bool:
    return text_normalise(a) == text_normalise(b)


def json_equal(a: bytes, b: bytes) -> bool:
    try:
        return json.loads(a.decode("utf-8")) == json.loads(b.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False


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


def _node_name(node, data: bytes) -> str:
    name = node.child_by_field_name("name")
    if name is not None:
        return data[name.start_byte:name.end_byte].decode("utf-8", "replace")
    return data[node.start_byte:node.end_byte].split(b"(")[0].strip().decode("utf-8", "replace")


def _symbol_kind(node_type: str) -> str:
    return {
        "function_definition": "function",
        "class_definition": "class",
        "expression_statement": "variable",
    }.get(node_type, "variable")


def python_symbols(data: bytes) -> list[Symbol]:
    result = tree(PYTHON, data)
    symbols: list[Symbol] = []

    def add(node, parent: str | None = None, top: bool = True):
        ntype = node.type
        if ntype == "decorated_definition":
            add(node.child_by_field_name("definition") or node, parent, top)
            # The decorated wrapper owns the decorators, so widen the range.
            if symbols:
                symbols[-1].start_line = node.start_point[0] + 1
                symbols[-1].start_byte = node.start_byte
            return
        if ntype not in {"function_definition", "class_definition", "expression_statement"}:
            return
        name = _node_name(node, data)
        if ntype == "expression_statement":
            children = [c for c in node.named_children if c.type == "assignment"]
            if not children:
                return
            assignment = children[0]
            left = assignment.child_by_field_name("left")
            if left is None or left.type != "identifier":
                return
            name = data[left.start_byte:left.end_byte].decode("utf-8", "replace")
        if not name:
            return
        kind = _symbol_kind(ntype)
        if ntype == "class_definition":
            kind = "class"
        elif ntype == "function_definition":
            kind = "method" if not top else "function"
        sym = Symbol(
            name=name,
            kind=kind,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            parent=parent,
            exported=top,
        )
        symbols.append(sym)
        if ntype == "class_definition":
            body = node.child_by_field_name("body")
            if body is not None:
                for child in body.named_children:
                    if child.type in {"function_definition", "decorated_definition"}:
                        add(child, parent=name, top=False)
                    elif child.type == "expression_statement":
                        add(child, parent=name, top=False)

    for child in result.root_node.named_children:
        if child.type in {"function_definition", "class_definition", "decorated_definition", "expression_statement"}:
            add(child)
    symbols.sort(key=lambda s: (s.start_byte, s.end_byte, s.name))
    return symbols


def _dotted_text(node, data: bytes) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _resolve_python(module: str, importer: str, files: set[str], imported: str | None = None,
                    relative: bool = False) -> str | None:
    if relative:
        base = importer.split("/")[:-1]
        dots = len(module) - len(module.lstrip("."))
        rest = module[dots:]
        up = max(0, dots - 1)
        root = base[: len(base) - up] if up <= len(base) else []
        parts = [p for p in root + rest.split(".") if p]
    else:
        parts = [p for p in module.split(".") if p]
    candidate = "/".join(parts)
    options = []
    if candidate:
        options.append(candidate + ".py")
        options.append(candidate + "/__init__.py")
    if imported:
        options.append("/".join(parts + [imported]) + ".py")
        options.append("/".join(parts + [imported]) + "/__init__.py")
    for option in options:
        if option in files:
            return option
    return None


def python_imports(data: bytes, path: str, files: set[str]) -> tuple[list[Import], list[str]]:
    result = tree(PYTHON, data)
    imports: list[Import] = []
    warnings: list[str] = list(result.root_node.type == "ERROR" and ["parse_error"] or [])

    def handle(node) -> None:
        if node.type == "import_statement":
            for child in node.named_children:
                target = child
                if child.type == "aliased_import":
                    target = child.child_by_field_name("name") or child
                raw = _dotted_text(target, data)
                resolved = _resolve_python(raw, path, files)
                imports.append(Import(raw, "static", node.start_point[0] + 1, resolved, None, resolved is None))
        elif node.type == "import_from_statement":
            module_node = None
            relative = False
            imported_names: list[str] = []
            saw_import = False
            for child in node.children:
                if child.type == "import":
                    saw_import = True
                    continue
                if not saw_import:
                    if child.type in {"dotted_name", "relative_import"}:
                        module_node = child
                        relative = child.type == "relative_import"
                else:
                    if child.type in {"dotted_name", "aliased_import"}:
                        imported_names.append(_dotted_text(child, data).split(" as ")[0])
            module = _dotted_text(module_node, data) if module_node is not None else ""
            for imported in imported_names or [None]:
                resolved = _resolve_python(module, path, files, imported, relative)
                raw = f"from {module} import {imported}" if imported else f"from {module}"
                imports.append(Import(raw, "static", node.start_point[0] + 1, resolved, imported, resolved is None))
        elif node.type in {"import_statement", "import_from_statement"}:
            pass

    def walk(node):
        for child in node.named_children:
            if child.type in {"import_statement", "import_from_statement"}:
                handle(child)
            else:
                walk(child)

    walk(result.root_node)
    # Dynamic imports and __import__ calls are retained as dynamic evidence.
    for child in result.root_node.named_children:
        if child.type == "expression_statement" and child.named_children:
            expr = child.named_children[0]
            if expr.type == "call" and expr.child_by_field_name("function") is not None:
                fn = _dotted_text(expr.child_by_field_name("function"), data)
                if fn == "__import__":
                    imports.append(Import("__import__", "dynamic", child.start_point[0] + 1, None, None, True))
    imports.sort(key=lambda i: (i.line, i.kind, i.raw))
    return imports, warnings


def module_imports(language: str, data: bytes, path: str, files: set[str]) -> tuple[list[Import], list[str]]:
    if language == PYTHON:
        return python_imports(data, path, files)
    return [], []


def module_symbols(language: str, data: bytes) -> list[Symbol]:
    if language == PYTHON:
        return python_symbols(data)
    return []


def check_syntax(language: str, data: bytes, allow_container_closure: bool = False) -> dict:
    if language in {PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, "jsx", HTML, CSS}:
        ok, meta = syntax_ok(data, language, allow_container_closure)
        return {"ok": ok, **meta}
    return {"ok": True, "skipped": True}
