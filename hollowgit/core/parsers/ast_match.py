"""Parse status checks, tree-sitter AST canonicalisation, equality, and diff reporting."""

from __future__ import annotations

import re

from .c_cpp import C_CPP_LANGUAGES, c_cpp_canonical_node, c_cpp_closure_candidates
from .common import (
    C,
    CPP,
    CSS,
    HTML,
    JAVASCRIPT,
    PYTHON,
    TSX,
    TYPESCRIPT,
    _close_braces,
    _node_text,
    _normalise_multiline_str,
    text_equal,
    tree,
)
from .css import _css_parse_data
from .js_ts_jsx_tsx import _string_value
from .python import python_ast_diff_detail, python_ast_equal, python_ast_prefix_equal


DEFAULT_COMPARE_MODE = "ast"

LEAF_TEXT_TYPES = {
    "identifier", "property_identifier", "type_identifier", "shorthand_property_identifier",
    "shorthand_property_identifier_pattern", "private_property_identifier", "statement_identifier",
    "number", "number_literal", "integer", "float", "predefined_type", "regex_pattern",
    "jsx_identifier", "tag_name", "attribute_name", "namespace_name", "function_name",
    "property_name", "class_name", "string_fragment", "string_content", "escape_sequence",
    "unit", "keyframes_name", "css_property_name",
    # C / C++ leaf tokens
    "primitive_type", "type_qualifier", "storage_class_specifier", "access_specifier",
    "virtual_specifier", "field_identifier", "namespace_identifier", "destructor_name",
    "operator_name", "character", "raw_string_content", "system_lib_string",
    "preproc_directive", "preproc_arg", "null",
}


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
    if allow_container_closure and language in C_CPP_LANGUAGES:
        for candidate in c_cpp_closure_candidates(data):
            result2 = tree(language, candidate)
            if not result2.root_node.has_error:
                return True, {"synthetic_closure": True}
    return False, {"reason": "parse_error"}


def parse_status(language: str, data: bytes, allow_container_closure: bool = False) -> dict:
    if language in {C, CPP, PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, "jsx", HTML, CSS}:
        ok, meta = parse_ok(data, language, allow_container_closure)
        return {"ok": ok, **meta}
    return {"ok": True, "skipped": True}


def compare_code(language: str, actual: bytes, expected: bytes,
                 mode: str = DEFAULT_COMPARE_MODE,
                 allow_container_closure: bool = False) -> bool:
    if language == HTML:
        return text_equal(actual, expected)
    if mode != "ast":
        raise ValueError(f"unsupported compare mode {mode!r}; only 'ast' is supported")
    return ast_equal(language, actual, expected, allow_container_closure)


def _canonical_node(language: str, data: bytes, node):
    ntype = node.type
    if ntype in {"comment", "html_comment", "line_comment", "block_comment"}:
        return None
    handled, c_cpp_val = c_cpp_canonical_node(language, data, node, _canonical_node)
    if handled:
        return c_cpp_val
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


def _apply_container_closure(language: str, data: bytes) -> bytes:
    if language in {JAVASCRIPT, TYPESCRIPT, TSX, "jsx"}:
        try:
            if tree(language, data).root_node.has_error:
                return _close_braces(data)
        except Exception:
            return _close_braces(data)
        return data
    if language in C_CPP_LANGUAGES:
        try:
            if not tree(language, data).root_node.has_error:
                return data
        except Exception:
            pass
        for candidate in c_cpp_closure_candidates(data):
            try:
                if not tree(language, candidate).root_node.has_error:
                    return candidate
            except Exception:
                continue
    return data


def canonical_ast(language: str, data: bytes, allow_container_closure: bool = False):
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if language == CSS:
        data = _css_parse_data(data)
    if allow_container_closure:
        data = _apply_container_closure(language, data)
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
    if language not in {C, CPP, JAVASCRIPT, TYPESCRIPT, TSX, "jsx", CSS}:
        return None
    a_data = actual.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    e_data = expected.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if language == CSS:
        a_data = _css_parse_data(a_data)
        e_data = _css_parse_data(e_data)
    if allow_container_closure:
        a_data = _apply_container_closure(language, a_data)
        e_data = _apply_container_closure(language, e_data)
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


def _tuple_prefix_match(left, right) -> bool:
    if left is None:
        return False
    if left == right:
        return True
    if (
        isinstance(left, tuple) and isinstance(right, tuple)
        and len(left) == len(right) and len(left) >= 2
        and left[:-1] == right[:-1]
        and isinstance(left[-1], tuple) and isinstance(right[-1], tuple)
    ):
        left_kids = left[-1]
        right_kids = right[-1]
        n = len(right_kids)
        if len(left_kids) < n:
            return False
        if left_kids[:n] == right_kids:
            return True
        if n >= 1 and left_kids[: n - 1] == right_kids[: n - 1]:
            return _tuple_prefix_match(left_kids[n - 1], right_kids[n - 1])
    return False


def ast_prefix_equal(language: str, actual: bytes, expected: bytes,
                     allow_container_closure: bool = False) -> bool:
    """Return True if ``actual`` starts with the canonical AST statements of ``expected``."""
    if language == PYTHON:
        return python_ast_prefix_equal(actual, expected)
    right = canonical_ast(language, expected, allow_container_closure)
    if right is None:
        return False

    left = canonical_ast(language, actual, allow_container_closure)
    if _tuple_prefix_match(left, right):
        return True
    # Fallback when a later slice has an incomplete syntax error: try cutting at expected line count.
    act_lines = actual.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    exp_line_count = len(expected.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"))
    if 0 < exp_line_count <= len(act_lines):
        cut_bytes = b"\n".join(act_lines[:exp_line_count])
        if _tuple_prefix_match(canonical_ast(language, cut_bytes, allow_container_closure), right):
            return True
    return False
