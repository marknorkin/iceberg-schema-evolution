"""
What a report shows, without how it looks. The terminal and the Markdown renderer get the same report.

Each text is one line of data for a person: hidden properties are already left out, and names and values are already in
quotes where that is needed. A renderer only escapes the text for its output.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Marked:
    """A cell that starts with a colored word, such as ADD."""

    word: str
    style: str
    text: str = ""


@dataclass(frozen=True)
class Heading:
    label: str
    name: str
    style: str


@dataclass(frozen=True)
class Line:
    text: str
    style: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Table:
    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str | Marked, ...], ...]
    style: str


Block = Heading | Line | Table


@dataclass(frozen=True)
class Row:
    """One line of a tree: a namespace (depth 0), a table in it, or a column or a property."""

    depth: int
    name: str
    action: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Group:
    title: str
    rows: tuple[Row, ...]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Report:
    headline: str
    header: tuple[tuple[str, str], ...]
    groups: tuple[Group, ...]
    other_changes: str
    details: tuple[Block, ...]
