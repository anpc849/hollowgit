"""Directive comment extraction and token-anchored signature matching."""

from __future__ import annotations

import bisect
import io
import re
import tokenize

from .common import C, CPP, JAVASCRIPT, PYTHON, TSX, TYPESCRIPT, tree


DIRECTIVE_LANGUAGES = {C, CPP, PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}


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
    if language in {C, CPP}:
        if stripped.startswith("//"):
            body = stripped[2:].lstrip()
            if re.match(
                r"^(NOLINT(?:NEXTLINE|BEGIN|END)?\b|clang-format\s+(?:off|on)\b|LCOV_EXCL_\w+\b)",
                body,
            ):
                return "c-line"
            return None
        if stripped.startswith("/*"):
            if re.match(
                r"^/\*+\s*(?:NOLINT(?:NEXTLINE|BEGIN|END)?\b|clang-format\s+(?:off|on)\b|LCOV_EXCL_\w+\b|fallthrough\b)",
                stripped,
                re.I,
            ):
                return "c-block"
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
        if node.type in {"string", "string_literal", "raw_string_literal"}:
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
