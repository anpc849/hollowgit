"""C and C++ symbol extraction, #include resolution, container closure, and AST helpers."""

from __future__ import annotations

import posixpath
import re

from .common import C, CPP, Import, Symbol, _node_text, _normalise_multiline_str, tree


C_CPP_LANGUAGES = {C, CPP}

_INCLUDE_ROOTS = ("include", "inc", "src", "headers", "lib")

_DECL_SPECIFIER_KEYWORDS = {
    "virtual", "inline", "constexpr", "consteval", "constinit",
    "friend", "explicit", "static", "extern", "mutable",
    "thread_local", "register", "const", "volatile", "restrict",
}

_SIZED_TYPE_KEYWORDS = {"unsigned", "signed", "long", "short"}

_LAMBDA_CAPTURE_TOKENS = {"&", "=", "...", "this", "*"}

_PREPROC_OPEN_RE = re.compile(rb"^[ \t]*#[ \t]*(?:if|ifdef|ifndef)\b", re.M)
_PREPROC_CLOSE_RE = re.compile(rb"^[ \t]*#[ \t]*endif\b", re.M)


def _normalise_include_path(path: str) -> str | None:
    cleaned = posixpath.normpath(path.replace("\\", "/"))
    if cleaned in {"", "."} or cleaned.startswith("../") or cleaned.startswith("/"):
        return None
    return cleaned


def resolve_c_include(
    spec: str,
    importer: str,
    files: set[str],
    *,
    is_system: bool = False,
) -> str | None:
    """Resolve a C/C++ ``#include`` target to a repository path, or None if external."""
    raw = spec.strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        return None

    candidates: list[str] = []
    base = posixpath.dirname(importer)

    if not is_system:
        rel = _normalise_include_path(posixpath.join(base, raw))
        if rel:
            candidates.append(rel)

    root_cand = _normalise_include_path(raw)
    if root_cand and root_cand not in candidates:
        candidates.append(root_cand)

    if root_cand:
        for inc_dir in _INCLUDE_ROOTS:
            cand = _normalise_include_path(posixpath.join(inc_dir, root_cand))
            if cand and cand not in candidates:
                candidates.append(cand)

        # Walk up ancestor directories of the importer (useful in monorepos/subprojects).
        cur = base
        while cur:
            for prefix in (cur, posixpath.join(cur, "include"), posixpath.join(cur, "inc"), posixpath.join(cur, "src")):
                cand = _normalise_include_path(posixpath.join(prefix, root_cand))
                if cand and cand not in candidates:
                    candidates.append(cand)
            parent = posixpath.dirname(cur)
            if parent == cur:
                break
            cur = parent

    for cand in candidates:
        if cand in files:
            return cand

    # Fallback: unique repo-wide suffix match for non-system or path-qualified includes.
    if root_cand and (not is_system or "/" in root_cand):
        suffix = "/" + root_cand
        matches = [f for f in files if f == root_cand or f.endswith(suffix)]
        if len(matches) == 1:
            return matches[0]
    return None


def _include_string_text(node, data: bytes) -> str:
    if node.type == "system_lib_string":
        text = _node_text(data, node).strip()
        if text.startswith("<") and text.endswith(">"):
            return text[1:-1].strip()
        return text
    if node.type == "string_literal":
        parts = [
            _node_text(data, child)
            for child in node.named_children
            if child.type in {"string_content", "escape_sequence"}
        ]
        if parts:
            return "".join(parts)
        text = _node_text(data, node).strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            return text[1:-1]
        return text
    return ""


def c_cpp_imports(
    data: bytes,
    path: str,
    files: set[str],
    language: str,
) -> tuple[list[Import], list[str]]:
    lang = language if language in C_CPP_LANGUAGES else C
    result = tree(lang, data)
    imports: list[Import] = []
    warnings: list[str] = ["parse_error"] if result.root_node.has_error else []
    seen: set[tuple[int, str, str]] = set()

    def walk(node) -> None:
        if node.type == "preproc_include":
            path_node = node.child_by_field_name("path")
            if path_node is None:
                path_node = next(
                    (c for c in node.named_children if c.type in {"string_literal", "system_lib_string"}),
                    None,
                )
            if path_node is not None:
                is_system = path_node.type == "system_lib_string"
                spec = _include_string_text(path_node, data)
                if spec:
                    line = node.start_point[0] + 1
                    kind = "system-include" if is_system else "include"
                    key = (line, spec, kind)
                    if key not in seen:
                        seen.add(key)
                        resolved = resolve_c_include(spec, path, files, is_system=is_system)
                        imports.append(Import(spec, kind, line, resolved, None, resolved is None))
            return
        for child in node.named_children:
            walk(child)

    walk(result.root_node)
    imports.sort(key=lambda i: (i.line, i.kind, i.raw))
    return imports, warnings


def _declarator_name(node, data: bytes) -> tuple[str | None, bool]:
    """Return ``(symbol_name, is_function_declarator)`` from a C/C++ declarator subtree."""
    if node is None:
        return None, False
    is_func = False
    cur = node
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        ntype = cur.type
        if ntype in {
            "identifier", "field_identifier", "type_identifier",
            "namespace_identifier", "destructor_name", "operator_name",
        }:
            return _node_text(data, cur).strip(), is_func
        if ntype == "qualified_identifier":
            return _node_text(data, cur).strip(), is_func
        if ntype == "function_declarator":
            is_func = True
            cur = cur.child_by_field_name("declarator")
            continue
        if ntype in {
            "pointer_declarator", "reference_declarator", "array_declarator",
            "parenthesized_declarator", "attributed_declarator", "init_declarator",
        }:
            cur = cur.child_by_field_name("declarator")
            continue
        # Fallback: inspect first declarator/identifier named child.
        nxt = cur.child_by_field_name("declarator") or cur.child_by_field_name("name")
        if nxt is not None:
            cur = nxt
            continue
        break
    return None, is_func


def _type_specifier_name(node, data: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(data, name_node).strip()
    for child in node.named_children:
        if child.type in {"type_identifier", "namespace_identifier", "nested_namespace_specifier"}:
            return _node_text(data, child).strip()
    return None


def c_cpp_symbols(data: bytes, language: str) -> list[Symbol]:
    lang = language if language in C_CPP_LANGUAGES else C
    result = tree(lang, data)
    symbols: list[Symbol] = []

    def add(name: str | None, kind: str, node, parent: str | None, exported: bool,
            start_node=None) -> Symbol | None:
        if not name:
            return None
        origin = start_node or node
        sym = Symbol(
            name=name,
            kind=kind,
            start_line=origin.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            start_byte=origin.start_byte,
            end_byte=node.end_byte,
            parent=parent,
            exported=exported,
        )
        symbols.append(sym)
        return sym

    def walk_block(nodes, parent: str | None = None, parent_kind: str | None = None,
                   exported: bool = True, wrapper_start=None) -> None:
        for node in nodes:
            ntype = node.type
            start_origin = wrapper_start

            # Descend transparently through preprocessor guards and extern "C" blocks.
            if ntype in {"preproc_ifdef", "preproc_if", "preproc_elif", "preproc_else"}:
                walk_block(node.named_children, parent=parent, parent_kind=parent_kind, exported=exported)
                continue
            if ntype == "linkage_specification":
                body = node.child_by_field_name("body")
                if body is not None:
                    if body.type == "declaration_list":
                        walk_block(body.named_children, parent=parent, parent_kind=parent_kind, exported=exported)
                    else:
                        walk_block([body], parent=parent, parent_kind=parent_kind, exported=exported, wrapper_start=node)
                continue
            if ntype == "template_declaration":
                inner = [c for c in node.named_children if c.type != "template_parameter_list"]
                walk_block(inner, parent=parent, parent_kind=parent_kind, exported=exported, wrapper_start=start_origin or node)
                continue

            if ntype == "namespace_definition":
                ns_name = _type_specifier_name(node, data) or "(anonymous)"
                add(ns_name, "namespace", node, parent, exported, start_node=start_origin)
                body = node.child_by_field_name("body")
                if body is not None:
                    walk_block(body.named_children, parent=ns_name, parent_kind="namespace", exported=False)
                continue

            if ntype == "function_definition":
                decl = node.child_by_field_name("declarator")
                name, _ = _declarator_name(decl, data)
                kind = "method" if parent_kind in {"class", "struct", "union"} else "function"
                add(name, kind, node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype in {"class_specifier", "struct_specifier", "union_specifier"}:
                body = node.child_by_field_name("body")
                if body is None:
                    continue
                name = _type_specifier_name(node, data)
                kind = ntype.split("_", 1)[0]
                if name:
                    add(name, kind, node, parent, exported and parent is None, start_node=start_origin)
                    walk_block(body.named_children, parent=name, parent_kind=kind, exported=False)
                continue

            if ntype == "enum_specifier":
                body = node.child_by_field_name("body")
                if body is None:
                    continue
                name = _type_specifier_name(node, data)
                add(name, "enum", node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype == "type_definition":
                decl = node.child_by_field_name("declarator")
                name, _ = _declarator_name(decl, data)
                if not name:
                    type_ids = [c for c in node.named_children if c.type == "type_identifier"]
                    if type_ids:
                        name = _node_text(data, type_ids[-1]).strip()
                add(name, "type", node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype == "alias_declaration":
                name_node = node.child_by_field_name("name")
                name = _node_text(data, name_node).strip() if name_node is not None else None
                add(name, "type", node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype == "concept_definition":
                name_node = node.child_by_field_name("name")
                name = _node_text(data, name_node).strip() if name_node is not None else None
                add(name, "concept", node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype in {"preproc_def", "preproc_function_def"}:
                name_node = node.child_by_field_name("name")
                name = _node_text(data, name_node).strip() if name_node is not None else None
                add(name, "macro", node, parent, exported and parent is None, start_node=start_origin)
                continue

            if ntype == "declaration" and parent_kind not in {"class", "struct", "union"}:
                # Top-level (or namespace-level) declarations: struct/class/enum definitions,
                # function prototypes, or global variables.
                handled_type = False
                for child in node.named_children:
                    if child.type in {"class_specifier", "struct_specifier", "union_specifier", "enum_specifier"}:
                        if child.child_by_field_name("body") is not None:
                            walk_block([child], parent=parent, parent_kind=parent_kind, exported=exported, wrapper_start=start_origin or node)
                            handled_type = True
                decl = node.child_by_field_name("declarator")
                if decl is not None:
                    name, is_func = _declarator_name(decl, data)
                    kind = "function" if is_func else "variable"
                    add(name, kind, node, parent, exported and parent is None, start_node=start_origin)
                elif not handled_type:
                    continue
                continue

    walk_block(result.root_node.named_children)
    symbols.sort(key=lambda s: (s.start_byte, s.end_byte, s.name))
    return symbols


def c_cpp_closure_candidates(data: bytes) -> list[bytes]:
    """Generate synthetic closing suffixes for incomplete C/C++ container prefixes."""
    opens = max(0, data.count(b"{") - data.count(b"}"))
    unclosed_ifs = max(0, len(_PREPROC_OPEN_RE.findall(data)) - len(_PREPROC_CLOSE_RE.findall(data)))
    endifs = b"\n#endif\n" * unclosed_ifs
    if opens == 0 and unclosed_ifs == 0:
        return []
    candidates: list[bytes] = []
    if opens == 0:
        candidates.append(data + endifs)
        return candidates
    candidates.append(data + b"\n" + b"}\n" * opens + endifs)
    candidates.append(data + b"\n" + b"}\n" * (opens - 1) + b"};\n" + endifs)
    candidates.append(data + b"\n" + b"};\n" * opens + endifs)
    return candidates


def c_cpp_canonical_node(language: str, data: bytes, node, canonicalize):
    """Canonicalise C/C++ AST nodes that carry semantically significant unnamed tokens.

    Returns ``(True, canonical_tuple)`` when handled, or ``(False, None)`` to fall
    back to the generic tree-sitter canonicaliser.
    """
    if language not in C_CPP_LANGUAGES:
        return False, None

    ntype = node.type

    if ntype == "preproc_arg":
        return True, ("preproc_arg", _node_text(data, node).strip())

    if ntype == "preproc_ifdef":
        directive = next(
            (_node_text(data, c) for c in node.children if not c.is_named and _node_text(data, c) in {"#ifdef", "#ifndef"}),
            "#ifdef",
        )
        children = tuple(
            x for x in (canonicalize(language, data, c) for c in node.named_children)
            if x is not None
        )
        return True, (ntype, directive, children)

    if ntype == "sized_type_specifier":
        modifiers = tuple(
            _node_text(data, c)
            for c in node.children
            if not c.is_named and _node_text(data, c) in _SIZED_TYPE_KEYWORDS
        )
        children = tuple(
            x for x in (canonicalize(language, data, c) for c in node.named_children)
            if x is not None
        )
        return True, (ntype, modifiers, children)

    if ntype == "update_expression":
        op_node = node.child_by_field_name("operator")
        arg_node = node.child_by_field_name("argument")
        if op_node is not None and arg_node is not None:
            pos = "prefix" if op_node.start_byte < arg_node.start_byte else "postfix"
            arg_canon = canonicalize(language, data, arg_node)
            return True, (ntype, pos, _node_text(data, op_node), (arg_canon,))

    if ntype in {"reference_declarator", "abstract_reference_declarator"}:
        ref_tok = next(
            (_node_text(data, c) for c in node.children if not c.is_named and _node_text(data, c) in {"&", "&&"}),
            "&",
        )
        children = tuple(
            x for x in (canonicalize(language, data, c) for c in node.named_children)
            if x is not None
        )
        return True, (ntype, ref_tok, children)

    if ntype == "lambda_capture_specifier":
        items = []
        for child in node.children:
            if child.is_named:
                c = canonicalize(language, data, child)
                if c is not None:
                    items.append(c)
            else:
                tok = _node_text(data, child)
                if tok in _LAMBDA_CAPTURE_TOKENS:
                    items.append(("tok", tok))
        return True, (ntype, tuple(items))

    if ntype == "raw_string_literal":
        content = next((c for c in node.named_children if c.type == "raw_string_content"), None)
        raw_val = _node_text(data, content) if content is not None else _node_text(data, node)
        return True, ("raw_string_literal", _normalise_multiline_str(raw_val))

    if ntype in {"function_definition", "field_declaration", "declaration"}:
        specs = tuple(
            _node_text(data, c)
            for c in node.children
            if not c.is_named and _node_text(data, c) in _DECL_SPECIFIER_KEYWORDS
        )
        if specs:
            children = tuple(
                x for x in (canonicalize(language, data, c) for c in node.named_children)
                if x is not None
            )
            return True, (ntype, specs, children)

    return False, None
