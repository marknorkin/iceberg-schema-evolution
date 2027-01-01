"""How to change one partition spec into another. Apply and the report use the same calculation."""

from dataclasses import dataclass, field
from typing import Any

from pyiceberg.partitioning import PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import Transform, VoidTransform


@dataclass(frozen=True)
class PartitionChanges:
    kept: int = 0
    renames: dict[str, str] = field(default_factory=dict)  # current name -> new name
    to_remove: list[str] = field(default_factory=list)
    to_add: list[tuple[str, Transform[Any, Any], str]] = field(default_factory=list)  # source column, transform, name


def calculate_partition_changes(
    current_schema: Schema, current_spec: PartitionSpec, desired_schema: Schema, desired_spec: PartitionSpec
) -> PartitionChanges:
    """
    Changes only the partition fields that differ. Fields are matched by source column name and transform (unique
    within a spec), as in table_diff._partition_fields: the longest prefix of the desired spec found in the current
    spec, in order, is kept (field ids too), a kept field whose name differs is renamed, every other current field is
    removed and the rest of the desired spec is added. A rename onto a name the spec already holds (a void field's, or
    a swap) is a removal and an addition instead.
    """
    desired = [_desired_field(desired_schema, f.source_id, f.transform, f.name) for f in desired_spec.fields]
    names_in_spec = {f.name for f in current_spec.fields}  # void fields included
    current = [
        (current_schema.find_column_name(f.source_id), str(f.transform), f.name)
        for f in current_spec.fields
        if not isinstance(f.transform, VoidTransform)
    ]

    kept: list[int] = []
    renames: dict[str, str] = {}
    for column_name, transform, name in desired:
        start = kept[-1] + 1 if kept else 0
        match = next((i for i in range(start, len(current)) if current[i][:2] == (column_name, str(transform))), None)
        if match is None:
            break
        current_name = current[match][2]
        if current_name != name:
            if name in names_in_spec:
                break
            renames[current_name] = name
        kept.append(match)
    return PartitionChanges(
        kept=len(kept),
        renames=renames,
        to_remove=[name for i, (_, _, name) in enumerate(current) if i not in kept],
        to_add=desired[len(kept) :],
    )


def _desired_field(
    schema: Schema, source_id: int, transform: Transform[Any, Any], name: str
) -> tuple[str, Transform[Any, Any], str]:
    # Source id -> full dotted column name ('device.os', not the leaf 'os'): ids are not portable
    column_name = schema.find_column_name(source_id)
    if column_name is None:
        raise ValueError(f"Partition field '{name}': no column with field id {source_id} in the desired schema")
    return column_name, transform, name
