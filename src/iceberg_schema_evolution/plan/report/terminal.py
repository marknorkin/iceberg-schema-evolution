from rich.console import Console
from rich.panel import Panel
from rich.table import Table as RichTable

from iceberg_schema_evolution.display import as_markup_text
from iceberg_schema_evolution.plan.report.model import Block, Group, Heading, Line, Marked, Report, Table


def print_report(console: Console, report: Report) -> None:
    """The destructive changes come first. Every text of the report goes through as_markup_text."""
    if report.groups:
        console.print(f"[bold red]{as_markup_text(report.headline)}[/bold red]")
        for label, value in report.header:
            _print_line(console, f"{label}: {as_markup_text(value)}")
        for group in report.groups:
            _print_group(console, group)
        _print_line(console, f"\nOther changes: {as_markup_text(report.other_changes)}\n")
    print_blocks(console, report.details)
    if not report.groups and not report.details:
        console.print("[dim]No changes detected.[/dim]")


def print_blocks(console: Console, blocks: tuple[Block, ...] | list[Block]) -> None:
    for block in blocks:
        match block:
            case Heading():
                console.print("")
                console.print(
                    Panel(f"[{block.style}]{block.label}[/{block.style}] {as_markup_text(block.name)}", expand=False)
                )
            case Line():
                text = as_markup_text(block.text)
                detail = f" {as_markup_text(block.detail)}" if block.detail else ""
                console.print(f"[{block.style}]{text}[/{block.style}]{detail}" if block.style else text + detail)
            case Table():
                console.print(_table(block))
    if blocks:
        console.print("")


def _print_group(console: Console, group: Group) -> None:
    _print_line(console, f"\n[bold]{as_markup_text(group.title)}[/bold]")
    for row in group.rows:
        action = f"  [red]{as_markup_text(row.action)}[/red]" if row.action else ""
        detail = f"  {as_markup_text(row.detail)}" if row.detail else ""
        _print_line(console, f"{'  ' * (row.depth + 1)}{as_markup_text(row.name)}{action}{detail}")
    for note in group.notes:
        _print_line(console, f"  [dim]{as_markup_text(note)}[/dim]")


def _print_line(console: Console, markup: str) -> None:
    # soft_wrap: the terminal wraps a long line, so a copied or logged line stays whole.
    console.print(markup, soft_wrap=True)


def _table(table: Table) -> RichTable:
    """A table that shows each value in full."""
    # The lines between rows show whether the next line is a new row or the rest of a value that wraps.
    rich_table = RichTable(title=table.title, show_header=True, header_style=table.style, show_lines=True)
    for header in table.headers:
        # "fold": by default Rich cuts off a long word that does not fit, and the reviewer must see the full value.
        rich_table.add_column(header, overflow="fold")
    for row in table.rows:
        rich_table.add_row(*(_cell(cell) for cell in row))
    return rich_table


def _cell(cell: str | Marked) -> str:
    if isinstance(cell, Marked):
        return f"[{cell.style}]{cell.word}[/{cell.style}]" + (f" {as_markup_text(cell.text)}" if cell.text else "")
    return as_markup_text(cell)
