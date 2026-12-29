import json
import re
from collections.abc import Iterable, Iterator

from pyiceberg.schema import Schema
from pyiceberg.types import ListType, MapType, NestedField, StructType
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from iceberg_schema_evolution.display import as_markup_text
from iceberg_schema_evolution.models import (
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    qualified_name,
)
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff, describe_type


def print_visual_diff(console: Console, resource_name: str, diff):
    """
    Dispatcher: Routes the visualizer to the correct logic based on diff type.

    Every name and value shown comes from the schema files or the target catalog, so each one goes through _data
    (control characters made visible, Rich markup escaped): reviewers approve this output, and a value such as
    "[green]..." or an ANSI escape sequence must not restyle or forge it.
    """
    if isinstance(diff, TableDiff):
        _print_table_diff(console, resource_name, diff)
    elif isinstance(diff, DatabaseDiff):
        _print_database_diff(console, resource_name, diff)
    else:
        console.print(f"[bold red]Unknown diff type for {_data(resource_name)}[/bold red]")


def print_create(console: Console, identifier: IcebergIdentifier, desired: IcebergMetadata):
    """
    Shows a database or table that the plan creates, with everything that apply sends to the target catalog.
    A CREATE has no diff, because there is no current state. As above, every name and value goes through _data.
    """
    name = _data(_shown_name(identifier.path))
    if desired.resource_type == IcebergSupportedObjectType.NAMESPACE:
        console.print(Panel(f"[bold green]DATABASE CREATE:[/bold green] {name}", expand=False))
    else:
        console.print(Panel(f"[bold green]TABLE CREATE:[/bold green] {name}", expand=False))
        _print_table_definition(console, desired)

    properties = ((_quoted(key), _quoted(value)) for key, value in sorted(desired.properties.items()))
    _print_definition_part(console, "Properties", ("Property", "Value"), properties)
    console.print("")  # Spacing


def _print_table_definition(console: Console, desired: IcebergMetadata):
    if desired.format_version is not None:
        console.print(f"Format version: {_data(desired.format_version)}")

    fields = list(_all_fields(desired.schema))
    names = {field.field_id: _shown_name(path) for path, field in fields}

    def source(field_id: int) -> str:
        return names.get(field_id, f"<unknown field id {field_id}>")

    _print_definition_part(
        console,
        "Columns",
        ("Column", "Type", "Nullability", "Comment"),
        (
            (
                _shown_name(path),
                describe_type(f.field_type),
                "Required" if f.required else "Optional",
                "" if f.doc is None else _quoted(f.doc),
            )
            for path, f in fields
        ),
    )
    _print_definition_part(
        console,
        "Partitioning",
        ("Partition field", "Source column", "Transform"),
        ((_shown_name((f.name,)), source(f.source_id), f.transform) for f in desired.partition_spec.fields),
    )
    _print_definition_part(
        console,
        "Sort order",
        ("Source column", "Transform", "Direction", "Null order"),
        ((source(f.source_id), f.transform, f.direction, f.null_order) for f in desired.sort_order.fields),
    )


def _all_fields(schema: Schema) -> Iterator[tuple[tuple[str, ...], NestedField]]:
    """Each column, followed by the fields nested in it: the type text does not show their nullability or comment."""

    def walk(parent: tuple[str, ...], fields: Iterable[NestedField]):
        for field in fields:
            path = (*parent, field.name)
            yield path, field
            match field.field_type:
                case StructType() as struct:
                    yield from walk(path, struct.fields)
                case ListType() as list_type:
                    yield from walk(path, (list_type.element_field,))
                case MapType() as map_type:
                    yield from walk(path, (map_type.key_field, map_type.value_field))

    return walk((), schema.fields)


def _print_definition_part(console: Console, title: str, headers: tuple[str, ...], rows: Iterable[tuple]):
    """A table with the rows, or "<title>: none"."""
    rows = list(rows)
    if not rows:
        console.print(f"{title}: none")
        return
    # The lines between rows show whether the next line is a new row or the rest of a value that wraps.
    table = Table(title=title, show_header=True, header_style="bold green", show_lines=True)
    for header in headers:
        # "fold": by default Rich cuts off a long word that does not fit, and the reviewer must see the full value.
        table.add_column(header, overflow="fold")
    for row in rows:
        table.add_row(*(_data(value) for value in row))
    console.print(table)


def _print_database_diff(console: Console, db_name: str, diff: DatabaseDiff):
    """
    Renders changes to a Namespace (Database).
    """
    # 1. Header
    console.print(Panel(f"[bold cyan]DATABASE UPDATE:[/bold cyan] {_data(db_name)}", expand=False))

    # 2. Properties Table
    if diff.properties_to_set or diff.properties_to_remove:
        table = Table(title="Property Changes", show_header=True, header_style="bold magenta")
        table.add_column("Property", style="dim")
        table.add_column("Change", justify="left")

        # A. Removed Properties
        for prop in diff.properties_to_remove:
            table.add_row(_data(prop), "[red]REMOVED[/red]")

        # B. Set/Updated Properties
        for prop, val in diff.properties_to_set.items():
            table.add_row(_data(prop), f"[green]SET[/green] '{_data(val)}'")

        console.print(table)

    console.print("")  # Spacing


def _print_table_diff(console: Console, table_name: str, diff: TableDiff):
    """
    Renders changes to a Table (Schema, Partitioning, Properties).
    """
    console.print(Panel(f"[bold cyan]TABLE UPDATE:[/bold cyan] {_data(table_name)}", expand=False))

    # 0. Format version
    if diff.format_version_changed:
        change = _data(f"v{diff.current_format_version} -> v{diff.desired_format_version}")
        if diff.is_format_downgrade:
            console.print(f"[bold red]✗ Format Version {change}: no downgrades (apply fails)[/bold red]")
        else:
            console.print(
                f"[bold yellow]⚠️  Format Version Upgrade {change}[/bold yellow] "
                "(irreversible; requires --allow-format-upgrade)"
            )

    # 1. Schema Changes
    if diff.schema_diff.has_changes():
        schema_table = Table(title="Schema Evolution", show_header=True, header_style="bold yellow")
        schema_table.add_column("Column", style="bold")
        schema_table.add_column("Action", justify="center")
        schema_table.add_column("Details")

        # Add
        for col in diff.schema_diff.columns_to_add:
            schema_table.add_row(_data(col.name), "[green]ADD[/green]", _data(describe_type(col.field_type)))
        for path, col in diff.schema_diff.nested_columns_to_add:
            schema_table.add_row(_data(".".join(path)), "[green]ADD[/green]", _data(describe_type(col.field_type)))

        # Drop
        for col in diff.schema_diff.columns_to_drop:
            schema_table.add_row(_data(col), "[red]DROP[/red]", "-")

        # Alter
        for alter in diff.schema_diff.columns_to_alter:
            details = []
            if "desired" in alter:
                details.append(f"Type -> {describe_type(alter['desired'])}")
            if "required" in alter:
                req_str = "Required" if alter["required"] else "Optional"
                details.append(f"Nullability -> {req_str}")
            if "doc" in alter:
                details.append("Doc updated")

            schema_table.add_row(_data(alter["column"]), "[yellow]ALTER[/yellow]", _data(", ".join(details)))

        console.print(schema_table)
        for change in diff.schema_diff.unsupported_changes:
            console.print(f"[bold red]✗ {_data(change)} (not supported in place: apply fails)[/bold red]")

    # 2. Partition Changes
    if diff.partition_spec_changed:
        console.print("[bold yellow]⚠️  Partition Spec Update Detected[/bold yellow]")
        # (Optional) You could print the old vs new spec here if desired

    # 3. Sort Order Changes
    if diff.sort_order_changed:
        console.print(
            "[bold yellow]⚠️  Sort Order Update Detected[/bold yellow] (Only applied via Spark SQL if critical)"
        )

    # 4. Property Changes
    if diff.properties_to_set or diff.properties_to_remove:
        prop_table = Table(title="Table Properties", show_header=True, header_style="bold magenta")
        prop_table.add_column("Property", style="dim")
        prop_table.add_column("Value")

        for prop in diff.properties_to_remove:
            prop_table.add_row(_data(prop), "[red]REMOVED[/red]")

        for prop, val in diff.properties_to_set.items():
            prop_table.add_row(_data(prop), f"[green]{_data(val)}[/green]")

        console.print(prop_table)

    console.print("")  # Spacing


def _shown_name(path: Iterable[str]) -> str:
    """
    qualified_name for the CREATE output, with each space as an escape, because Rich hides spaces where a line wraps.
    A part with a space is in quotes, and its backslashes are doubled: a typed "\\u0020" then looks different. The plan
    file keeps qualified_name. The result still needs _data.
    """

    def shown(part: str) -> str:
        if " " not in part:
            return qualified_name((part,))
        return '"' + part.replace("\\", "\\\\").replace('"', '""').replace(" ", "\\u0020") + '"'

    return ".".join(shown(part) for part in path)


def _quoted(text: str) -> str:
    """
    Free text as a JSON string, so that two different texts do not look the same: the quotes show spaces at the ends,
    and a tab differs from a typed "\\t". Each repeated space is an escape, because Rich hides spaces where a line
    wraps. Non-printable characters are JSON escapes too, so _data, which the result still needs, does not change them.
    """
    shown = "".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in json.dumps(text, ensure_ascii=False))
    return re.sub("(?<= ) ", r"\\u0020", shown)


def _data(value) -> str:
    """A data value as literal, single-line text inside Rich markup."""
    return as_markup_text(value)
