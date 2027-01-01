import re

from iceberg_schema_evolution.display import visible
from iceberg_schema_evolution.plan.report.model import Block, Heading, Line, Marked, Report, Table

# The lines before it are a short summary without names of tables or columns, for a page with a size limit such as a CI
# job summary. No data can forge this line, because markdown_text escapes the "<".
END_OF_SUMMARY = "<!-- end of summary -->"

_HTML = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "|": "&#124;"}
_SPECIAL = re.compile(r"[!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~]")
_PLAIN = frozenset("\"',/;%?")  # no meaning in Markdown on their own


def markdown_text(value: str) -> str:
    """Data as literal text: a Markdown viewer shows exactly visible(value), also inside a table."""

    def escaped(match: re.Match[str]) -> str:
        c = match[0]
        return c if c in _PLAIN else _HTML.get(c, f"\\{c}")

    return _SPECIAL.sub(escaped, visible(value))


def render_markdown(report: Report) -> str:
    """The full report. It is never shortened."""
    lines = ["# Schema change report", "", f"**{markdown_text(report.headline)}**", ""]
    lines += [f"- {label}: {markdown_text(value)}" for label, value in report.header]
    lines += [f"- Other changes: {markdown_text(report.other_changes)}", "", END_OF_SUMMARY, ""]
    for group in report.groups:
        lines += [f"## {markdown_text(group.title)}", ""]
        for row in group.rows:
            action = f" **{markdown_text(row.action)}**" if row.action else ""
            detail = f" {markdown_text(row.detail)}" if row.detail else ""
            lines.append(f"{'  ' * row.depth}- {markdown_text(row.name)}{action}{detail}")
        lines.append("")
        for note in group.notes:
            lines += [markdown_text(note), ""]
    if report.details:
        lines += ["## DETAILS", ""]
    elif not report.groups:
        lines += ["No changes detected.", ""]
    for block in report.details:
        lines += [*_block(block), ""]
    return "\n".join(lines)


def _block(block: Block) -> list[str]:
    match block:
        case Heading():
            return [f"### {block.label} {markdown_text(block.name)}"]
        case Line():
            text = markdown_text(block.text)
            return [
                (f"**{text}**" if block.style else text) + (f" {markdown_text(block.detail)}" if block.detail else "")
            ]
        case Table():
            rows = [block.headers, ("---",) * len(block.headers), *(map(_cell, row) for row in block.rows)]
            return [f"**{block.title}**", "", *(f"| {' | '.join(row)} |" for row in rows)]


def _cell(cell: str | Marked) -> str:
    if isinstance(cell, Marked):
        return f"**{cell.word}**" + (f" {markdown_text(cell.text)}" if cell.text else "")
    return markdown_text(cell)
