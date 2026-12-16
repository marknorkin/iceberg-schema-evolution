"""
Showing data on the terminal. Names, values and exception text come from the schema files and the target catalog, and
reviewers approve the plan the tool prints, so data must never be able to restyle or rewrite that output: neither
through Rich markup nor through terminal control sequences (ESC/CSI cursor movement and line erasing, bidi overrides,
zero-width characters, ...), which Rich passes through to the terminal.
"""

from rich.markup import escape

# Kept as they are in multi-line text such as an exception message or a traceback.
_LINE_BREAKS = frozenset("\n")


def visible(value, *, multiline: bool = False) -> str:
    """str(value) with every non-printable character (except a space, and line breaks when multiline) shown as an
    escape such as \\x1b or \\u202e, so the terminal prints it instead of acting on it."""
    allowed = _LINE_BREAKS if multiline else frozenset()
    return "".join(c if c.isprintable() or c == " " or c in allowed else _escaped(c) for c in str(value))


def as_markup_text(value, *, multiline: bool = False) -> str:
    """A data value to interpolate into a Rich markup string: control characters visible, markup escaped."""
    return escape(visible(value, multiline=multiline))


def _escaped(c: str) -> str:
    code = ord(c)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"
