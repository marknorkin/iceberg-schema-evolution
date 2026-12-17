from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from iceberg_schema_evolution.display import as_markup_text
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


def _data(value) -> str:
    """A data value as literal, single-line text inside Rich markup."""
    return as_markup_text(value)
