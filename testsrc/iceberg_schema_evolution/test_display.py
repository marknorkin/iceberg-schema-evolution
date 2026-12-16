import pytest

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
    assert as_markup_text("[red]x[/red]\x1b") == "\\[red]x\\[/red]\\x1b"
