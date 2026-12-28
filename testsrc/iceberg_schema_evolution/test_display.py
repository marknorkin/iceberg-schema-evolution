import io
import itertools

import pytest
from rich.console import Console
from rich.table import Table
from rich.text import Text

from iceberg_schema_evolution.display import as_markup_text, visible


@pytest.mark.parametrize(
    "value, shown",
    [
        ("plain text, ünïcödé ✅", "plain text, ünïcödé ✅"),
        ("a\x1b[1A\x1b[2Kb", "a\\x1b[1A\\x1b[2Kb"),  # cursor up, erase line
        ("\r\x07\x00\x7f", "\\x0d\\x07\\x00\\x7f"),
        ("a\tb", "a\\x09b"),
        ("evil‮txt.exe", "evil\\u202etxt.exe"),  # right-to-left override
        ("zero​width", "zero\\u200bwidth"),
        ("\U000e0041", "\\U000e0041"),  # a tag character
        ("line\nbreak", "line\\x0abreak"),
        (42, "42"),
    ],
)
def test_visible_shows_control_characters(value, shown):
    assert visible(value) == shown


def test_visible_keeps_line_breaks_only_in_multiline_text():
    assert visible("a\nb\x1b", multiline=True) == "a\nb\\x1b"


def test_as_markup_text_escapes_markup_after_making_controls_visible():
    text = Text.from_markup(as_markup_text("[red]x[/red]\x1b"))
    assert text.plain == "[red]x[/red]\\x1b"
    assert not [span for span in text.spans if span.start != span.end]


@pytest.mark.parametrize("value", ["plain text", "s3://bucket/a-b_c.d", "decimal(10, 2)", "a]b", "C:\\dir\\file", ""])
def test_as_markup_text_does_not_change_a_value_without_markup_syntax(value):
    assert as_markup_text(value) == value


# Every string of up to 5 of these characters: complete and partial tags, and backslashes in each position.
_VALUES = ["".join(chars) for n in range(6) for chars in itertools.product("\\[]/ab", repeat=n)]


@pytest.mark.parametrize(
    "before, after, shown_before, shown_after",
    [
        ("", "", "", ""),
        ("[green]", "[/green]", "", ""),
        ("[green]", "[/]", "", ""),
        ("[bold red]✗ ", " (apply fails)[/bold red]", "✗ ", " (apply fails)"),
        ("[green]SET[/green] '", "'", "SET '", "'"),
        ("x", "red] y", "x", "red] y"),
        ("[bold]", "[/bold]]", "", "]"),
    ],
)
def test_as_markup_text_shows_the_value_literally(before, after, shown_before, shown_after):
    wrong = [
        value
        for value in _VALUES
        if Text.from_markup(f"{before}{as_markup_text(value)}{after}").plain
        != f"{shown_before}{visible(value)}{shown_after}"
    ]
    assert wrong == []


def test_as_markup_text_keeps_the_style_on_the_whole_value_and_nothing_else():
    for value in _VALUES:
        text = Text.from_markup(f"<[green]{as_markup_text(value)}[/green]>")
        styled = [(span.start, span.end, span.style) for span in text.spans if span.start != span.end]
        assert styled == ([(1, 1 + len(value), "green")] if value else []), value


def test_as_markup_text_shows_two_adjacent_values_literally():
    values = [value for value in _VALUES if len(value) <= 3]
    for first, second in itertools.product(values, repeat=2):
        assert Text.from_markup(as_markup_text(first) + as_markup_text(second)).plain == first + second


def test_console_prints_the_value_literally_in_a_line_and_in_a_table_cell():
    values = [value for value in _VALUES if len(value) == 4]
    out = io.StringIO()
    console = Console(file=out, width=200, emoji=False)
    table = Table(box=None, show_header=False, padding=0)
    for value in values:
        console.print(f"[green]{as_markup_text(value)}[/green]|")
        table.add_row(f"[green]{as_markup_text(value)}[/green]|")
    console.print(table)
    assert [line.rstrip() for line in out.getvalue().splitlines()] == [f"{value}|" for value in values] * 2
