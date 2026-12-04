"""CSS symbol, import, and parse preprocessing helpers."""

from __future__ import annotations

import re

from .common import CSS, Import, Symbol, _resolve_asset, tree


def _css_parse_data(data: bytes) -> bytes:
    """Make Tailwind at-rules parseable without changing byte positions.

    tree-sitter-css 0.25 does not know ``@config`` (same length as
    ``@import``) and errors on it.  Replacing the keyword keeps offsets, line
    numbers and the directive value, so AST comparison still checks the value.
    """
    return data.replace(b"@config", b"@import")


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
