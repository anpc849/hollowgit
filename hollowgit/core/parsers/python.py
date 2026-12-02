"""Python AST matching, diff diagnostics, symbol extraction, and import resolution."""

from __future__ import annotations

import ast

from .common import PYTHON, Import, Symbol, _normalise_multiline_str, tree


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
