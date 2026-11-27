"""Tree-sitter parsing, symbol/import extraction and pass checks.

Python provides the full extractor; other supported grammars are loaded for
code matching and symbol extraction, with coverage marked in parser provenance.
"""

from __future__ import annotations

import ast
import bisect
import io
import json
import posixpath
import re
import tokenize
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


def parse_ok(data: bytes, language: str, allow_container_closure: bool = False) -> tuple[bool, dict]:
    """Parse check with no ERROR/MISSING nodes.

    ``allow_container_closure`` exists for ``append_in`` prefixes in brace
    languages: a prefix that ends inside a class/object literal has no closing
    braces.  It appends the missing closing braces *for the check only* and is
    reported as synthetic in the plan's evidence.  It is not used for Python.
    """
    if not data:
        return True, {"synthetic_closure": False}
    if language == CSS:
        data = _css_parse_data(data)
    try:
        result = tree(language, data)
    except ValueError:
        return False, {"reason": "no_parser"}
    ok = not result.root_node.has_error
    if ok:
        return True, {"synthetic_closure": False}
    if allow_container_closure and language == HTML:
        lower = data.lower()
        suffix = b""
        if lower.count(b"<style") > lower.count(b"</style"):
            suffix += b"\n</style>\n"
        if lower.count(b"<script") > lower.count(b"</script"):
            suffix += b"\n</script>\n"
        if b"<head" in lower and b"</head>" not in lower:
            suffix += b"</head>\n"
        suffix += b"</body>\n</html>\n"
        result2 = tree(HTML, data + suffix)
        if not result2.root_node.has_error:
            return True, {"synthetic_closure": True, "suffix": suffix.decode("ascii")}
        return False, {"reason": "parse_error", "suffix": suffix.decode("ascii")}
    if allow_container_closure and language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        opens = data.count(b"{") - data.count(b"}")
        closes = b"\n" + b"}\n" * max(0, opens)
        candidate = data + closes
        result2 = tree(language, candidate)
        if not result2.root_node.has_error:
            return True, {"synthetic_closure": True, "appended_closing_braces": max(0, opens)}
    return False, {"reason": "parse_error"}


def _strip_python_docstrings(node: ast.AST) -> None:
    """Strip PEP 257 docstrings, standalone string block-comments, and normalise sole `...` stubs."""
    for current in ast.walk(node):
        if isinstance(current, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(current, "body", None)
            if not body:
                continue
            cleaned = [
                stmt for stmt in body
                if not (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                )
            ]
            if (
                len(cleaned) == 1
                and not isinstance(current, ast.Module)
                and isinstance(cleaned[0], ast.Expr)
                and isinstance(cleaned[0].value, ast.Constant)
                and cleaned[0].value.value is Ellipsis
            ):
                cleaned = [ast.Pass()]
            if not cleaned and not isinstance(current, ast.Module):
                cleaned = [ast.Pass()]
            current.body = cleaned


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


def _normalise_python_ast(node: ast.AST) -> None:
    """Strip PEP 257 docstrings and normalise cosmetic edge whitespace in multi-line strings."""
    _strip_python_docstrings(node)
    for current in ast.walk(node):
        if isinstance(current, ast.Constant) and isinstance(current.value, str):
            if "\n" in current.value or "\r" in current.value:
                current.value = _normalise_multiline_str(current.value)


def _python_stmt_label(stmt: ast.AST) -> str:
    if isinstance(stmt, ast.Assign) and stmt.targets:
        tgt = stmt.targets[0]
        if isinstance(tgt, ast.Name):
            return f"assignment '{tgt.id}'"
        return "assignment"
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return f"assignment '{stmt.target.id}'"
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return f"function '{stmt.name}'"
    if isinstance(stmt, ast.ClassDef):
        return f"class '{stmt.name}'"
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return "import"
    if isinstance(stmt, ast.If):
        return "if block"
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return "for loop"
    if isinstance(stmt, ast.While):
        return "while loop"
    if isinstance(stmt, ast.Return):
        return "return statement"
    return "statement"


def _first_line_diff_within_stmt(
    actual_lines: list[str],
    expected_lines: list[str],
    a_stmt: ast.AST,
    e_stmt: ast.AST,
) -> int:
    a_start = max(1, getattr(a_stmt, "lineno", 1))
    a_end = max(a_start, getattr(a_stmt, "end_lineno", a_start) or a_start)
    e_start = max(1, getattr(e_stmt, "lineno", 1))
    e_end = max(e_start, getattr(e_stmt, "end_lineno", e_start) or e_start)
    a_nonempty = [
        (a_start + offset, line.strip())
        for offset, line in enumerate(actual_lines[a_start - 1 : a_end])
        if line.strip() and not line.lstrip().startswith("#")
    ]
    e_nonempty = [
        line.strip()
        for line in expected_lines[e_start - 1 : e_end]
        if line.strip() and not line.lstrip().startswith("#")
    ]
    for (lineno, al), el in zip(a_nonempty, e_nonempty):
        if al != el:
            return lineno
    if len(a_nonempty) < len(e_nonempty) and a_nonempty:
        return a_nonempty[-1][0]
    if len(a_nonempty) > len(e_nonempty):
        return a_nonempty[len(e_nonempty)][0]
    return a_start


def _compound_child_blocks(stmt: ast.AST) -> list[tuple[str, list[ast.AST]]]:
    """Return ordered child statement lists for compound Python AST nodes."""
    blocks: list[tuple[str, list[ast.AST]]] = []
    if hasattr(stmt, "body") and isinstance(stmt.body, list):
        blocks.append(("body", stmt.body))
    if isinstance(stmt, ast.Try):
        for idx, handler in enumerate(stmt.handlers or []):
            blocks.append((f"except#{idx + 1}", handler.body))
    if hasattr(stmt, "orelse") and isinstance(stmt.orelse, list) and stmt.orelse:
        blocks.append(("else", stmt.orelse))
    if hasattr(stmt, "finalbody") and isinstance(stmt.finalbody, list) and stmt.finalbody:
        blocks.append(("finally", stmt.finalbody))
    return blocks


def _descend_python_stmt_diff(
    a_stmts: list[ast.AST],
    e_stmts: list[ast.AST],
    actual_lines: list[str],
    expected_lines: list[str],
    scope_prefix: str = "",
) -> str | None:
    for a_stmt, e_stmt in zip(a_stmts, e_stmts):
        if ast.dump(a_stmt, include_attributes=False) == ast.dump(e_stmt, include_attributes=False):
            continue
        label = _python_stmt_label(a_stmt)
        full_label = f"{scope_prefix}{label}"
        # If both statements have the same compound node type and header, descend into child blocks
        # so skipped comments inside a long function/class/if/for never shift the reported line!
        if type(a_stmt) is type(e_stmt):
            a_blocks = _compound_child_blocks(a_stmt)
            e_blocks = _compound_child_blocks(e_stmt)
            if a_blocks and len(a_blocks) == len(e_blocks):
                for (a_key, a_sub), (e_key, e_sub) in zip(a_blocks, e_blocks):
                    if a_key != e_key:
                        continue
                    nested = _descend_python_stmt_diff(
                        a_sub, e_sub, actual_lines, expected_lines,
                        scope_prefix=f"{full_label} -> ",
                    )
                    if nested is not None:
                        return nested
        line = _first_line_diff_within_stmt(actual_lines, expected_lines, a_stmt, e_stmt)
        return f"in {full_label} at line {line}"

    if len(a_stmts) < len(e_stmts):
        missing = e_stmts[len(a_stmts)]
        after_line = getattr(a_stmts[-1], "end_lineno", 1) if a_stmts else 1
        return f"missing {scope_prefix}{_python_stmt_label(missing)} after line {after_line}"
    if len(a_stmts) > len(e_stmts):
        extra = a_stmts[len(e_stmts)]
        return f"unexpected {scope_prefix}{_python_stmt_label(extra)} at line {getattr(extra, 'lineno', 1)}"
    return None


def python_ast_diff_detail(actual: bytes, expected: bytes) -> str:
    """Return a precise AST-level mismatch description (never blaming harmless comments/spaces)."""
    actual_text = actual.decode("utf-8-sig", "replace")
    expected_text = expected.decode("utf-8-sig", "replace")
    try:
        actual_mod = ast.parse(actual_text)
    except SyntaxError as exc:
        lineno = exc.lineno or 1
        return f"syntax error at line {lineno}: {exc.msg}"
    try:
        expected_mod = ast.parse(expected_text)
    except SyntaxError:
        return "AST differs"

    _normalise_python_ast(actual_mod)
    _normalise_python_ast(expected_mod)
    actual_lines = actual_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    expected_lines = expected_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    detail = _descend_python_stmt_diff(actual_mod.body, expected_mod.body, actual_lines, expected_lines)
    return detail or "AST differs"


def python_ast_dump(data: bytes) -> str | None:
    try:
        module = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, UnicodeDecodeError):
        return None
    _normalise_python_ast(module)
    return ast.dump(module, include_attributes=False)


def python_ast_equal(a: bytes, b: bytes) -> bool:
    left, right = python_ast_dump(a), python_ast_dump(b)
    return left is not None and left == right


def python_ast_prefix_equal(actual: bytes, expected: bytes) -> bool:
    """Return True if the leading Python statements of ``actual`` match ``expected``'s AST.

    Used for non-final slices of a multi-slice file so typing a later slice below
    (even mid-statement with a temporary SyntaxError in the later slice) does not
    falsely regress an already-completed earlier slice.
    """
    try:
        exp_mod = ast.parse(expected.decode("utf-8-sig"))
    except (SyntaxError, UnicodeDecodeError):
        return False
    _normalise_python_ast(exp_mod)
    exp_body = exp_mod.body
    n = len(exp_body)
    if n == 0:
        return True
    exp_dump = ast.dump(ast.Module(body=exp_body, type_ignores=[]), include_attributes=False)

    def _matches_module(mod: ast.Module) -> bool:
        _normalise_python_ast(mod)
        if len(mod.body) < n:
            return False
        prefix_dump = ast.dump(ast.Module(body=mod.body[:n], type_ignores=[]), include_attributes=False)
        return prefix_dump == exp_dump

    text = actual.decode("utf-8-sig", "replace")
    try:
        return _matches_module(ast.parse(text))
    except SyntaxError as exc:
        # Later slice below may be half-typed (SyntaxError on a later line).
        # Try clean line cuts before the syntax error (and at expected line count)
        # to verify whether the completed slice prefix itself is still intact.
        lines = text.splitlines(keepends=True)
        exp_line_count = len(expected.decode("utf-8-sig", "replace").splitlines())
        candidates: list[int] = []
        if exc.lineno and 1 < exc.lineno <= len(lines) + 1:
            for back in range(0, 6):
                cut = exc.lineno - 1 - back
                if cut > 0 and cut not in candidates:
                    candidates.append(cut)
        if 0 < exp_line_count <= len(lines) and exp_line_count not in candidates:
            candidates.append(exp_line_count)
        for cut in candidates:
            try:
                mod = ast.parse("".join(lines[:cut]))
            except SyntaxError:
                continue
            if _matches_module(mod):
                return True
        return False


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


def _decode_js_escape(seq: str) -> str:
    """Decode a single JS/TS escape sequence to its runtime string value."""
    if not seq.startswith("\\") or len(seq) < 2:
        return seq
    ch = seq[1]
    simple = {
        "n": "\n", "r": "\r", "t": "\t", "b": "\b",
        "f": "\f", "v": "\v", "0": "\0",
        "\\": "\\", "'": "'", '"': '"', "`": "`",
    }
    if ch in simple and len(seq) == 2:
        return simple[ch]
    if ch in {"\n", "\r"}:
        return ""
    if ch == "x" and len(seq) == 4:
        try:
            return chr(int(seq[2:4], 16))
        except (ValueError, OverflowError):
            return seq
    if ch == "u":
        try:
            if seq.startswith("\\u{") and seq.endswith("}"):
                return chr(int(seq[3:-1], 16))
            if len(seq) == 6:
                return chr(int(seq[2:6], 16))
        except (ValueError, OverflowError):
            return seq
    if len(seq) == 2:
        return ch
    return seq


def _string_value(node, data: bytes) -> str | None:
    if node is None:
        return None
    if node.type in {"string", "template_string"}:
        parts: list[str] = []
        for child in node.named_children:
            if child.type in {"string_fragment", "string_content"}:
                parts.append(data[child.start_byte:child.end_byte].decode("utf-8", "replace"))
            elif child.type == "escape_sequence":
                seq = data[child.start_byte:child.end_byte].decode("utf-8", "replace")
                parts.append(_decode_js_escape(seq))
            elif child.type == "template_substitution":
                # Keep the leading static fragment for interpolated template
                # strings in import specifiers; AST/token match walks template_string separately.
                return parts[0] if parts else None
        if parts or not node.named_children:
            return "".join(parts)
        return data[node.start_byte:node.end_byte].decode("utf-8", "replace").strip("'\"`")
    return None


# --------------------------------------------------------------------------
# JavaScript / TypeScript / JSX


JS_EXTENSIONS = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".css", ".svg", ".png"]


def _normalise_candidate(path: str) -> str | None:
    path = posixpath.normpath(path.replace("\\", "/"))
    if path == "." or path.startswith("../") or path.startswith("/"):
        return None
    return path


def _alias_candidates(spec: str, aliases: list[tuple[str, str]]) -> list[str]:
    out = []
    for pattern, target in aliases:
        if pattern.endswith("*") and spec.startswith(pattern[:-1]):
            rest = spec[len(pattern) - 1:]
            out.append(target.replace("*", rest) if "*" in target else target + rest)
        elif pattern == spec:
            out.append(target)
    return out


def resolve_js_path(spec: str, importer: str, files: set[str],
                    aliases: list[tuple[str, str]] | None = None) -> str | None:
    """Resolve a JS/TS specifier to a current HEAD path, or None.

    Handles relative paths, tsconfig/jsconfig ``paths`` aliases, directory
    ``index.*`` files and the common TypeScript habit of importing ``./x.js``
    while the source is ``./x.ts``.
    """
    aliases = aliases or []
    candidates: list[str] = []
    if spec.startswith("."):
        base = posixpath.dirname(importer)
        candidate = _normalise_candidate(posixpath.join(base, spec))
        if candidate:
            candidates.append(candidate)
    elif spec.startswith("/"):
        candidate = _normalise_candidate(spec.lstrip("/"))
        if candidate:
            candidates.append(candidate)
    else:
        for alias in _alias_candidates(spec, aliases):
            candidate = _normalise_candidate(alias)
            if candidate:
                candidates.append(candidate)
        if not candidates:
            return None

    expanded: list[str] = []
    for candidate in candidates:
        expanded.append(candidate)
        root, ext = posixpath.splitext(candidate)
        if ext == ".js":
            expanded.extend([root + ".ts", root + ".tsx"])
        elif ext == ".jsx":
            expanded.extend([root + ".tsx"])
        if not ext:
            expanded.extend(candidate + suffix for suffix in JS_EXTENSIONS)
            expanded.extend(posixpath.join(candidate, "index" + suffix) for suffix in JS_EXTENSIONS)
        elif ext not in set(JS_EXTENSIONS):
            # A dot in a basename (time-stretch.worker) is not a file extension.
            expanded.extend(candidate + suffix for suffix in JS_EXTENSIONS)
        else:
            expanded.append(posixpath.join(candidate, "index" + ext))
    for candidate in expanded:
        if candidate in files:
            return candidate
    return None


def js_imports(data: bytes, path: str, files: set[str], language: str,
               aliases: list[tuple[str, str]] | None = None) -> tuple[list[Import], list[str]]:
    result = tree(language if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"} else JAVASCRIPT, data)
    imports: list[Import] = []
    warnings: list[str] = ["parse_error"] if result.root_node.has_error else []
    seen: set[tuple[int, str, str]] = set()

    def add(raw: str | None, line: int, kind: str, resolved_symbol: str | None = None):
        if not raw:
            return
        key = (line, raw, kind)
        if key in seen:
            return
        seen.add(key)
        resolved = resolve_js_path(raw, path, files, aliases)
        imports.append(Import(raw, kind, line, resolved, resolved_symbol, resolved is None))

    def walk(node):
        ntype = node.type
        if ntype == "import_statement":
            text = data[node.start_byte:node.end_byte]
            source = node.child_by_field_name("source")
            if source is None:
                source = next((c for c in reversed(node.named_children) if c.type == "string"), None)
            kind = "type-only" if re.match(rb"^\s*import\s+type\b", text) else "static"
            has_clause = any(c.type == "import_clause" for c in node.named_children)
            if not has_clause:
                kind = "side-effect"
            add(_string_value(source, data), node.start_point[0] + 1, kind)
            return
        if ntype == "export_statement":
            source = node.child_by_field_name("source")
            if source is not None:
                text = data[node.start_byte:node.end_byte]
                kind = "type-only" if re.match(rb"^\s*export\s+type\b", text) else "static"
                add(_string_value(source, data), node.start_point[0] + 1, kind)
            # Exported declarations can contain dynamic imports; continue.
        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if fn is not None and args is not None:
                fn_text = data[fn.start_byte:fn.end_byte].decode("utf-8", "replace").strip()
                spec = None
                if fn_text in {"require", "import"}:
                    for child in args.named_children:
                        if child.type in {"string", "template_string"}:
                            spec = _string_value(child, data)
                            break
                    if spec is not None:
                        add(spec, node.start_point[0] + 1, "require" if fn_text == "require" else "dynamic")
        for child in node.named_children:
            walk(child)

    walk(result.root_node)
    imports.sort(key=lambda i: (i.line, i.kind, i.raw))
    return imports, warnings


def _js_kind_for_value(value_node, name: str, language: str) -> str:
    if name.startswith("use") and len(name) > 3 and name[3].isupper():
        return "hook"
    if value_node is not None and value_node.type in {
        "arrow_function", "function_expression", "function", "generator_function",
    }:
        has_jsx = any(
            child.type in {"jsx_element", "jsx_self_closing_element", "jsx_fragment"}
            for child in _walk_named(value_node)
        )
        if name[:1].isupper() or has_jsx:
            return "component"
        return "function"
    return "const"


def _walk_named(node):
    for child in node.named_children:
        yield child
        yield from _walk_named(child)


def js_symbols(data: bytes, language: str) -> list[Symbol]:
    result = tree(language if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"} else JAVASCRIPT, data)
    symbols: list[Symbol] = []

    def add(name: str, kind: str, node, parent: str | None, exported: bool):
        if not name:
            return
        symbols.append(Symbol(
            name=name,
            kind=kind,
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            parent=parent,
            exported=exported,
        ))

    def declaration(node, parent: str | None = None, exported: bool = True):
        ntype = node.type
        if ntype == "export_statement":
            for child in node.named_children:
                if child.type == "export_clause":
                    continue
                if child.type in {
                    "function_declaration", "class_declaration", "lexical_declaration",
                    "variable_declaration", "interface_declaration", "type_alias_declaration",
                    "enum_declaration", "abstract_class_declaration", "ambient_declaration",
                }:
                    declaration(child, parent, exported=True)
            return
        if ntype in {"function_declaration", "generator_function_declaration"}:
            name = data[node.child_by_field_name("name").start_byte:node.child_by_field_name("name").end_byte].decode("utf-8", "replace")
            kind = "component" if name[:1].isupper() else ("hook" if name.startswith("use") and len(name) > 3 and name[3].isupper() else "function")
            add(name, kind, node, parent, exported)
            return
        if ntype in {"class_declaration", "abstract_class_declaration"}:
            name_node = node.child_by_field_name("name")
            if name_node is None and node.named_children:
                name_node = node.named_children[0]
            name = data[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace") if name_node else "class"
            add(name, "class", node, parent, exported)
            body = node.child_by_field_name("body")
            if body is not None:
                for child in body.named_children:
                    if child.type == "method_definition":
                        meth = child.child_by_field_name("name")
                        if meth is not None:
                            mname = data[meth.start_byte:meth.end_byte].decode("utf-8", "replace")
                            add(mname, "method", child, name, False)
            return
        if ntype in {"lexical_declaration", "variable_declaration"}:
            for child in node.named_children:
                if child.type != "variable_declarator":
                    continue
                name_node = child.child_by_field_name("name")
                value = child.child_by_field_name("value")
                if name_node is None or name_node.type not in {"identifier", "type_identifier"}:
                    continue
                name = data[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
                if name in {"React", "ReactDOM"}:
                    continue
                add(name, _js_kind_for_value(value, name, language), child, parent, exported)
            return
        if ntype == "interface_declaration":
            name_node = node.child_by_field_name("name")
            if name_node:
                add(data[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace"), "interface", node, parent, exported)
            return
        if ntype == "type_alias_declaration":
            name_node = node.child_by_field_name("name")
            if name_node:
                add(data[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace"), "type", node, parent, exported)
            return
        if ntype == "enum_declaration":
            name_node = node.child_by_field_name("name")
            if name_node:
                add(data[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace"), "enum", node, parent, exported)
            return
        if ntype == "ambient_declaration":
            for child in node.named_children:
                declaration(child, parent, exported)

    for child in result.root_node.named_children:
        declaration(child)
        if child.type not in {
            "import_statement", "export_statement", "comment",
            "function_declaration", "generator_function_declaration",
            "class_declaration", "abstract_class_declaration",
            "lexical_declaration", "variable_declaration",
            "interface_declaration", "type_alias_declaration", "enum_declaration",
            "ambient_declaration",
        }:
            text = data[child.start_byte:min(child.end_byte, child.start_byte + 60)].decode("utf-8", "replace")
            name = re.sub(r"\s+", " ", text).strip()[:50] or child.type
            add(name, "module", child, None, True)
    symbols.sort(key=lambda s: (s.start_byte, s.end_byte, s.name))
    return symbols


# --------------------------------------------------------------------------
# CSS and HTML


def css_symbols(data: bytes) -> list[Symbol]:
    result = tree(CSS, data)
    symbols: list[Symbol] = []
    for child in result.root_node.named_children:
        if child.type in {"rule_set", "at_rule", "keyframes_statement", "import_statement"}:
            head = data[child.start_byte:min(child.end_byte, child.start_byte + 160)].decode("utf-8", "replace")
            name = head.split("{", 1)[0].strip().replace("\n", " ")[:120] or child.type
            kind = "css-keyframes" if child.type == "keyframes_statement" or "@keyframes" in head else "css-rule"
            symbols.append(Symbol(
                name=name, kind=kind,
                start_line=child.start_point[0] + 1,
                end_line=child.end_point[0] + 1,
                start_byte=child.start_byte,
                end_byte=child.end_byte,
                parent=None,
                exported=True,
            ))
    return symbols


def css_imports(data: bytes, path: str, files: set[str]) -> tuple[list[Import], list[str]]:
    text = data.decode("utf-8", "replace")
    imports: list[Import] = []
    for match in re.finditer(r"@import\s+(?:url\()?['\"]([^'\"]+)['\"]", text):
        spec = match.group(1)
        line = text[: match.start()].count("\n") + 1
        resolved = _resolve_asset(spec, path, files)
        imports.append(Import(spec, "style", line, resolved, None, resolved is None))
    for match in re.finditer(r"url\(\s*['\"]?([^)'\"\s]+)['\"]?\s*\)", text):
        spec = match.group(1)
        if spec.startswith(("data:", "http:", "https:", "#")):
            continue
        line = text[: match.start()].count("\n") + 1
        resolved = _resolve_asset(spec, path, files)
        imports.append(Import(spec, "asset", line, resolved, None, resolved is None))
    imports.sort(key=lambda i: (i.line, i.kind, i.raw))
    return imports, []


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


def html_imports(data: bytes, path: str, files: set[str]) -> tuple[list[Import], list[str]]:
    text = data.decode("utf-8", "replace")
    imports: list[Import] = []
    for match in re.finditer(r"<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", text, re.I):
        spec = match.group(1)
        if spec.startswith(("http:", "https:", "//", "data:", "#")):
            continue
        line = text[: match.start()].count("\n") + 1
        resolved = _resolve_asset(spec, path, files)
        imports.append(Import(spec, "asset", line, resolved, None, resolved is None))
    imports.sort(key=lambda i: (i.line, i.kind, i.raw))
    return imports, []


def html_symbols(data: bytes) -> list[Symbol]:
    result = tree(HTML, data)
    symbols: list[Symbol] = []

    def tag_name(node) -> str:
        for child in node.children:
            if child.type == "tag_name":
                return data[child.start_byte:child.end_byte].decode("utf-8", "replace")
        return "element"

    def walk(node):
        for child in node.named_children:
            if child.type == "element":
                name = tag_name(child)
                if name in {"html", "head", "body"} and child.start_point[0] == 0:
                    walk(child)
                    continue
                symbols.append(Symbol(name=name, kind="html-element",
                                      start_line=child.start_point[0] + 1,
                                      end_line=child.end_point[0] + 1,
                                      start_byte=child.start_byte, end_byte=child.end_byte,
                                      parent=None, exported=True))
                walk(child)
            elif child.type in {"script_element", "style_element"}:
                name = "script" if child.type == "script_element" else "style"
                symbols.append(Symbol(name=name, kind="html-element",
                                      start_line=child.start_point[0] + 1,
                                      end_line=child.end_point[0] + 1,
                                      start_byte=child.start_byte, end_byte=child.end_byte,
                                      parent=None, exported=True))
                raw = next((c for c in child.named_children if c.type == "raw_text"), None)
                if raw is not None and raw.end_byte > raw.start_byte:
                    inner = data[raw.start_byte:raw.end_byte]
                    inner_symbols = js_symbols(inner, JAVASCRIPT) if name == "script" else css_symbols(inner)
                    for sym in inner_symbols:
                        symbols.append(Symbol(
                            name=sym.name, kind=sym.kind,
                            start_line=raw.start_point[0] + sym.start_line,
                            end_line=raw.start_point[0] + sym.end_line,
                            start_byte=raw.start_byte + sym.start_byte,
                            end_byte=raw.start_byte + sym.end_byte,
                            parent=name, exported=sym.exported,
                        ))
            else:
                walk(child)

    walk(result.root_node)
    symbols.sort(key=lambda s: (s.start_byte, s.end_byte, s.name))
    return symbols


# --------------------------------------------------------------------------
# Parsing and code-match comparison


def _css_parse_data(data: bytes) -> bytes:
    """Make Tailwind at-rules parseable without changing byte positions.

    tree-sitter-css 0.25 does not know ``@config`` (same length as
    ``@import``) and errors on it.  Replacing the keyword keeps offsets, line
    numbers and the directive value, so AST comparison still checks the value.
    """
    return data.replace(b"@config", b"@import")


def _close_braces(data: bytes) -> bytes:
    opens = data.count(b"{") - data.count(b"}")
    return data + b"\n" + b"}\n" * max(0, opens)


def _node_text(data: bytes, node) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", "replace")


DEFAULT_COMPARE_MODE = "ast"

DIRECTIVE_LANGUAGES = {PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}


def _normalise_directive_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _drop_positioned_separators(tokens: list[tuple]) -> list[tuple]:
    """Drop optional semicolons and trailing commas from positioned code tokens."""
    out: list[tuple] = []
    for index, token in enumerate(tokens):
        kind, value = token[0], token[1]
        if kind == "OP" and value == ";":
            continue
        if kind == "OP" and value == ",":
            nxt = tokens[index + 1] if index + 1 < len(tokens) else None
            if nxt is None or (nxt[0] == "OP" and nxt[1] in {")", "]", "}"}):
                continue
        out.append(token)
    return out


def _token_directive_anchor(
    code_tokens: list[tuple],
    end_positions: list,
    d_start,
    d_start_line: int,
    d_end_line: int,
) -> str:
    """Anchor a directive by its position in the normalised code token stream.

    Comments, optional semicolons and trailing commas are excluded from the
    token stream, so AST-equivalent edits on an anchored line do not move the
    anchor, while relocating a directive (even between identical lines) does.
    """
    if not code_tokens:
        return "file"
    idx = bisect.bisect_right(end_positions, d_start)
    same_line = False
    if idx > 0 and code_tokens[idx - 1][5] >= d_start_line:
        same_line = True
    elif idx < len(code_tokens) and code_tokens[idx][4] <= d_end_line:
        same_line = True
    if same_line:
        return f"inline:{idx}"
    if idx < len(code_tokens):
        return f"before:{idx}"
    return f"after:{idx}"


def _directive_kind(text: str, language: str, line: int) -> str | None:
    """Return the spec directive kind, or None for an ordinary comment."""
    stripped = text.strip()
    if language == PYTHON:
        if line == 1 and stripped.startswith("#!"):
            return "shebang"
        if line <= 2 and re.search(r"coding[:=]", stripped):
            return "encoding"
        body = stripped.lstrip("#").strip()
        if re.match(r"^(type:|noqa\b|pylint:|pyright:|mypy:|fmt:|isort:|pragma\b)", body):
            return "python-line"
        return None
    if stripped.startswith("//"):
        body = stripped[2:].lstrip()
        if body.startswith("@ts-") or re.match(
            r"^(eslint-(disable|enable)\b|prettier-ignore\b|@jsx\b)", body,
        ):
            return "js-line"
        return None
    if stripped.startswith("/*"):
        if re.match(r"^/\*\*\s*@jsx\b", stripped):
            return "js-block"
        if re.match(
            r"^/\*+\s*(eslint-(disable|enable)\b|prettier-ignore\b|istanbul\s+ignore\b)",
            stripped,
        ):
            return "js-block"
    return None


def directives(language: str, data: bytes) -> list[dict]:
    """Directive comments in source order, with text and a code anchor."""
    if language == PYTHON:
        return _python_directives(data)
    if language in DIRECTIVE_LANGUAGES:
        return _tree_directives(language, data)
    return []


def _python_directives(data: bytes) -> list[dict]:
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    code_tokens: list[tuple] = []
    raw_directives: list[tuple[str, str, int, int, tuple[int, int]]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                line_no = tok.start[0]
                kind = _directive_kind(tok.string, PYTHON, line_no)
                if kind is not None:
                    raw_directives.append((
                        kind,
                        _normalise_directive_text(tok.string),
                        line_no,
                        tok.end[0],
                        tok.start,
                    ))
                continue
            if tok.type in {
                tokenize.NEWLINE, tokenize.NL, tokenize.ENDMARKER,
                tokenize.ENCODING, tokenize.INDENT, tokenize.DEDENT,
            }:
                continue
            if tok.type == tokenize.OP:
                code_tokens.append(("OP", tok.string, tok.start, tok.end, tok.start[0], tok.end[0]))
            elif tok.type in {tokenize.NAME, tokenize.NUMBER, tokenize.STRING}:
                code_tokens.append((str(tok.type), "", tok.start, tok.end, tok.start[0], tok.end[0]))
            elif tok.type == tokenize.ERRORTOKEN and tok.string.strip():
                code_tokens.append(("ERRORTOKEN", tok.string, tok.start, tok.end, tok.start[0], tok.end[0]))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    if not raw_directives:
        return []
    code_tokens = _drop_positioned_separators(code_tokens)
    end_positions = [tok[3] for tok in code_tokens]
    found: list[dict] = []
    for kind, norm_text, start_line, end_line, start_pos in raw_directives:
        anchor = "header" if kind in {"shebang", "encoding"} else _token_directive_anchor(
            code_tokens, end_positions, start_pos, start_line, end_line,
        )
        found.append({
            "kind": kind,
            "text": norm_text,
            "anchor": anchor,
            "line": start_line,
        })
    return found


def _tree_directives(language: str, data: bytes) -> list[dict]:
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    result = tree(language, data)
    code_tokens: list[tuple] = []
    raw_directives: list[tuple[str, str, int, int, int]] = []

    def walk(node, in_for: bool = False):
        if node.type in {"comment", "html_comment", "line_comment", "block_comment"}:
            text = data[node.start_byte:node.end_byte].decode("utf-8", "replace")
            start_line = node.start_point[0] + 1
            end_line = node.end_point[0] + 1
            kind = _directive_kind(text, language, start_line)
            if kind is not None:
                raw_directives.append((
                    kind,
                    _normalise_directive_text(text),
                    start_line,
                    end_line,
                    node.start_byte,
                ))
            return
        if node.type == "string":
            code_tokens.append((
                "STRING", "", node.start_byte, node.end_byte,
                node.start_point[0] + 1, node.end_point[0] + 1,
            ))
            return
        if node.type == "jsx_text":
            text = re.sub(r"\s+", " ", data[node.start_byte:node.end_byte].decode("utf-8", "replace")).strip()
            if text:
                code_tokens.append((
                    "JSX_TEXT", "", node.start_byte, node.end_byte,
                    node.start_point[0] + 1, node.end_point[0] + 1,
                ))
            return
        child_for = in_for or node.type == "for_statement"
        if not node.children:
            if node.start_byte == node.end_byte:
                return
            text = data[node.start_byte:node.end_byte].decode("utf-8", "replace")
            if not text.strip():
                return
            start_line = node.start_point[0] + 1
            end_line = node.end_point[0] + 1
            if text == ";":
                if child_for:
                    code_tokens.append(("OP_FOR_SEMI", ";", node.start_byte, node.end_byte, start_line, end_line))
            elif text in {",", "(", ")", "[", "]", "{", "}", ".", ":", "=", "=>"}:
                code_tokens.append(("OP", text, node.start_byte, node.end_byte, start_line, end_line))
            else:
                code_tokens.append((node.type, "", node.start_byte, node.end_byte, start_line, end_line))
            return
        for child in node.children:
            walk(child, child_for)

    walk(result.root_node)
    if not raw_directives:
        return []
    code_tokens = _drop_positioned_separators(code_tokens)
    end_positions = [tok[3] for tok in code_tokens]
    found: list[dict] = []
    for kind, norm_text, start_line, end_line, start_byte in raw_directives:
        anchor = _token_directive_anchor(
            code_tokens, end_positions, start_byte, start_line, end_line,
        )
        found.append({
            "kind": kind,
            "text": norm_text,
            "anchor": anchor,
            "line": start_line,
        })
    return found


def directive_signature(items: list[dict]) -> tuple:
    return tuple((item.get("kind"), item.get("text"), item.get("anchor")) for item in items)


def compare_code(language: str, actual: bytes, expected: bytes,
                 mode: str = DEFAULT_COMPARE_MODE,
                 allow_container_closure: bool = False) -> bool:
    if language == HTML:
        return text_equal(actual, expected)
    if mode != "ast":
        raise ValueError(f"unsupported compare mode {mode!r}; only 'ast' is supported")
    return ast_equal(language, actual, expected, allow_container_closure)


def html_cut_candidates(data: bytes) -> dict[int, str | None]:
    """Return candidate 1-based cut lines -> container ('script'|'style'|None) for HTML."""
    offsets = [0]
    for index, byte in enumerate(data):
        if byte == 0x0A:
            offsets.append(index + 1)
    total = 0 if not data else data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    if total <= 1:
        return {}
    result = tree(HTML, data)
    candidates: dict[int, str | None] = {}

    def add_candidate(byte_offset: int, container: str | None) -> None:
        line = max(1, bisect.bisect_right(offsets, byte_offset))
        if 1 < line <= total:
            candidates.setdefault(line, container)

    regions: list[dict] = []

    def walk(node) -> None:
        for child in node.named_children:
            if child.type in {"element", "script_element", "style_element"}:
                add_candidate(child.start_byte, None)
            if child.type in {"script_element", "style_element"}:
                raw = next((c for c in child.named_children if c.type == "raw_text"), None)
                if raw is not None and raw.end_byte > raw.start_byte:
                    regions.append({
                        "kind": "script" if child.type == "script_element" else "style",
                        "start": raw.start_byte,
                        "end": raw.end_byte,
                    })
            walk(child)

    walk(result.root_node)

    nested_types = {
        "function_declaration", "lexical_declaration", "variable_declaration",
        "pair", "if_statement", "for_statement", "while_statement",
        "switch_statement", "try_statement", "class_declaration",
    }
    for region in regions:
        raw_bytes = data[region["start"]:region["end"]]
        inner_lang = JAVASCRIPT if region["kind"] == "script" else CSS
        try:
            inner = tree(inner_lang, raw_bytes)
        except ValueError:
            continue

        def walk_inner(node) -> None:
            for child in node.named_children:
                if child.type in {"comment", "html_comment"}:
                    continue
                if child.type in nested_types or node.type == inner.root_node.type:
                    add_candidate(region["start"] + child.start_byte, region["kind"])
                walk_inner(child)

        walk_inner(inner.root_node)

    return candidates


LEAF_TEXT_TYPES = {
    "identifier", "property_identifier", "type_identifier", "shorthand_property_identifier",
    "shorthand_property_identifier_pattern", "private_property_identifier", "statement_identifier",
    "number", "number_literal", "integer", "float", "predefined_type", "regex_pattern",
    "jsx_identifier", "tag_name", "attribute_name", "namespace_name", "function_name",
    "property_name", "class_name", "string_fragment", "string_content", "escape_sequence",
    "unit", "keyframes_name", "css_property_name",
}


def _canonical_node(language: str, data: bytes, node):
    ntype = node.type
    if ntype in {"comment", "html_comment", "line_comment", "block_comment"}:
        return None
    if ntype in {"parenthesized_expression"}:
        inner = [
            c for c in node.named_children
            if c.type not in {"comment", "html_comment", "line_comment", "block_comment"}
        ]
        if len(inner) == 1:
            return _canonical_node(language, data, inner[0])
    if ntype == "string":
        value = _string_value(node, data)
        raw_val = value if value is not None else _node_text(data, node)
        return ("string", _normalise_multiline_str(raw_val))
    if ntype == "template_string":
        has_sub = any(c.type == "template_substitution" for c in node.named_children)
        if not has_sub:
            value = _string_value(node, data)
            if value is not None:
                return ("string", _normalise_multiline_str(value))
        return ("template_string", tuple(_canonical_node(language, data, c) for c in node.named_children if c.type != "comment"))
    if ntype in {"jsx_text", "text"}:
        value = re.sub(r"\s+", " ", _node_text(data, node)).strip()
        if not value:
            return None
        return ("text", value)
    if ntype == "attribute":
        name = next((c for c in node.named_children if c.type == "attribute_name"), None)
        value = next((c for c in node.named_children if c.type in {"quoted_attribute_value", "attribute_value"}), None)
        name_text = _node_text(data, name) if name is not None else ""
        value_text = _node_text(data, value).strip("'\"") if value is not None else ""
        return ("attribute", name_text, value_text)
    if ntype == "element":
        start = next((c for c in node.named_children if c.type == "start_tag"), None)
        tag = ""
        attrs = []
        if start is not None:
            for c in start.named_children:
                if c.type == "tag_name":
                    tag = _node_text(data, c)
                elif c.type == "attribute":
                    attrs.append(_canonical_node(language, data, c))
        attrs.sort()
        children = tuple(x for x in (_canonical_node(language, data, c) for c in node.named_children
                                     if c.type not in {"start_tag", "end_tag"}) if x is not None)
        return ("element", tag, tuple(attrs), children)
    if len(node.named_children) == 0:
        if ntype in LEAF_TEXT_TYPES:
            text_val = _node_text(data, node)
            if ntype in {"string_fragment", "string_content"}:
                text_val = _normalise_multiline_str(text_val)
            return (ntype, text_val)
        if ntype in {"string_value"}:
            return ("string", _normalise_multiline_str(_node_text(data, node).strip("'\"")))
        return (ntype,)
    children = tuple(
        x for x in (_canonical_node(language, data, c) for c in node.named_children
                    if c.type not in {"comment", "html_comment", "line_comment", "block_comment"})
        if x is not None
    )
    op_node = node.child_by_field_name("operator")
    if op_node is not None and not op_node.is_named:
        return (ntype, _node_text(data, op_node), children)
    if not children:
        return (ntype,)
    return (ntype, children)


def canonical_ast(language: str, data: bytes, allow_container_closure: bool = False):
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if language == CSS:
        data = _css_parse_data(data)
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"} and allow_container_closure:
        try:
            if tree(language, data).root_node.has_error:
                data = _close_braces(data)
        except Exception:
            data = _close_braces(data)
    try:
        result = tree(language, data)
    except ValueError:
        return None
    if result.root_node.has_error:
        return None
    return _canonical_node(language, data, result.root_node)


def _first_ts_error_line(node) -> int | None:
    if node.type == "ERROR" or getattr(node, "is_missing", False):
        return node.start_point[0] + 1
    if not getattr(node, "has_error", False):
        return None
    for child in node.children:
        found = _first_ts_error_line(child)
        if found is not None:
            return found
    return node.start_point[0] + 1


def _ts_non_comment_children(node) -> list:
    return [
        c for c in node.named_children
        if c.type not in {"comment", "html_comment", "line_comment", "block_comment"}
    ]


def _descend_ts_diff(language: str, a_data: bytes, e_data: bytes, a_node, e_node) -> str | None:
    a_kids = _ts_non_comment_children(a_node)
    e_kids = _ts_non_comment_children(e_node)
    for ak, ek in zip(a_kids, e_kids):
        if _canonical_node(language, a_data, ak) == _canonical_node(language, e_data, ek):
            continue
        if ak.type == ek.type and _ts_non_comment_children(ak) and _ts_non_comment_children(ek):
            nested = _descend_ts_diff(language, a_data, e_data, ak, ek)
            if nested is not None:
                return nested
        return f"in {ak.type.replace('_', ' ')} at line {ak.start_point[0] + 1}"
    if len(a_kids) < len(e_kids):
        after_line = (a_kids[-1].end_point[0] + 1) if a_kids else (a_node.start_point[0] + 1)
        return f"missing {e_kids[len(a_kids)].type.replace('_', ' ')} after line {after_line}"
    if len(a_kids) > len(e_kids):
        extra = a_kids[len(e_kids)]
        return f"unexpected {extra.type.replace('_', ' ')} at line {extra.start_point[0] + 1}"
    return None


def ast_diff_detail(
    language: str,
    actual: bytes,
    expected: bytes,
    allow_container_closure: bool = False,
) -> str | None:
    """Return a language-aware AST mismatch description with an accurate line number."""
    if language == PYTHON:
        return python_ast_diff_detail(actual, expected)
    if language not in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx", CSS}:
        return None
    a_data = actual.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    e_data = expected.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if language == CSS:
        a_data = _css_parse_data(a_data)
        e_data = _css_parse_data(e_data)
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"} and allow_container_closure:
        try:
            if tree(language, a_data).root_node.has_error:
                a_data = _close_braces(a_data)
            if tree(language, e_data).root_node.has_error:
                e_data = _close_braces(e_data)
        except Exception:
            pass
    try:
        a_tree = tree(language, a_data)
        e_tree = tree(language, e_data)
    except ValueError:
        return None
    if a_tree.root_node.has_error:
        err_line = _first_ts_error_line(a_tree.root_node) or 1
        return f"syntax error at line {err_line}"
    if e_tree.root_node.has_error:
        return "AST differs"
    return _descend_ts_diff(language, a_data, e_data, a_tree.root_node, e_tree.root_node) or "AST differs"


def ast_equal(language: str, actual: bytes, expected: bytes,
              allow_container_closure: bool = False) -> bool:
    if language == PYTHON:
        return python_ast_equal(actual, expected)
    left = canonical_ast(language, actual, allow_container_closure)
    right = canonical_ast(language, expected, allow_container_closure)
    return left is not None and left == right


def ast_prefix_equal(language: str, actual: bytes, expected: bytes,
                     allow_container_closure: bool = False) -> bool:
    """Return True if ``actual`` starts with the canonical AST statements of ``expected``."""
    if language == PYTHON:
        return python_ast_prefix_equal(actual, expected)
    right = canonical_ast(language, expected, allow_container_closure)
    if right is None:
        return False

    def _matches(left) -> bool:
        if left is None:
            return False
        if left == right:
            return True
        if (
            isinstance(left, tuple) and len(left) == 2
            and isinstance(right, tuple) and len(right) == 2
            and left[0] == right[0]
            and isinstance(left[1], tuple) and isinstance(right[1], tuple)
        ):
            n = len(right[1])
            return len(left[1]) >= n and left[1][:n] == right[1]
        return False

    left = canonical_ast(language, actual, allow_container_closure)
    if _matches(left):
        return True
    # Fallback when a later slice has an incomplete syntax error: try cutting at expected line count.
    act_lines = actual.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    exp_line_count = len(expected.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"))
    if 0 < exp_line_count <= len(act_lines):
        cut_bytes = b"\n".join(act_lines[:exp_line_count])
        if _matches(canonical_ast(language, cut_bytes, allow_container_closure)):
            return True
    return False


def module_imports(language: str, data: bytes, path: str, files: set[str],
                   aliases: list[tuple[str, str]] | None = None) -> tuple[list[Import], list[str]]:
    if language == PYTHON:
        return python_imports(data, path, files)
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
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        return js_symbols(data, language)
    if language == CSS:
        return css_symbols(data)
    if language == HTML:
        return html_symbols(data)
    return []


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments outside strings, plus trailing commas."""
    out: list[str] = []
    i = 0
    in_string = False
    quote = ""
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < len(text):
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                in_string = False
            i += 1
            continue
        if ch in {"'", '"'}:
            in_string = True
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            i += 2
            while i + 1 < len(text) and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    stripped = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", stripped)


def module_aliases(language: str, data: bytes) -> list[tuple[str, str]]:
    if language not in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        return []
    text = _strip_jsonc(data.decode("utf-8", "replace"))
    try:
        config = json.loads(text)
    except ValueError:
        return []
    options = config.get("compilerOptions") or {}
    base = options.get("baseUrl") or "."
    paths = options.get("paths") or {}
    aliases = []
    for pattern, targets in paths.items():
        if not isinstance(targets, list) or not targets:
            continue
        target = str(targets[0])
        combined = posixpath.normpath(posixpath.join(base, target))
        aliases.append((pattern, combined))
    return aliases


def parse_status(language: str, data: bytes, allow_container_closure: bool = False) -> dict:
    if language in {PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, "jsx", HTML, CSS}:
        ok, meta = parse_ok(data, language, allow_container_closure)
        return {"ok": ok, **meta}
    return {"ok": True, "skipped": True}
