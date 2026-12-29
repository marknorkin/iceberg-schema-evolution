import json
import re
from collections.abc import Iterable, Iterator

from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder
from pyiceberg.transforms import VoidTransform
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


def print_visual_diff(console: Console, identifier: IcebergIdentifier, diff):
    """
    Dispatcher: Routes the visualizer to the correct logic based on diff type.

    Every name and value shown comes from the schema files or the target catalog, so each one goes through _data
    (control characters made visible, Rich markup escaped): reviewers approve this output, and a value such as
    "[green]..." or an ANSI escape sequence must not restyle or forge it.
    """
    name = _data(_shown_name(identifier.path))
    if isinstance(diff, TableDiff):
        console.print(Panel(f"[bold cyan]TABLE UPDATE:[/bold cyan] {name}", expand=False))
        _print_table_diff(console, diff)
    elif isinstance(diff, DatabaseDiff):
        console.print(Panel(f"[bold cyan]DATABASE UPDATE:[/bold cyan] {name}", expand=False))
        _print_property_changes(console, "Property Changes", diff)
    else:
        console.print(f"[bold red]Unknown diff type for {name}[/bold red]")
        return
    console.print("")  # Spacing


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

    _print_definition_part(
        console,
        "Columns",
        ("Column", "Type", "Nullability", "Comment"),
        (
            (
                _shown_name(path),
                describe_type(f.field_type),
                _nullability(f.required),
                "" if f.doc is None else _quoted(f.doc),
            )
            for path, f in _all_fields(desired.schema.fields)
        ),
    )
    _print_partition_spec(console, "Partitioning", desired.schema, desired.partition_spec)
    _print_sort_order(console, "Sort order", desired.schema, desired.sort_order)


def _print_partition_spec(console: Console, title: str, schema: Schema, spec: PartitionSpec):
    names = _names_by_id(schema)
    _print_definition_part(
        console,
        title,
        ("Partition field", "Source column", "Transform"),
        (
            (_shown_name((f.name,)), _source(names, f.source_id), f.transform)
            for f in spec.fields
            # Format v1 keeps a removed partition field as "void". The diff ignores it too.
            if not isinstance(f.transform, VoidTransform)
        ),
    )


def _print_sort_order(console: Console, title: str, schema: Schema, order: SortOrder):
    names = _names_by_id(schema)
    _print_definition_part(
        console,
        title,
        ("Source column", "Transform", "Direction", "Null order"),
        ((_source(names, f.source_id), f.transform, f.direction, f.null_order) for f in order.fields),
    )


def _names_by_id(schema: Schema) -> dict[int, str]:
    return {field.field_id: _shown_name(path) for path, field in _all_fields(schema.fields)}


def _source(names: dict[int, str], field_id: int) -> str:
    return names.get(field_id, f"<unknown field id {field_id}>")


def _nullability(required: bool) -> str:
    return "Required" if required else "Optional"


def _all_fields(
    fields: Iterable[NestedField], parent: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], NestedField]]:
    """Each column, followed by the fields nested in it: the type text does not show their nullability or comment."""
    for field in fields:
        path = (*parent, field.name)
        yield path, field
        match field.field_type:
            case StructType() as struct:
                yield from _all_fields(struct.fields, path)
            case ListType() as list_type:
                yield from _all_fields((list_type.element_field,), path)
            case MapType() as map_type:
                yield from _all_fields((map_type.key_field, map_type.value_field), path)


def _print_definition_part(console: Console, title: str, headers: tuple[str, ...], rows: Iterable[tuple]):
    """A table with the rows, or "<title>: none"."""
    rows = list(rows)
    if not rows:
        console.print(f"{title}: none")
        return
    table = _exact_table(title, headers, "bold green")
    for row in rows:
        table.add_row(*(_data(value) for value in row))
    console.print(table)


def _exact_table(title: str, headers: tuple[str, ...], header_style: str) -> Table:
    """An empty table that shows each value in full."""
    # The lines between rows show whether the next line is a new row or the rest of a value that wraps.
    table = Table(title=title, show_header=True, header_style=header_style, show_lines=True)
    for header in headers:
        # "fold": by default Rich cuts off a long word that does not fit, and the reviewer must see the full value.
        table.add_column(header, overflow="fold")
    return table


def _print_property_changes(console: Console, title: str, diff: DatabaseDiff | TableDiff):
    if not diff.properties_to_set and not diff.properties_to_remove:
        return
    table = _exact_table(title, ("Property", "Change"), "bold magenta")
    for prop in diff.properties_to_remove:
        table.add_row(_data(_quoted(prop)), "[red]REMOVED[/red]")
    for prop, val in diff.properties_to_set.items():
        table.add_row(_data(_quoted(prop)), f"[green]SET[/green] {_data(_quoted(val))}")
    console.print(table)


def _print_table_diff(console: Console, diff: TableDiff):
    """
    Renders changes to a Table (Schema, Partitioning, Properties).
    """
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
        _print_column_changes(console, diff)
        for change in diff.schema_diff.unsupported_changes:
            console.print(f"[bold red]✗ {_data(change)} (not supported in place: apply fails)[/bold red]")

    # 2. Partition Changes
    if diff.partition_spec_changed:
        console.print("[bold yellow]⚠️  Partition Spec Update Detected[/bold yellow]")
        _print_partition_spec(console, "Current partitioning", diff.current_schema, diff.current_partition_spec)
        _print_partition_spec(console, "New partitioning", diff.desired_schema, diff.desired_partition_spec)

    # 3. Sort Order Changes
    if diff.sort_order_changed:
        console.print(
            "[bold yellow]⚠️  Sort Order Difference Detected[/bold yellow] "
            "(apply leaves the target order unchanged; to change it, run ALTER TABLE ... WRITE ORDERED BY in Spark)"
        )
        _print_sort_order(console, "Current sort order", diff.current_schema, diff.current_sort_order)
        _print_sort_order(console, "Desired sort order", diff.desired_schema, diff.desired_sort_order)

    # 4. Property Changes
    _print_property_changes(console, "Table Properties", diff)


def _print_column_changes(console: Console, diff: TableDiff):
    table = _exact_table("Schema Evolution", ("Column", "Action", "Details"), "bold yellow")

    # Add. The fields nested in a new column get their own rows, as in the CREATE output.
    added = [((col.name,), col) for col in diff.schema_diff.columns_to_add] + diff.schema_diff.nested_columns_to_add
    for column_path, col in added:
        for path, field in _all_fields((col,), column_path[:-1]):
            details = [describe_type(field.field_type), _nullability(field.required)]
            if field.doc is not None:
                details.append(f"Comment {_quoted(field.doc)}")
            table.add_row(_data(_shown_name(path)), "[green]ADD[/green]", _data(", ".join(details)))

    # The diff names dropped and altered columns by their dotted path. The current schema, where a dotted name is
    # unique, tells the column "a.b" from the field b in a.
    current_fields = diff.current_schema.fields if diff.current_schema else ()
    paths = {".".join(path): path for path, _ in _all_fields(current_fields)}

    def shown_column(dotted: str) -> str:
        return _data(_shown_name(paths.get(dotted, (dotted,))))

    # Drop
    for column in diff.schema_diff.columns_to_drop:
        table.add_row(shown_column(column), "[red]DROP[/red]", "-")

    # Alter
    for alter in diff.schema_diff.columns_to_alter:
        details = []
        if "desired" in alter:
            details.append(f"Type -> {describe_type(alter['desired'])}")
        if "required" in alter:
            details.append(f"Nullability -> {_nullability(alter['required'])}")
        if "doc" in alter:
            # PyIceberg reads doc=None as "not given", so apply cannot remove a comment.
            removed = "none (apply leaves the current comment unchanged)"
            details.append(f"Comment -> {removed if alter['doc'] is None else _quoted(alter['doc'])}")
        table.add_row(shown_column(alter["column"]), "[yellow]ALTER[/yellow]", _data(", ".join(details)))

    console.print(table)


def _shown_name(path: Iterable[str]) -> str:
    """
    qualified_name for the plan output, with each space as an escape, because Rich hides spaces where a line wraps.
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
