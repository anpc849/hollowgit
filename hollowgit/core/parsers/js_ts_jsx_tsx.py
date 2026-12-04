"""JavaScript, JSX, TypeScript, and TSX import, alias, and symbol extraction."""

from __future__ import annotations

import json
import posixpath
import re

from .common import JAVASCRIPT, TSX, TYPESCRIPT, Import, Symbol, _walk_named, tree


JS_EXTENSIONS = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".css", ".svg", ".png"]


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


def js_module_aliases(data: bytes) -> list[tuple[str, str]]:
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
