"""
Showing data on the terminal. Names, values and exception text come from the schema files and the target catalog, and
reviewers approve the plan the tool prints, so data must never be able to restyle or rewrite that output: neither
through Rich markup nor through terminal control sequences (ESC/CSI cursor movement and line erasing, bidi overrides,
zero-width characters, ...), which Rich passes through to the terminal.
"""

import re

# Kept as they are in multi-line text such as an exception message or a traceback.
_LINE_BREAKS = frozenset("\n")

# Rich gives a meaning to a "[" and to the backslashes directly before a "[". The "[" can also come after the value.
# The lookbehind makes a match start only at the start of a run of backslashes: the time stays linear for a long run.
_MARKUP_SYNTAX = re.compile(r"(?<!\\)(?:(\\*)\[|(\\+)\Z)")
# A style tag around nothing. It has no effect on the output, but it separates a value from the text that follows it.
_EMPTY_TAG = "[none][/none]"


def visible(value, *, multiline: bool = False) -> str:
    """str(value) with every non-printable character (except a space, and line breaks when multiline) shown as an
    escape such as \\x1b or \\u202e, so the terminal prints it instead of acting on it."""
    allowed = _LINE_BREAKS if multiline else frozenset()
    return "".join(c if c.isprintable() or c == " " or c in allowed else _escaped(c) for c in str(value))


def as_markup_text(value, *, multiline: bool = False) -> str:
    """A data value to interpolate into a Rich markup string: control characters visible, markup escaped.

    The console shows exactly visible(value), whatever text or tag comes after the value. rich.markup.escape does not
    do this: it loses some backslashes, and a value that ends with a backslash can turn the next tag into text."""
    return _MARKUP_SYNTAX.sub(_literal, visible(value, multiline=multiline))


def _literal(match: re.Match[str]) -> str:
    """Before a tag, Rich shows each pair of backslashes as one. A "[" directly before a tag cannot start a tag."""
    backslashes = match[1] or match[2]
    escaped = backslashes * 2 + _EMPTY_TAG if backslashes else ""
    return escaped if match[2] else f"{escaped}[{_EMPTY_TAG}"


def _escaped(c: str) -> str:
    code = ord(c)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"
