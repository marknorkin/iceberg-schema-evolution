"""
The full definition of each new object and the exact changes of each update, as blocks of a report.

Every name and value comes from the schema files or the target catalog. Reviewers approve this output, so two different
values must never look the same: names go through shown_name, and free text goes through quoted.
"""

import json
import re
from collections.abc import Iterable, Iterator

from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder
from pyiceberg.transforms import VoidTransform
from pyiceberg.types import ListType, MapType, NestedField, StructType

from iceberg_schema_evolution.models import (
    IcebergIdentifier,
    IcebergMetadata,
    IcebergSupportedObjectType,
    hidden_property_count,
    qualified_name,
    shown_properties,
)
from iceberg_schema_evolution.plan.diff.db_diff import DatabaseDiff
from iceberg_schema_evolution.plan.diff.table_diff import TableDiff, describe_type
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.report.model import Block, Heading, Line, Marked, Table


def object_details(plan: EvolutionPlan) -> list[Block]:
    """The full definition of an object to create, or the exact changes of an update."""
    match plan.action:
        case PlanAction.CREATE:
            return create_details(plan.identifier, plan.desired_metadata)
        case PlanAction.UPDATE:
            hidden = hidden_property_count(plan.current_metadata.properties) if plan.current_metadata else 0
            return update_details(plan.identifier, plan.table_diff or plan.database_diff, hidden)
        case _:
            return []


def update_details(identifier: IcebergIdentifier, diff: TableDiff | DatabaseDiff, hidden: int = 0) -> list[Block]:
    name = shown_name(identifier.path)
    if isinstance(diff, TableDiff):
        blocks = [Heading("TABLE UPDATE:", name, "bold cyan"), *_table_changes(diff)]
    else:
        blocks = [Heading("DATABASE UPDATE:", name, "bold cyan"), *_property_changes("Property Changes", diff)]
    if hidden:
        blocks.append(Line(f"{sensitive_properties(hidden)} preserved (not shown)"))
    return blocks


def sensitive_properties(count: int) -> str:
    return f"{count} sensitive {'property' if count == 1 else 'properties'}"


def create_details(identifier: IcebergIdentifier, desired: IcebergMetadata) -> list[Block]:
    """
    Everything that apply sends to the target catalog for a new database or table, except for the hidden properties.
    A CREATE has no diff, because there is no current state.
    """
    name = shown_name(identifier.path)
    if desired.resource_type == IcebergSupportedObjectType.NAMESPACE:
        blocks: list[Block] = [Heading("DATABASE CREATE:", name, "bold green")]
    else:
        blocks = [Heading("TABLE CREATE:", name, "bold green"), *_table_definition(desired)]

    properties = ((quoted(key), quoted(value)) for key, value in sorted(shown_properties(desired.properties).items()))
    blocks.append(_definition_part("Properties", ("Property", "Value"), properties))
    if hidden := hidden_property_count(desired.properties):
        blocks.append(
            Line(
                f"apply sets {sensitive_properties(hidden)} that this report does not show. A change to their names or "
                f"values does not make this plan stale, if the number stays {hidden}.",
                "bold yellow",
            )
        )
    return blocks


def _table_definition(desired: IcebergMetadata) -> Iterator[Block]:
    if desired.format_version is not None:
        yield Line(f"Format version: {desired.format_version}")

    yield _definition_part(
        "Columns",
        ("Column", "Type", "Nullability", "Comment"),
        (
            (
                shown_name(path),
                describe_type(f.field_type),
                nullability(f.required),
                "" if f.doc is None else quoted(f.doc),
            )
            for path, f in all_fields(desired.schema.fields)
        ),
    )
    yield _partition_spec("Partitioning", desired.schema, desired.partition_spec)
    yield _sort_order("Sort order", desired.schema, desired.sort_order)


def _partition_spec(title: str, schema: Schema, spec: PartitionSpec) -> Block:
    names = _names_by_id(schema)
    return _definition_part(
        title,
        ("Partition field", "Source column", "Transform"),
        (
            (shown_name((f.name,)), _source(names, f.source_id), str(f.transform))
            for f in spec.fields
            # Format v1 keeps a removed partition field as "void". The diff ignores it too.
            if not isinstance(f.transform, VoidTransform)
        ),
    )


def _sort_order(title: str, schema: Schema, order: SortOrder) -> Block:
    names = _names_by_id(schema)
    return _definition_part(
        title,
        ("Source column", "Transform", "Direction", "Null order"),
        ((_source(names, f.source_id), str(f.transform), str(f.direction), str(f.null_order)) for f in order.fields),
    )


def _names_by_id(schema: Schema) -> dict[int, str]:
    return {field.field_id: shown_name(path) for path, field in all_fields(schema.fields)}


def _source(names: dict[int, str], field_id: int) -> str:
    return names.get(field_id, f"<unknown field id {field_id}>")


def nullability(required: bool) -> str:
    return "Required" if required else "Optional"


def all_fields(
    fields: Iterable[NestedField], parent: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], NestedField]]:
    """Each column, followed by the fields nested in it: the type text does not show their nullability or comment."""
    for field in fields:
        path = (*parent, field.name)
        yield path, field
        match field.field_type:
            case StructType() as struct:
                yield from all_fields(struct.fields, path)
            case ListType() as list_type:
                yield from all_fields((list_type.element_field,), path)
            case MapType() as map_type:
                yield from all_fields((map_type.key_field, map_type.value_field), path)


def _definition_part(title: str, headers: tuple[str, ...], rows: Iterable[tuple[str, ...]]) -> Block:
    """A table with the rows, or "<title>: none"."""
    rows = tuple(rows)
    return Table(title, headers, rows, "bold green") if rows else Line(f"{title}: none")


def _property_changes(title: str, diff: DatabaseDiff | TableDiff) -> Iterator[Block]:
    rows = [(quoted(prop), Marked("REMOVED", "red")) for prop in diff.properties_to_remove]
    rows += [(quoted(prop), Marked("SET", "green", quoted(val))) for prop, val in diff.properties_to_set.items()]
    if rows:
        yield Table(title, ("Property", "Change"), tuple(rows), "bold magenta")


def _table_changes(diff: TableDiff) -> Iterator[Block]:
    # 0. Format version
    if diff.format_version_changed:
        change = f"v{diff.current_format_version} -> v{diff.desired_format_version}"
        if diff.is_format_downgrade:
            yield Line(f"✗ Format Version {change}: no downgrades (apply fails)", "bold red")
        else:
            yield Line(
                f"⚠️  Format Version Upgrade {change}",
                "bold yellow",
                "(irreversible; requires --allow-format-upgrade)",
            )

    # 1. Schema Changes
    if diff.schema_diff.has_changes():
        yield _column_changes(diff)
        for change in diff.schema_diff.unsupported_changes:
            yield Line(f"✗ {change} (not supported in place: apply fails)", "bold red")

    # 2. Partition Changes
    if diff.partition_spec_changed:
        yield Line("⚠️  Partition Spec Update Detected", "bold yellow")
        yield _partition_spec("Current partitioning", diff.current_schema, diff.current_partition_spec)
        yield _partition_spec("New partitioning", diff.desired_schema, diff.desired_partition_spec)

    # 3. Sort Order Changes
    if diff.sort_order_changed:
        yield Line("⚠️  Sort Order Difference Detected", "bold yellow", "(apply leaves the target order unchanged)")
        yield _sort_order("Current sort order", diff.current_schema, diff.current_sort_order)
        yield _sort_order("Desired sort order", diff.desired_schema, diff.desired_sort_order)

    # 4. Property Changes
    yield from _property_changes("Table Properties", diff)


def _column_changes(diff: TableDiff) -> Block:
    rows = []

    # Add. The fields nested in a new column get their own rows, as in the CREATE output.
    added = [((col.name,), col) for col in diff.schema_diff.columns_to_add] + diff.schema_diff.nested_columns_to_add
    for column_path, col in added:
        for path, field in all_fields((col,), column_path[:-1]):
            details = [describe_type(field.field_type), nullability(field.required)]
            if field.doc is not None:
                details.append(f"Comment {quoted(field.doc)}")
            rows.append((shown_name(path), Marked("ADD", "green"), ", ".join(details)))

    columns = CurrentColumns(diff.current_schema)

    # Drop
    for column in diff.schema_diff.columns_to_drop:
        rows.append((columns.shown_name(column), Marked("DROP", "red"), "-"))

    # Alter
    for alter in diff.schema_diff.columns_to_alter:
        details = []
        if "desired" in alter:
            details.append(f"Type -> {describe_type(alter['desired'])}")
        if "required" in alter:
            details.append(f"Nullability -> {nullability(alter['required'])}")
        if "doc" in alter:
            # PyIceberg reads doc=None as "not given", so apply writes an empty comment to remove one.
            removed = "none (apply stores an empty string)"
            details.append(f"Comment -> {removed if alter['doc'] is None else quoted(alter['doc'])}")
        rows.append((columns.shown_name(alter["column"]), Marked("ALTER", "yellow"), ", ".join(details)))

    return Table("Schema Evolution", ("Column", "Action", "Details"), tuple(rows), "bold yellow")


class CurrentColumns:
    """
    The diff names dropped and altered columns by their dotted path. The current schema, where a dotted name is unique,
    tells the column "a.b" from the field b in a.
    """

    def __init__(self, schema: Schema | None):
        self._fields = {".".join(path): (path, field) for path, field in all_fields(schema.fields if schema else ())}

    def shown_name(self, dotted: str) -> str:
        return shown_name(self._fields[dotted][0] if dotted in self._fields else (dotted,))

    def field(self, dotted: str) -> NestedField | None:
        return self._fields[dotted][1] if dotted in self._fields else None


def shown_name(path: Iterable[str]) -> str:
    """
    qualified_name for the plan output, with each space as an escape, because Rich hides spaces where a line wraps.
    A part with a space is in quotes, and its backslashes are doubled: a typed "\\u0020" then looks different. The plan
    file keeps qualified_name. A renderer still has to escape the result.
    """

    def shown(part: str) -> str:
        if " " not in part:
            return qualified_name((part,))
        return '"' + part.replace("\\", "\\\\").replace('"', '""').replace(" ", "\\u0020") + '"'

    return ".".join(shown(part) for part in path)


def quoted(text: str) -> str:
    """
    Free text as a JSON string, so that two different texts do not look the same: the quotes show spaces at the ends,
    and a tab differs from a typed "\\t". Each repeated space is an escape, because Rich hides spaces where a line
    wraps. Non-printable characters are JSON escapes too, so a renderer does not change them.
    """
    shown = "".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in json.dumps(text, ensure_ascii=False))
    return re.sub("(?<= ) ", r"\\u0020", shown)
