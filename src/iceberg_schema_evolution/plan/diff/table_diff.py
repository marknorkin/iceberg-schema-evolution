from dataclasses import dataclass, field
from typing import Any

from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortOrder
from pyiceberg.transforms import VoidTransform
from pyiceberg.types import IcebergType, ListType, MapType, NestedField, StructType

from iceberg_schema_evolution.models import (
    CATALOG_MANAGED_TABLE_PROPERTIES,
    ENGINE_DEFAULT_TABLE_PROPERTIES,
    IcebergMetadata,
    is_refused_table_property,
)


@dataclass
class SchemaDiff:
    # Explicit actions are clearer than state descriptions
    columns_to_add: list[NestedField] = field(default_factory=list)
    columns_to_drop: list[str] = field(default_factory=list)

    # Fields added inside an existing struct (also a list element's or a map value's struct): full path, new field.
    # The path's last part is the field's name; "element" and "value" step into a list or a map.
    nested_columns_to_add: list[tuple[tuple[str, ...], NestedField]] = field(default_factory=list)

    # Structure: {'column': 'name', 'desired': IcebergType, 'doc': 'comment', 'required': bool}.
    # Dropped and altered fields of nested types are named by their dotted path (e.g. 'device.os'), which is how
    # PyIceberg's update_schema looks them up.
    columns_to_alter: list[dict[str, Any]] = field(default_factory=list)

    # Changes Iceberg cannot make in place (e.g. a struct turned into a string, a changed map key): apply fails.
    unsupported_changes: list[str] = field(default_factory=list)

    def has_changes(self) -> bool:
        return bool(
            self.columns_to_add
            or self.nested_columns_to_add
            or self.columns_to_drop
            or self.columns_to_alter
            or self.unsupported_changes
        )


@dataclass
class TableDiff:
    has_changes: bool = False

    # 1. Schema Changes
    schema_diff: SchemaDiff = field(default_factory=SchemaDiff)

    # 2. Property Changes
    properties_to_set: dict[str, str] = field(default_factory=dict)
    properties_to_remove: list[str] = field(default_factory=list)

    # 3. Partitioning
    partition_spec_changed: bool = False
    current_partition_spec: PartitionSpec | None = None
    desired_partition_spec: PartitionSpec | None = None

    # 4. Sorting
    sort_order_changed: bool = False
    current_sort_order: SortOrder | None = None
    desired_sort_order: SortOrder | None = None

    # Helper: Holds the full desired schema object (useful for partition ID resolution)
    desired_schema: Schema | None = None

    # The schema of the target table: names the columns of the current spec and sort order in the output
    current_schema: Schema | None = None

    # 5. Format version (a metadata field, not a property). Both set only when they differ.
    current_format_version: int | None = None
    desired_format_version: int | None = None

    @property
    def format_version_changed(self) -> bool:
        return self.desired_format_version is not None

    @property
    def is_format_downgrade(self) -> bool:
        return self.format_version_changed and self.desired_format_version < self.current_format_version


def calculate_table_diff(current: IcebergMetadata, desired: IcebergMetadata) -> TableDiff:
    """
    Orchestrator function that delegates comparison logic to specialized helpers.
    Cognitive Complexity is now minimized.
    """
    diff = TableDiff()
    diff.desired_schema = desired.schema
    diff.current_schema = current.schema

    # 1. Schema
    diff.schema_diff = _calculate_schema_diff(current.schema, desired.schema)
    if diff.schema_diff.has_changes():
        diff.has_changes = True

    # 2. Properties
    to_set, to_remove = _calculate_property_diff(current.properties, desired.properties)
    if to_set or to_remove:
        diff.properties_to_set = to_set
        diff.properties_to_remove = to_remove
        diff.has_changes = True

    # 3. Partitioning
    if _check_partition_changes(diff, current, desired):
        diff.has_changes = True

    # 4. Sorting
    if _check_sort_order_changes(diff, current, desired):
        diff.has_changes = True

    # 5. Format version: compared only when the desired side declares one
    if _check_format_version_changes(diff, current, desired):
        diff.has_changes = True

    return diff


def _calculate_schema_diff(current_schema: Schema, desired_schema: Schema) -> SchemaDiff:
    """
    Identifies columns to add, drop, or alter. Fields are matched by name at every level, never by field id: the
    desired side is materialized by Spark, which numbers nested fields afresh, so ids of the same struct field differ
    between the two sides. (Partition specs and sort orders are compared by name too: _source_name.)
    """
    diff = SchemaDiff()
    _diff_struct_fields((), current_schema.fields, desired_schema.fields, diff)
    return diff


def _diff_struct_fields(
    parent: tuple[str, ...],
    current_fields: tuple[NestedField, ...],
    desired_fields: tuple[NestedField, ...],
    diff: SchemaDiff,
) -> None:
    current_cols = {f.name: f for f in current_fields}
    desired_cols = {f.name: f for f in desired_fields}

    # A. ADD and ALTER
    for name, desired_col in desired_cols.items():
        if name not in current_cols:
            if parent:
                diff.nested_columns_to_add.append(((*parent, name), desired_col))
            else:
                diff.columns_to_add.append(desired_col)
        else:
            _diff_field((*parent, name), current_cols[name], desired_col, diff)

    # B. DROP
    for name in current_cols:
        if name not in desired_cols:
            diff.columns_to_drop.append(_dotted((*parent, name)))


def _diff_field(path: tuple[str, ...], current_col: NestedField, desired_col: NestedField, diff: SchemaDiff) -> None:
    """Compares one field present on both sides: its own attributes, then (for nested types) its children."""
    changes: dict[str, Any] = {}
    current_type, desired_type = current_col.field_type, desired_col.field_type

    if current_type.is_primitive and desired_type.is_primitive:
        if current_type != desired_type:
            changes["desired"] = desired_type
    elif type(current_type) is not type(desired_type):
        diff.unsupported_changes.append(
            f"{_dotted(path)}: cannot change type {describe_type(current_type)} -> {describe_type(desired_type)}"
        )

    if current_col.required != desired_col.required:
        changes["required"] = desired_col.required

    # Normalize comments to avoid None vs "" false positives
    if (current_col.doc or "") != (desired_col.doc or ""):
        changes["doc"] = desired_col.doc

    if changes:
        changes["column"] = _dotted(path)
        diff.columns_to_alter.append(changes)

    if isinstance(current_type, StructType) and isinstance(desired_type, StructType):
        _diff_struct_fields(path, current_type.fields, desired_type.fields, diff)
    elif isinstance(current_type, ListType) and isinstance(desired_type, ListType):
        _diff_field((*path, "element"), current_type.element_field, desired_type.element_field, diff)
    elif isinstance(current_type, MapType) and isinstance(desired_type, MapType):
        if not _same_structure(current_type.key_field, desired_type.key_field):
            diff.unsupported_changes.append(
                f"{_dotted(path)}: cannot change map key {describe_type(current_type.key_type)} -> "
                f"{describe_type(desired_type.key_type)}"
            )
        _diff_field((*path, "value"), current_type.value_field, desired_type.value_field, diff)


def _same_structure(current: NestedField, desired: NestedField) -> bool:
    """Whether two fields match by name, type, nullability and doc at every level, field ids ignored."""
    probe = SchemaDiff()
    _diff_field((current.name,), current, desired, probe)
    return not probe.has_changes()


def describe_type(field_type: IcebergType) -> str:
    """A type as Spark-like text without field ids, e.g. struct<os: string, version: string>."""
    if isinstance(field_type, StructType):
        return "struct<" + ", ".join(f"{f.name}: {describe_type(f.field_type)}" for f in field_type.fields) + ">"
    if isinstance(field_type, ListType):
        return f"list<{describe_type(field_type.element_type)}>"
    if isinstance(field_type, MapType):
        return f"map<{describe_type(field_type.key_type)}, {describe_type(field_type.value_type)}>"
    return str(field_type)


def _dotted(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _calculate_property_diff(
    current_props: dict[str, str], desired_props: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    """
    Identifies properties to set (add/update) and remove. Catalog-managed properties and the ones that the schema
    files cannot set (REFUSED_TABLE_PROPERTIES) are ignored on both sides; engine-default properties are set when
    desired but never removed.
    """
    to_set = {}
    to_remove = []

    for key, value in desired_props.items():
        if key in CATALOG_MANAGED_TABLE_PROPERTIES or is_refused_table_property(key):
            continue
        if key not in current_props or current_props[key] != value:
            to_set[key] = value

    for key in current_props:
        # Engine defaults present only on the target are "not declared": leave them as they are.
        if key in CATALOG_MANAGED_TABLE_PROPERTIES or key in ENGINE_DEFAULT_TABLE_PROPERTIES:
            continue
        if is_refused_table_property(key):
            continue
        if key not in desired_props and not key.startswith("app-managed-"):
            to_remove.append(key)

    return to_set, to_remove


def _check_partition_changes(diff: TableDiff, current: IcebergMetadata, desired: IcebergMetadata) -> bool:
    """Updates the diff object if partition specs differ, compared by source column name (see _source_name)."""
    if _partition_fields(current) != _partition_fields(desired):
        diff.partition_spec_changed = True
        diff.current_partition_spec = current.partition_spec
        diff.desired_partition_spec = desired.partition_spec
        return True
    return False


def _check_sort_order_changes(diff: TableDiff, current: IcebergMetadata, desired: IcebergMetadata) -> bool:
    """Updates the diff object if sort orders differ, compared by source column name (see _source_name)."""
    if _sort_fields(current) != _sort_fields(desired):
        diff.sort_order_changed = True
        diff.current_sort_order = current.sort_order
        diff.desired_sort_order = desired.sort_order
        return True
    return False


def _partition_fields(meta: IcebergMetadata) -> list[tuple[str, str, str]]:
    # 'void' fields are skipped: format v1 keeps a removed partition field as one, and it partitions nothing
    return [
        (_source_name(meta, f.source_id), str(f.transform), f.name)
        for f in meta.partition_spec.fields
        if not isinstance(f.transform, VoidTransform)
    ]


def _sort_fields(meta: IcebergMetadata) -> list[tuple[str, str, str, str]]:
    return [
        (_source_name(meta, f.source_id), str(f.transform), str(f.direction), str(f.null_order))
        for f in meta.sort_order.fields
    ]


def _source_name(meta: IcebergMetadata, source_id: int) -> str:
    """
    The dotted name of a partition or sort source column. Specs and orders are compared through these names, not
    source/field/spec/order ids: the ids of the same column differ between the target and the local run (Spark numbers
    top-level columns first, a column the target gained later comes after its nested ones; an evolved spec has a new
    spec id), and apply resolves sources by name anyway.
    """
    return meta.schema.find_column_name(source_id) or f"<unknown field id {source_id}>"


def _check_format_version_changes(diff: TableDiff, current: IcebergMetadata, desired: IcebergMetadata) -> bool:
    """Updates the diff object if a declared format version differs from the current one."""
    if desired.format_version is None or current.format_version is None:
        return False
    if desired.format_version == current.format_version:
        return False
    diff.current_format_version = current.format_version
    diff.desired_format_version = desired.format_version
    return True
