"""HTML import, symbol, and slice cut-point extraction."""

from __future__ import annotations

import bisect
import re

from .common import CSS, HTML, JAVASCRIPT, Import, Symbol, _resolve_asset, tree
from .css import css_symbols
from .js_ts_jsx_tsx import js_symbols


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
                symbols.append(Symbol(
                    name=name, kind="html-element",
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    start_byte=child.start_byte, end_byte=child.end_byte,
                    parent=None, exported=True,
                ))
                walk(child)
            elif child.type in {"script_element", "style_element"}:
                name = "script" if child.type == "script_element" else "style"
                symbols.append(Symbol(
                    name=name, kind="html-element",
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    start_byte=child.start_byte, end_byte=child.end_byte,
                    parent=None, exported=True,
                ))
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
